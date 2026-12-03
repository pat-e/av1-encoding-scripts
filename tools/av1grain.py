#!/usr/bin/env python3

# av1grain.py - add AV1 film grain synthesis to finished AV1 MKVs with grav1synth (no re-encode).
#
# cd into a folder of finished AV1 MKVs (e.g. xav_automation.py results) and run
# `av1grain.py --iso 400` or `av1grain.py --preset 16mm`. For every *.mkv in that folder:
#   1. extract the AV1 video track to a video-only temp MKV with mkvmerge (so grav1synth
#      never sees attachments, cover art, audio, or subtitles that libavformat can mangle)
#   2. grav1synth apply on the video-only temp (grain is only signalled in the AV1 headers;
#      video data is untouched)
#   3. remux the grained video back with all original audio, subtitles, attachments,
#      chapters, tags, and video track metadata using mkvmerge
#   4. checks: frame count, duration, tracks (including IETF tags & flags), attachments,
#      and chapters must match the input
#   5. result -> completed/<same name>, input -> original/<same name>,
#      non-AV1 input -> skipped/<same name> (folder created only when needed),
#      on error the input -> failed/<same name>. One log per file in conv_logs/.
#
# Grain tables: when <name>.tbl sits next to <name>.mkv (e.g. written by mdegrain.py
# from the grainy original), that measured table is applied instead of --iso/--preset.
# grav1synth hands table entries out in AV1 decode order, not display order, so a
# calibration pass runs first: a probe table with a unique value per entry is applied,
# decoded with libdav1d, and the real table is reordered so that every displayed frame
# gets its own measured grain. A second decode then checks every frame against that
# plan. The frame count must match the table. The used table moves with the input
# file (original/, failed/ or skipped/).

import argparse
import bisect
import json
import math
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

DIR_COMPLETED = Path("completed")
DIR_ORIGINAL = Path("original")
DIR_CONV_LOGS = Path("conv_logs")
DIR_FAILED = Path("failed")
DIR_SKIPPED = Path("skipped")
REQUIRED_TOOLS = ["grav1synth", "mkvmerge", "ffprobe"]
GRAV1SYNTH_URL = "https://github.com/rust-av/grav1synth"
DEFAULT_PRESET = "MaxMid"
TABLE_SUFFIX = ".tbl"
TABLE_HEADER = "filmgrn1"
TICKS_PER_SECOND = 10_000_000  # AV1 film grain table timestamps
OPEN_END = 9223372036854775807  # last table entry stays open, like grav1synth/libaom write it
PROBE_BASE = 255  # probe ids are written as three luma scaling values 1..255
RESERVED_THREADS = 2  # leave the last N logical CPUs free, matching mdegrain.py / xav_automation.py
DAV1D_MAX_FRAME_DELAY = 16
INTERRUPTED = False

# mkvmerge -J property -> mkvmerge CLI flag name
VIDEO_FLAG_OPTIONS = (
    ("default_track", "--default-track-flag"),
    ("forced_track", "--forced-display-flag"),
    ("enabled_track", "--track-enabled-flag"),
    ("flag_hearing_impaired", "--hearing-impaired-flag"),
    ("flag_visual_impaired", "--visual-impaired-flag"),
    ("flag_text_descriptions", "--text-descriptions-flag"),
    ("flag_original", "--original-flag"),
    ("flag_commentary", "--commentary-flag"),
)

# mkvmerge -J property -> mkvmerge CLI option for colour / HDR container metadata
VIDEO_COLOR_OPTIONS = (
    ("color_matrix_coefficients", "--colour-matrix-coefficients"),
    ("color_bits_per_channel", "--colour-bits-per-channel"),
    ("chroma_subsample", "--chroma-subsample"),
    ("chroma_siting", "--chroma-siting"),
    ("color_range", "--colour-range"),
    ("color_transfer_characteristics", "--colour-transfer-characteristics"),
    ("color_primaries", "--colour-primaries"),
    ("max_content_light", "--max-content-light"),
    ("max_frame_light", "--max-frame-light"),
    ("chromaticity_coordinates", "--chromaticity-coordinates"),
    ("white_color_coordinates", "--white-colour-coordinates"),
    ("max_luminance", "--max-luminance"),
    ("min_luminance", "--min-luminance"),
)


def on_sigint(signum, frame):
    global INTERRUPTED
    INTERRUPTED = True
    raise KeyboardInterrupt


class Tee:
    def __init__(self, *files):
        self.files = files

    def write(self, data):
        for f in self.files:
            try:
                f.write(data)
            except Exception:
                pass

    def flush(self):
        for f in self.files:
            try:
                f.flush()
            except Exception:
                pass

    @property
    def tty(self):
        for f in self.files:
            if getattr(f, "isatty", lambda: False)():
                return f
        return None


def tty_stream():
    out = sys.stdout
    if isinstance(out, Tee):
        return out.tty
    return out if getattr(out, "isatty", lambda: False)() else None


def format_duration(seconds):
    secs = max(0, int(round(seconds)))
    hours, rem = divmod(secs, 3600)
    mins, secs = divmod(rem, 60)
    if hours:
        return f"{hours}:{mins:02d}:{secs:02d}"
    return f"{mins:02d}:{secs:02d}"


def logical_cpu_count():
    """Visible logical CPUs. An outer taskset or cpuset narrows this."""
    try:
        return len(os.sched_getaffinity(0))
    except (AttributeError, OSError):
        pass
    if sys.platform == "win32":
        total = windows_active_processor_count()
        if total:
            return total
    return os.cpu_count() or 1


def mask_reserving_high_cpus(system_mask, reserved):
    """Clear the highest `reserved` set bits. Too large a reserve keeps the mask."""
    system_mask = int(system_mask)
    reserved = max(0, int(reserved))
    if system_mask <= 0 or reserved <= 0:
        return system_mask
    bits = [i for i in range(system_mask.bit_length()) if system_mask & (1 << i)]
    if reserved >= len(bits):
        return system_mask
    mask = 0
    for bit in bits[:-reserved]:
        mask |= 1 << bit
    return mask


def format_cpu_list(cpus):
    cpus = sorted(int(cpu) for cpu in cpus)
    if not cpus:
        return ""
    ranges = []
    start = prev = cpus[0]
    for cpu in cpus[1:]:
        if cpu == prev + 1:
            prev = cpu
            continue
        ranges.append(str(start) if start == prev else f"{start}-{prev}")
        start = prev = cpu
    ranges.append(str(start) if start == prev else f"{start}-{prev}")
    return ",".join(ranges)


def cpus_from_mask(mask):
    mask = int(mask)
    return [i for i in range(mask.bit_length()) if mask & (1 << i)]


def windows_active_processor_count():
    """All logical CPUs, including ones outside this process's processor group."""
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetActiveProcessorCount.argtypes = [wintypes.WORD]
    kernel32.GetActiveProcessorCount.restype = wintypes.DWORD
    return int(kernel32.GetActiveProcessorCount(0xFFFF))  # ALL_PROCESSOR_GROUPS


def windows_process_affinity_mask():
    """This process's affinity in its primary group. 0 if the query fails.

    One mask is at most 64 bits. On Windows 11 and Server 2022 a machine with
    more than 64 logical CPUs still reports only that group here.
    """
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.GetProcessAffinityMask.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(ctypes.c_size_t),
        ctypes.POINTER(ctypes.c_size_t),
    ]
    kernel32.GetProcessAffinityMask.restype = wintypes.BOOL
    process_mask = ctypes.c_size_t()
    system_mask = ctypes.c_size_t()
    if not kernel32.GetProcessAffinityMask(
        kernel32.GetCurrentProcess(),
        ctypes.byref(process_mask),
        ctypes.byref(system_mask),
    ):
        return 0
    return int(process_mask.value or system_mask.value)


def cpu_plan(reserved=RESERVED_THREADS):
    """CPU list and counts. Same rule as mdegrain.py and xav_automation.xav_cpu_plan.

    The last `reserved` logical CPUs stay free. Too few CPUs -> use all of the
    pinnable set rather than an empty affinity set. On Windows the pinnable
    set is one processor group (the process affinity mask).
    """
    total = max(1, logical_cpu_count())
    reserved = max(0, int(reserved))
    if sys.platform == "win32":
        visible = windows_process_affinity_mask()
        if not visible:
            pinnable = min(total, 64)
            visible = (1 << pinnable) - 1
        mask = mask_reserving_high_cpus(visible, reserved)
        allowed = mask.bit_count() or 1
        cpu_list = format_cpu_list(cpus_from_mask(mask)) or "0"
        return {
            "cpu_list": cpu_list,
            "allowed": allowed,
            "total": total,
            "mask": mask,
            "cpus": None,
        }
    try:
        visible_cpus = sorted(os.sched_getaffinity(0))
    except (AttributeError, OSError):
        visible_cpus = list(range(total))
    if not visible_cpus:
        visible_cpus = list(range(total))
    total = len(visible_cpus)
    allowed_cpus = visible_cpus[:-reserved] if 0 < reserved < total else visible_cpus
    allowed = len(allowed_cpus)
    cpu_list = format_cpu_list(allowed_cpus) or "0"
    return {
        "cpu_list": cpu_list,
        "allowed": allowed,
        "total": total,
        "mask": None,
        "cpus": allowed_cpus,
    }


def affinity_log_line(plan):
    total = plan["total"]
    allowed = plan["allowed"]
    left = total - allowed
    if sys.platform == "win32":
        return (
            f"Windows CPUs {plan['cpu_list']} "
            f"({total} logical CPUs, {allowed} allowed, {left} left free)"
        )
    return (
        f"taskset -c {plan['cpu_list']}  "
        f"({total} logical CPUs, last {left} reserved)"
    )


def apply_windows_affinity(mask):
    """Pin this process. Later children, including ffprobe, inherit the mask."""
    import ctypes
    from ctypes import wintypes

    if not mask:
        raise RuntimeError("Windows affinity mask is empty.")
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.SetProcessAffinityMask.argtypes = [wintypes.HANDLE, ctypes.c_size_t]
    kernel32.SetProcessAffinityMask.restype = wintypes.BOOL
    if not kernel32.SetProcessAffinityMask(
        kernel32.GetCurrentProcess(), ctypes.c_size_t(int(mask))
    ):
        raise ctypes.WinError(ctypes.get_last_error())


def apply_cpu_plan(plan):
    """Pin this process to the plan. Children (ffprobe, grav1synth, mkvmerge) inherit."""
    if sys.platform == "win32":
        apply_windows_affinity(plan["mask"])
        return plan["allowed"]
    wanted = set(plan["cpus"] if plan.get("cpus") is not None else range(plan["allowed"]))
    try:
        os.sched_setaffinity(0, wanted)
    except AttributeError:
        print("CPU affinity is not available on this platform. Limiting decoder threads only.")
        return plan["allowed"]
    except OSError as exc:
        raise RuntimeError(f"Could not pin CPUs {plan['cpu_list']}: {exc}") from exc
    actual = sorted(os.sched_getaffinity(0))
    if set(actual) != wanted:
        plan["allowed"] = len(actual)
        plan["cpu_list"] = format_cpu_list(actual)
        plan["cpus"] = actual
    return len(actual)


def safe_path_arg(path):
    """Avoid leading '-' or '@' being parsed as CLI options or mkvmerge option files."""
    text = str(path)
    if text.startswith(("-", "@")):
        return str(Path(path).resolve())
    return text


def mkv_option_value(value):
    """Escape a leading '@' so mkvmerge does not treat it as an options file."""
    text = str(value)
    if text.startswith("@"):
        return "@" + text
    return text


def stop_proc(proc):
    if proc.poll() is not None:
        return
    if sys.platform != "win32":
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            try:
                proc.kill()
            except OSError:
                pass
    else:
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
        except OSError:
            pass
        proc.wait()


def run_capture(args):
    """Run a subprocess in its own session (POSIX) and guarantee termination on interrupt."""
    kwargs = {
        "stdout": subprocess.PIPE,
        "stderr": subprocess.STDOUT,
        "text": True,
    }
    if sys.platform != "win32":
        kwargs["start_new_session"] = True
    proc = subprocess.Popen(args, **kwargs)
    try:
        stdout, _ = proc.communicate()
    except BaseException:
        stop_proc(proc)
        raise
    return subprocess.CompletedProcess(args, proc.returncode, stdout=stdout, stderr=None)


def safe_move(src, dest):
    """Move src to dest without overwriting an existing file (like mv -n)."""
    src = Path(src)
    dest = Path(dest)
    if dest.exists() or dest.is_symlink():
        raise FileExistsError(f"destination already exists: {dest}")
    try:
        os.link(src, dest)
    except FileExistsError:
        raise FileExistsError(f"destination already exists: {dest}") from None
    except OSError:
        # Cross-device move or filesystem without hardlinks; check again and fall back.
        if dest.exists() or dest.is_symlink():
            raise FileExistsError(f"destination already exists: {dest}") from None
        shutil.move(str(src), str(dest))
        return
    try:
        src.unlink()
    except OSError as unlink_err:
        # Both links exist; remove the new destination link to leave src intact.
        try:
            dest.unlink(missing_ok=True)
        except OSError as rollback_err:
            same_file = False
            try:
                same_file = os.path.samefile(src, dest)
            except OSError:
                pass
            if same_file:
                print(
                    f"WARNING: both '{src}' and '{dest}' exist as hardlinks to the same file "
                    f"(unlink failed: {unlink_err}; rollback failed: {rollback_err}); remove one manually.",
                    file=sys.stderr,
                )
            else:
                print(
                    f"WARNING: move rollback failed for '{dest}' ({rollback_err}); "
                    f"check both '{src}' and '{dest}' manually.",
                    file=sys.stderr,
                )
        raise unlink_err


def format_mkv_decimal(value):
    """Format a float as plain decimal for mkvmerge (which rejects scientific notation)."""
    if not math.isfinite(value):
        return None
    return format(value, ".10f").rstrip("0").rstrip(".") or "0"


def format_mkv_color_value(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, float):
        return format_mkv_decimal(value)
    if isinstance(value, str) and ("e" in value or "E" in value):
        parts = []
        for token in value.split(","):
            s = token.strip()
            try:
                num = float(s)
            except ValueError:
                parts.append(s)
                continue
            formatted = format_mkv_decimal(num)
            if formatted is None:
                return None
            parts.append(formatted)
        return ",".join(parts)
    return str(value)


def run_json(cmd):
    return json.loads(subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                     check=True, text=True).stdout)


def run_mkvmerge(args, label):
    print(f"    - {label}: {' '.join(args)}")
    res = run_capture(args)
    for line in res.stdout.splitlines():
        if not line.startswith("Progress:"):
            print(f"      {line}")
    if res.returncode >= 2:  # 1 = warnings only
        raise RuntimeError(f"mkvmerge ({label}) exited with code {res.returncode}")


def file_is_usable(path):
    try:
        return path.exists() and path.is_file() and path.stat().st_size > 0
    except OSError:
        return False


def list_source_mkvs(current_dir):
    return sorted(f for f in current_dir.glob("*.mkv")
                  if f.is_file() and not f.name.startswith("."))


def count_video_packets(path):
    info = run_json(["ffprobe", "-v", "error", "-select_streams", "V:0", "-count_packets",
                     "-show_entries", "stream=nb_read_packets", "-of", "json", safe_path_arg(path)])
    streams = info.get("streams") or []
    if not streams or "nb_read_packets" not in streams[0]:
        raise RuntimeError(f"ffprobe could not count video packets in {path}")
    return int(streams[0]["nb_read_packets"])


def track_summary(identify):
    rows = []
    for t in identify.get("tracks", []):
        p = t.get("properties", {})
        rows.append((
            t["type"],
            t["codec"],
            p.get("language_ietf") or p.get("language"),
            p.get("track_name"),
            bool(p.get("default_track", False)),
            bool(p.get("forced_track", False)),
            bool(p.get("enabled_track", True)),
            bool(p.get("flag_hearing_impaired", False)),
            bool(p.get("flag_visual_impaired", False)),
            bool(p.get("flag_text_descriptions", False)),
            bool(p.get("flag_original", False)),
            bool(p.get("flag_commentary", False)),
        ))
    return rows


def attachment_summary(identify):
    return [
        (a.get("file_name"), a.get("content_type"), a.get("size"))
        for a in identify.get("attachments", [])
    ]


def chapter_summary(identify):
    return [c.get("num_entries") for c in identify.get("chapters", [])]


def container_duration(identify):
    return int(identify.get("container", {}).get("properties", {}).get("duration", 0)) / 1e9


def extract_video_only(src_path, vid_tmp, vid_id, normalize_sar=None):
    """Extract only the AV1 video track to a clean MKV for grav1synth."""
    args = [
        "mkvmerge", "-o", safe_path_arg(vid_tmp),
        "--title", "",
        "--video-tracks", str(vid_id),
        "--no-audio", "--no-subtitles", "--no-attachments",
        "--no-chapters", "--no-global-tags",
    ]
    if normalize_sar:
        args += [
            "--display-dimensions", f"{vid_id}:{normalize_sar}",
            "--cropping", f"{vid_id}:0,0,0,0",
        ]
    args.append(safe_path_arg(src_path))
    run_mkvmerge(args, "extract video")
    if not file_is_usable(vid_tmp):
        raise RuntimeError("mkvmerge produced an empty video-only intermediate")


def run_grav1synth(vid_tmp, grained_tmp, grain_args):
    args = [
        "grav1synth", "apply", *grain_args, "-y",
        "-o", safe_path_arg(grained_tmp),
        safe_path_arg(vid_tmp),
    ]
    print(f"    - grav1synth: {' '.join(args)}")
    res = run_capture(args)
    for line in res.stdout.splitlines():
        print(f"      {line}")
    return res


def has_libdav1d():
    try:
        res = subprocess.run(["ffprobe", "-hide_banner", "-decoders"], stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, text=True)
    except OSError:
        return False
    return any(line.split()[1:2] == ["libdav1d"] for line in res.stdout.splitlines())


def video_frame_rate(path):
    info = run_json(["ffprobe", "-v", "error", "-select_streams", "V:0",
                     "-show_entries", "stream=r_frame_rate,avg_frame_rate", "-of", "json", safe_path_arg(path)])
    streams = info.get("streams") or []
    for key in ("r_frame_rate", "avg_frame_rate"):
        raw = str((streams[0].get(key) if streams else "") or "")
        num, _, den = raw.partition("/")
        try:
            num, den = int(num), int(den)
        except ValueError:
            continue
        if num > 0 and den > 0:
            return num, den
    raise RuntimeError(f"ffprobe could not read the frame rate of {path}")


def parse_grain_table(path):
    """Read an AV1 film grain table into entries sorted by start time.

    Entries with update=0 reuse the previous parameters; they get their own copy
    so that entries can be reordered.
    """
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except UnicodeDecodeError as exc:
        raise RuntimeError(f"{Path(path).name} is not a text grain table") from exc
    name = Path(path).name
    if not lines or lines[0].strip() != TABLE_HEADER:
        raise RuntimeError(f"{name} is not an AV1 film grain table (first line must be '{TABLE_HEADER}')")
    events = []
    for num, line in enumerate(lines[1:], start=2):
        if not line.strip():
            continue
        parts = line.split()
        if parts[0] == "E":
            if len(parts) != 6:
                raise RuntimeError(f"{name} line {num}: entry line needs 5 numbers")
            try:
                start, end, apply_grain, seed, update = (int(p) for p in parts[1:])
            except ValueError:
                raise RuntimeError(f"{name} line {num}: entry line is not numeric") from None
            if end <= start:
                raise RuntimeError(f"{name} line {num}: entry ends before it starts")
            events.append({"start": start, "end": end, "apply": apply_grain, "seed": seed,
                           "update": update, "body": []})
        elif not events:
            raise RuntimeError(f"{name} line {num}: parameters before the first entry")
        else:
            events[-1]["body"].append(line.rstrip())
    if not events:
        raise RuntimeError(f"{name} has no entries")
    last_body = None
    for ev in events:
        if ev["update"] and ev["body"]:
            last_body = ev["body"]
        elif ev["apply"]:
            if last_body is None:
                raise RuntimeError(f"{name}: entry at {ev['start']} reuses parameters that were never set")
            ev["body"] = list(last_body)
            ev["update"] = 1
    events.sort(key=lambda e: e["start"])
    return events


def table_frame_payloads(events, n_frames, tick):
    """Return (payload per displayed frame, note). A payload is (apply, seed, body)."""
    if all(ev["end"] < OPEN_END for ev in events):
        covered = round(max(ev["end"] for ev in events) / tick)
        if covered != n_frames:
            raise RuntimeError(
                f"grain table covers {covered} frames but the video has {n_frames} "
                "(the table must come from the same movie, measured on the frames that were encoded)"
            )
        note = f"table covers {covered} frames = video"
    else:
        note = "open-ended table, frame count not checked"
    starts = [ev["start"] for ev in events]
    payloads = []
    for i in range(n_frames):
        t = (i + 0.5) * tick
        k = bisect.bisect_right(starts, t) - 1
        ev = events[k] if k >= 0 and events[k]["end"] > t else None
        if ev is None or not ev["apply"]:
            payloads.append((0, ev["seed"] if ev else 0, ()))
        else:
            payloads.append((1, ev["seed"], tuple(ev["body"])))
    return payloads, note


def probe_template(events):
    """Parameters of the first entry with luma grain; the probe varies only its luma scaling."""
    for ev in events:
        if not ev["apply"]:
            continue
        for line in ev["body"]:
            parts = line.split()
            if parts[:1] == ["sY"] and len(parts) > 1 and parts[1].isdigit() and int(parts[1]) > 0:
                return ev["body"]
    raise RuntimeError("grain table has no luma grain, so it cannot be calibrated")


def probe_payload(template, ident):
    hi, rest = divmod(ident, PROBE_BASE * PROBE_BASE)
    mid, lo = divmod(rest, PROBE_BASE)
    body = tuple(
        f"\tsY 3  0 {hi + 1} 128 {mid + 1} 255 {lo + 1}" if line.split()[:1] == ["sY"] else line
        for line in template
    )
    return (1, ident % 65535 + 1, body)


def silent_body(template):
    """Grain switched on with no scaling points: no visible grain.

    grav1synth hands out entries differently once a table has apply=0 entries, which
    would break the calibration, so grain-free frames are written like this instead.
    """
    zero = {"sY": "\tsY 0", "sCb": "\tsCb 0", "sCr": "\tsCr 0"}
    return tuple(zero.get((line.split() or [""])[0], line) for line in template)


def write_grain_table(path, payloads, tick, silent):
    """One entry per frame slot; the last one stays open so no frame header falls outside.

    Every entry is apply=1 / update=1 (grain-free frames use `silent`), the same
    structure as the probe table, so grav1synth maps both tables the same way.
    """
    lines = [TABLE_HEADER]
    last = len(payloads) - 1
    for i, (apply_grain, seed, body) in enumerate(payloads):
        start = round(i * tick)
        end = OPEN_END if i == last else round((i + 1) * tick)
        seed = min(max(int(seed), 1), 65535)
        lines.append(f"E {start} {end} 1 {seed} 1")
        lines.extend(body if apply_grain and body else silent)
    Path(path).write_text("\n".join(lines) + "\n", encoding="utf-8")


def decode_grain(path, n_frames, label, threads=1):
    """Decode with libdav1d (grain exported, not drawn): per displayed frame
    (scaling_shift, luma scaling values), or None when the frame has no grain data."""
    threads = max(1, int(threads))
    args = [
        "ffprobe", "-v", "error", "-c:v", "libdav1d", "-threads", str(threads),
        *(["-max_frame_delay", str(min(threads, DAV1D_MAX_FRAME_DELAY))] if threads > 1 else []),
        "-export_side_data", "film_grain",
        "-select_streams", "V:0", "-show_frames", "-i", safe_path_arg(path),
    ]
    print(f"    - {label} decode: {' '.join(args)}")
    frames = []
    shift = scaling = None
    tty = tty_stream()
    start = time.monotonic()
    last_draw = 0.0
    last_len = 0
    kwargs = {"stdout": subprocess.PIPE, "text": True}
    if sys.platform != "win32":
        kwargs["start_new_session"] = True
    with tempfile.TemporaryFile(mode="w+") as err:
        proc = subprocess.Popen(args, stderr=err, **kwargs)
        try:
            for raw in proc.stdout:
                line = raw.strip()
                if line == "[FRAME]":
                    shift = scaling = None
                elif line == "[/FRAME]":
                    frames.append((shift, scaling) if shift is not None else None)
                    done = len(frames)
                    if tty and n_frames > 0 and ((done & 31) == 0 or done == n_frames):
                        now = time.monotonic()
                        if now - last_draw >= 0.25 or done == n_frames:
                            elapsed = max(now - start, 0.001)
                            fps = done / elapsed
                            pct = min(100.0, 100.0 * done / n_frames)
                            if elapsed >= 0.5 and done < n_frames and fps > 0:
                                eta = format_duration((n_frames - done) / fps)
                            elif done >= n_frames:
                                eta = "00:00"
                            else:
                                eta = "--:--"
                            msg = f"      {label} decode: {pct:5.1f}% ({done}/{n_frames} frames, {fps:.0f} fps, ETA {eta})"
                            pad = max(0, last_len - len(msg))
                            tty.write(f"\r{msg}{' ' * pad}")
                            tty.flush()
                            last_len = len(msg)
                            last_draw = now
                elif line.startswith("scaling_shift="):
                    shift = int(line.split("=", 1)[1])
                elif line.startswith("y_points_scaling="):
                    scaling = tuple(int(v) for v in line.split("=", 1)[1].split() if v.isdigit())
            ret = proc.wait()
        except BaseException:
            stop_proc(proc)
            raise
        finally:
            if tty and last_len:
                tty.write("\r" + " " * last_len + "\r")
                tty.flush()
        err.seek(0)
        err_text = err.read().strip()
    elapsed = max(time.monotonic() - start, 0.001)
    if ret != 0:
        raise RuntimeError(f"{label} decode failed (ffprobe exit {ret}): {err_text[-400:]}")
    if len(frames) != n_frames:
        raise RuntimeError(f"{label} decode returned {len(frames)} frames, expected {n_frames}")
    print(f"    - {label} decode: {n_frames} frames in {format_duration(elapsed)} ({n_frames / elapsed:.1f} fps)")
    return frames


def read_probe_ids(path, n_frames, threads=1):
    """The probe id (table slot) each displayed frame got from grav1synth."""
    ids = []
    for frame in decode_grain(path, n_frames, "Calibration", threads=threads):
        values = frame[1] if frame else None
        if values and len(values) == 3 and all(1 <= v <= PROBE_BASE for v in values):
            hi, mid, lo = (v - 1 for v in values)
            ids.append((hi * PROBE_BASE + mid) * PROBE_BASE + lo)
        else:
            ids.append(None)
    bad = [i for i, ident in enumerate(ids) if ident is None or not 0 <= ident < n_frames]
    if bad:
        raise RuntimeError(f"calibration failed: {len(bad)} frame(s) did not get a probe value (first: frame {bad[0]})")
    return ids


def verify_applied(path, n_frames, expected, threads=1):
    """Check that every displayed frame got the grain the calibration predicted."""
    wrong = []
    for i, frame in enumerate(decode_grain(path, n_frames, "Verify", threads=threads)):
        got = 0.0
        if frame and frame[1]:
            got = max(frame[1]) / (1 << frame[0])
        if abs(got - expected[i]) > 1e-9:
            wrong.append(i)
    if wrong:
        raise RuntimeError(
            f"grain check failed: {len(wrong)} frame(s) do not carry the expected grain "
            f"(first: frame {wrong[0]}); grav1synth did not map the table like the calibration probe"
        )
    print(f"    - Verify: all {n_frames} frames carry the grain the calibration placed for them.")


def luma_strength(payload):
    """Peak luma grain amplitude of a payload (max scaling / 2^scaling_shift); 0 = no grain."""
    apply_grain, _seed, body = payload
    if not apply_grain:
        return 0.0
    shift, peak = None, 0
    for line in body:
        parts = line.split()
        if parts[:1] == ["p"] and len(parts) > 4:
            shift = int(parts[4])
        elif parts[:1] == ["sY"]:
            peak = max((int(v) for v in parts[3::2]), default=0)
    return peak / (1 << shift) if shift is not None else 0.0


def reorder_for_decode_order(payloads, slot_of_frame):
    """Put each displayed frame's grain into the table slot grav1synth gives that frame.

    grav1synth stamps a hidden frame with the time of the packet it is stored in,
    so two displayed frames can end up on one entry. The earlier frame keeps it;
    'differs' counts the later ones whose own grain is more than 25% away.
    """
    final = [None] * len(payloads)
    shared = differs = 0
    for frame, slot in enumerate(slot_of_frame):
        if final[slot] is None:
            final[slot] = payloads[frame]
        else:
            shared += 1
            kept, own = luma_strength(final[slot]), luma_strength(payloads[frame])
            if abs(kept - own) > 0.25 * max(kept, own):
                differs += 1
    unused = sum(1 for p in final if p is None)
    final = [p if p is not None else payloads[i] for i, p in enumerate(final)]
    max_shift = max((abs(slot - frame) for frame, slot in enumerate(slot_of_frame)), default=0)
    return final, {"shared": shared, "differs": differs, "unused": unused, "max_shift": max_shift}


def video_restore_args(src_vtrack):
    """mkvmerge options to restore video track metadata that grav1synth can strip."""
    props = src_vtrack.get("properties", {})
    lang = props.get("language_ietf") or props.get("language") or "und"
    name = props.get("track_name") or ""
    args = [
        "--language", f"0:{lang}",
        "--track-name", f"0:{name}",
    ]
    for json_key, flag_opt in VIDEO_FLAG_OPTIONS:
        if json_key in props:
            args += [flag_opt, f"0:{'yes' if props[json_key] else 'no'}"]

    disp_dims = props.get("display_dimensions")
    disp_unit = props.get("display_unit", 0)
    if disp_dims:
        if disp_unit in (None, 0):
            args += ["--display-dimensions", f"0:{disp_dims}"]
        elif disp_unit == 3 and "x" in str(disp_dims):
            args += ["--aspect-ratio", f"0:{str(disp_dims).replace('x', '/')}"]

    if props.get("cropping"):
        args += ["--cropping", f"0:{props['cropping']}"]
    if props.get("stereo_mode") is not None:
        args += ["--stereo-mode", f"0:{props['stereo_mode']}"]

    for json_key, opt_name in VIDEO_COLOR_OPTIONS:
        value = props.get(json_key)
        if value is not None:
            formatted = format_mkv_color_value(value)
            if formatted is not None:
                args += [opt_name, f"0:{formatted}"]

    return args


def remux_with_source(mux_tmp, grained_tmp, src_path, src_id, src_vtrack, num_video_tracks):
    """Combine the grained video with all non-video tracks, attachments, chapters and tags."""
    vid_id = src_vtrack["id"]
    src_title = src_id.get("container", {}).get("properties", {}).get("title")
    args = [
        "mkvmerge", "-o", safe_path_arg(mux_tmp),
        "--title", mkv_option_value(src_title) if src_title else "",
        *video_restore_args(src_vtrack),
        "--no-global-tags", "--no-chapters",
        safe_path_arg(grained_tmp),
    ]
    if num_video_tracks <= 1:
        args.append("--no-video")
    else:
        args += ["--video-tracks", f"!{vid_id}"]
    args.append(safe_path_arg(src_path))

    order = [
        "0:0" if t["id"] == vid_id else f"1:{t['id']}"
        for t in src_id.get("tracks", [])
    ]
    if order:
        args += ["--track-order", ",".join(order)]

    run_mkvmerge(args, "remux")
    if not file_is_usable(mux_tmp):
        raise RuntimeError("mkvmerge produced an empty output file")


def describe_mismatch(label, src_items, out_items):
    print(f"    - {label} mismatch:")
    print(f"      input  ({len(src_items)}): {src_items}")
    print(f"      output ({len(out_items)}): {out_items}")


def is_av1_video(track):
    codec_id = str(track.get("properties", {}).get("codec_id") or "").upper()
    codec = str(track.get("codec") or "").upper()
    return codec_id == "V_AV1" or "AV1" in codec


def check_av1_source(src_id):
    """Return (videos, skip_reason). skip_reason is None when the primary video is AV1.

    Raises RuntimeError if mkvmerge could not recognize or read the container.
    """
    container = src_id.get("container") or {}
    errors = src_id.get("errors") or []
    if not container.get("recognized", False) or not container.get("supported", True):
        detail = "; ".join(str(e) for e in errors) if errors else "unrecognized or unsupported container"
        raise RuntimeError(f"invalid MKV ({detail})")
    videos = [t for t in src_id.get("tracks", []) if t["type"] == "video"]
    if not videos:
        return videos, "no video track"
    if not is_av1_video(videos[0]):
        codec = videos[0].get("codec") or videos[0].get("properties", {}).get("codec_id") or "unknown"
        return videos, f"video codec is not AV1 ({codec})"
    return videos, None


def calibrated_table(table_path, events, n_frames, tick, probe_tbl, final_tbl, apply, threads=1):
    """Write final_tbl: the measured table reordered into grav1synth's decode order.

    apply(table, label) runs grav1synth with that table and returns the probe output.
    Returns the luma grain strength every displayed frame should end up with.
    """
    payloads, note = table_frame_payloads(events, n_frames, tick)
    with_grain = sum(1 for p in payloads if p[0])
    print(f"    - Grain table: {table_path.name} ({len(events)} entries, {note}, {with_grain}/{n_frames} frames with grain)")
    template = probe_template(events)
    silent = silent_body(template)
    write_grain_table(probe_tbl, [probe_payload(template, i) for i in range(n_frames)], tick, silent)
    probe_mkv = apply(probe_tbl, "calibration probe")
    try:
        slot_of_frame = read_probe_ids(probe_mkv, n_frames, threads=threads)
    finally:
        probe_mkv.unlink(missing_ok=True)
    final, stats = reorder_for_decode_order(payloads, slot_of_frame)
    print(
        f"    - Calibration: grav1synth decode order shifts grain by up to {stats['max_shift']} frame(s); "
        "table reordered so every frame gets its own measured grain."
    )
    if stats["shared"]:
        print(
            f"    - Calibration: {stats['shared']} hidden/shown frame pair(s) share one grav1synth entry "
            f"and use the earlier frame's grain; {stats['differs']} of them differ from their own "
            "measured grain by more than 25% (only near a grain change inside one chunk)."
        )
    write_grain_table(final_tbl, final, tick, silent)
    return [luma_strength(final[slot]) for slot in slot_of_frame]


def process_file(file_path, grain_args, src_id=None, table_path=None, replace=False, require_table=False, threads=1):
    vid_tmp = file_path.with_name(f".{file_path.stem}.grain-vid.mkv")
    grained_tmp = file_path.with_name(f".{file_path.stem}.grain-tmp.mkv")
    mux_tmp = file_path.with_name(f".{file_path.stem}.grain-mux.mkv")
    probe_mkv = file_path.with_name(f".{file_path.stem}.grain-probe.mkv")
    probe_tbl = file_path.with_name(f".{file_path.stem}.grain-probe.tbl")
    final_tbl = file_path.with_name(f".{file_path.stem}.grain-final.tbl")
    temps = (vid_tmp, grained_tmp, mux_tmp, probe_mkv, probe_tbl, final_tbl)
    completed_dest = DIR_COMPLETED / file_path.name
    original_dest = DIR_ORIGINAL / file_path.name
    table_dest = DIR_ORIGINAL / table_path.name if table_path else None
    dests = [d for d in (completed_dest, original_dest, table_dest) if d is not None]
    replace_args = ["--replace"] if replace else []
    try:
        print(f"Analyzing file: {file_path.resolve()}")
        if require_table and table_path is None:
            raise RuntimeError(f"no grain table {file_path.stem}{TABLE_SUFFIX} next to the file (--tables-only)")
        for dest in dests:
            if dest.exists() or dest.is_symlink():
                raise FileExistsError(f"destination already exists: {dest}")
        if src_id is None:
            src_id = run_json(["mkvmerge", "-J", safe_path_arg(file_path)])
        videos, skip_reason = check_av1_source(src_id)
        if skip_reason:
            raise RuntimeError(skip_reason)
        src_vtrack = videos[0]
        vid_id = src_vtrack["id"]
        events = parse_grain_table(table_path) if table_path else None

        extract_video_only(file_path, vid_tmp, vid_id)
        normalized = False

        def apply(args, out, label):
            nonlocal normalized
            print(f"    - grav1synth apply ({label})")
            res = run_grav1synth(vid_tmp, out, [*args, *replace_args])
            if res.returncode != 0 and "Aspect ratio mismatch" in res.stdout and not normalized:
                pixel_dims = src_vtrack.get("properties", {}).get("pixel_dimensions")
                if pixel_dims:
                    print(
                        "    - grav1synth hit container aspect-ratio mismatch; retrying with "
                        f"normalized intermediate ({pixel_dims}) and restoring container display/crop on remux..."
                    )
                    vid_tmp.unlink(missing_ok=True)
                    out.unlink(missing_ok=True)
                    extract_video_only(file_path, vid_tmp, vid_id, normalize_sar=pixel_dims)
                    normalized = True
                    res = run_grav1synth(vid_tmp, out, [*args, *replace_args])
            if "Skipped: grain headers already exist" in res.stdout:
                raise RuntimeError("file already has grain (use --replace to overwrite it)")
            if res.returncode != 0:
                raise RuntimeError(f"grav1synth exited with code {res.returncode}")
            if not file_is_usable(out):
                raise RuntimeError("grav1synth did not write an output file")
            return out

        if events is not None:
            n_frames = count_video_packets(vid_tmp)
            fps_num, fps_den = video_frame_rate(vid_tmp)
            tick = TICKS_PER_SECOND * fps_den / fps_num
            expected = calibrated_table(
                table_path, events, n_frames, tick, probe_tbl, final_tbl,
                lambda tbl, label: apply(["--grain", safe_path_arg(tbl)], probe_mkv, label),
                threads=threads,
            )
            apply(["--grain", safe_path_arg(final_tbl)], grained_tmp, "measured grain table")
            verify_applied(grained_tmp, n_frames, expected, threads=threads)
        else:
            apply(grain_args, grained_tmp, " ".join(grain_args))

        # Free the video-only extract before remuxing the full container.
        vid_tmp.unlink(missing_ok=True)

        remux_with_source(mux_tmp, grained_tmp, file_path, src_id, src_vtrack, len(videos))
        grained_tmp.unlink(missing_ok=True)

        print("Checking output...")
        out_id = run_json(["mkvmerge", "-J", safe_path_arg(mux_tmp)])
        src_frames, out_frames = count_video_packets(file_path), count_video_packets(mux_tmp)
        print(f"    - Frames: input {src_frames}, output {out_frames}")
        if src_frames != out_frames:
            raise RuntimeError(f"frame count mismatch (input {src_frames}, output {out_frames})")

        src_dur, out_dur = container_duration(src_id), container_duration(out_id)
        if src_dur > 0 and abs(src_dur - out_dur) > 0.5:
            raise RuntimeError(f"duration mismatch (input {src_dur:.3f}s, output {out_dur:.3f}s)")

        src_tracks, out_tracks = track_summary(src_id), track_summary(out_id)
        if src_tracks != out_tracks:
            describe_mismatch("Track list", src_tracks, out_tracks)
            raise RuntimeError("track list differs from input")

        src_atts, out_atts = attachment_summary(src_id), attachment_summary(out_id)
        if src_atts != out_atts:
            describe_mismatch("Attachments", src_atts, out_atts)
            raise RuntimeError("attachments differ from input")

        src_chaps, out_chaps = chapter_summary(src_id), chapter_summary(out_id)
        if src_chaps != out_chaps:
            describe_mismatch("Chapters", src_chaps, out_chaps)
            raise RuntimeError("chapters differ from input")

        att_note = f", {len(out_atts)} attachment(s)" if out_atts else ""
        print(f"    - OK: frames, tracks, chapters{att_note} match the input.")

        print("Moving files to final destinations...")
        for dest in dests:
            if dest.exists() or dest.is_symlink():
                raise FileExistsError(f"destination already exists: {dest}")
        safe_move(mux_tmp, completed_dest)
        safe_move(file_path, original_dest)
        if table_path:
            try:
                safe_move(table_path, table_dest)
            except OSError as exc:
                print(f"    - WARNING: could not move {table_path.name} to {table_dest}: {exc}", file=sys.stderr)
    finally:
        for tmp in temps:
            if tmp.exists():
                print(f"    Deleting: {tmp}")
                tmp.unlink(missing_ok=True)


def missing_tools():
    return [tool for tool in REQUIRED_TOOLS if not shutil.which(tool)]


def grav1synth_hint_lines(missing):
    if "grav1synth" not in missing:
        return []
    return [
        f"grav1synth: {GRAV1SYNTH_URL}",
        "  cargo install grav1synth",
        "  Then put the binary on PATH (for example ~/bin).",
    ]


def check_tools(report_only=False):
    """Exit if a required program is missing. --check prints every line and does not apply grain."""
    missing = missing_tools()
    if not report_only:
        if missing:
            print(f"Required tool(s) not found in PATH: {', '.join(missing)}")
            for line in grav1synth_hint_lines(missing):
                print(line)
            sys.exit(1)
        return

    print("Check (no grain apply)")
    for tool in REQUIRED_TOOLS:
        state = "MISSING" if tool in missing else "OK"
        suffix = f"  {GRAV1SYNTH_URL}" if tool == "grav1synth" and tool in missing else ""
        print(f"  {state:7} {tool}{suffix}")
    dav1d = "ffprobe" not in missing and has_libdav1d()
    print(f"  {'OK' if dav1d else 'MISSING':7} ffprobe libdav1d decoder (needed only for <name>{TABLE_SUFFIX} grain tables)")
    for line in grav1synth_hint_lines(missing):
        print(line)
    if missing:
        print(f"Missing required tools: {', '.join(missing)}")
        sys.exit(1)
    if not dav1d:
        print("ffprobe has no libdav1d decoder: --iso/--preset work, grain tables do not.")
    print("All required tools are available.")


def table_for(file_path, table_mode):
    if table_mode == "ignore":
        return None
    table = file_path.with_suffix(TABLE_SUFFIX)
    return table if table.is_file() else None


def move_table_with(table_path, folder, console):
    """Keep a table next to its movie when the movie goes to failed/ or skipped/."""
    if not table_path or not table_path.exists():
        return
    folder.mkdir(exist_ok=True, parents=True)
    dest = folder / table_path.name
    try:
        safe_move(table_path, dest)
        console.write(f"Moved to {dest}\n")
    except OSError as e:
        console.write(f"ERROR: Could not move '{table_path.name}': {e}. Left in place.\n")


def main(grain_args, replace=False, table_mode="auto", fallback_label=None, reserved_threads=RESERVED_THREADS):
    signal.signal(signal.SIGINT, on_sigint)
    plan = cpu_plan(reserved_threads)
    threads = apply_cpu_plan(plan)
    check_tools()

    current_dir = Path(".")
    if not list_source_mkvs(current_dir):
        print("No MKV files found to process. Exiting.")
        return
    if table_mode != "ignore" and any(table_for(f, table_mode) for f in list_source_mkvs(current_dir)):
        if not has_libdav1d():
            sys.exit("Grain tables found, but ffprobe has no libdav1d decoder (needed for the calibration pass). "
                     "Install an ffmpeg with libdav1d, or run with --ignore-tables.")
    for d in (DIR_COMPLETED, DIR_ORIGINAL, DIR_CONV_LOGS, DIR_FAILED):
        d.mkdir(exist_ok=True, parents=True)
    replace_note = " --replace" if replace else ""
    if table_mode == "ignore":
        print(f"av1grain: {' '.join(grain_args)}{replace_note} (grain tables ignored)")
    elif table_mode == "only":
        print(f"av1grain: grain tables only (<name>{TABLE_SUFFIX} next to each MKV){replace_note}")
    else:
        print(f"av1grain: <name>{TABLE_SUFFIX} next to an MKV wins; without a table: {' '.join(grain_args)}{replace_note}")
    print(f"CPU affinity: {affinity_log_line(plan)} ({threads} decode threads)")

    any_failed = False
    unmoved = set()

    while True:
        files = [f for f in list_source_mkvs(current_dir) if f.resolve() not in unmoved]
        if not files:
            print("No more .mkv files found to process in the current directory. The script will now exit.")
            break
        file_path = files[0]
        width = shutil.get_terminal_size(fallback=(80, 24)).columns
        print("-" * width)
        log_file_path = DIR_CONV_LOGS / f"{file_path.stem}.log"
        console_out, console_err = sys.stdout, sys.stderr
        started = datetime.now()

        # Quick pre-check: only AV1 MKVs are processed; non-AV1 files are skipped
        # cleanly without touching or creating skipped/ unless actually needed.
        src_id = None
        skip_reason = None
        try:
            src_id = run_json(["mkvmerge", "-J", safe_path_arg(file_path)])
            _, skip_reason = check_av1_source(src_id)
        except KeyboardInterrupt:
            print("\nInterrupted. File left in place.")
            sys.exit(130)
        except Exception:
            # Let the normal processing block log and move unreadable files to failed/.
            src_id = None

        table_path = table_for(file_path, table_mode)

        if skip_reason is not None:
            DIR_SKIPPED.mkdir(exist_ok=True, parents=True)
            dest = DIR_SKIPPED / file_path.name
            try:
                safe_move(file_path, dest)
                move_table_with(table_path, DIR_SKIPPED, console_out)
            except OSError as e:
                any_failed = True
                unmoved.add(file_path.resolve())
                log_file_path.write_text(
                    f"SKIPPED (LEFT IN PLACE): {file_path.name}\n"
                    f"Reason: {skip_reason}\n"
                    f"Error: {e}\n"
                    f"Time: {started.strftime('%Y-%m-%d %H:%M:%S')}\n",
                    encoding="utf-8",
                )
                print(f"Skipping: {file_path.name} ({skip_reason})")
                print(f"ERROR: Could not move '{file_path.name}': {e}. Left in place.", file=sys.stderr)
                continue
            log_file_path.write_text(
                f"SKIPPED: {file_path.name}\n"
                f"Reason: {skip_reason}\n"
                f"Time: {started.strftime('%Y-%m-%d %H:%M:%S')}\n"
                f"Moved to: {dest}\n",
                encoding="utf-8",
            )
            print(f"Skipping: {file_path.name} ({skip_reason})")
            print(f"Moved to {dest}")
            continue

        print(f"Processing: {file_path.name}")
        failed = False
        with open(log_file_path, "w", encoding="utf-8", buffering=1) as log:
            sys.stdout = Tee(log, console_out)
            sys.stderr = Tee(log, console_err)
            try:
                print(f"STARTING LOG FOR: {file_path.name}")
                print(f"Processing started at: {started}")
                if table_path:
                    print(f"Grain: measured table {table_path.name} (wins over {fallback_label})")
                elif table_mode == "only":
                    print("Grain: no table found (--tables-only)")
                else:
                    print(f"Grain: {' '.join(grain_args)} (no {file_path.stem}{TABLE_SUFFIX} found)")
                process_file(file_path, grain_args, src_id=src_id, table_path=table_path,
                             replace=replace, require_table=(table_mode == "only"), threads=threads)
            except KeyboardInterrupt:
                print("\nInterrupted. File left in place, temp files removed.")
                sys.stdout, sys.stderr = console_out, console_err
                sys.exit(130)
            except Exception as e:
                if INTERRUPTED:
                    print("\nInterrupted. File left in place, temp files removed.")
                    sys.stdout, sys.stderr = console_out, console_err
                    sys.exit(130)
                print(f"ERROR: An error occurred while processing '{file_path.name}': {e}", file=sys.stderr)
                failed = True
            finally:
                runtime = str(datetime.now() - started).split(".")[0]
                print(f"FINISHED LOG FOR: {file_path.name} (runtime {runtime})")
                sys.stdout, sys.stderr = console_out, console_err
        if failed:
            any_failed = True
            if file_path.exists():
                failed_dest = DIR_FAILED / file_path.name
                try:
                    safe_move(file_path, failed_dest)
                    console_err.write(f"Moved to {failed_dest}\n")
                    move_table_with(table_path, DIR_FAILED, console_err)
                except OSError as e:
                    unmoved.add(file_path.resolve())
                    console_err.write(f"ERROR: Could not move '{file_path.name}': {e}. Left in place.\n")

    if any_failed:
        sys.exit(1)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        prog="av1grain.py",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description="""\
Add AV1 film grain synthesis to every MKV in the current folder, one file at a time,
with grav1synth (no re-encode: the grain is only signalled in the AV1 headers and
the decoder/player draws it). The AV1 video track is extracted into a video-only
intermediate for grav1synth and remuxed back with mkvmerge so audio, subs,
attachments (fonts, cover art), chapters, tags and names stay untouched.

Folders (created in the current folder, like xav_automation.py):
  completed/   files with grain added
  original/    the untouched input files
  skipped/     non-AV1 inputs (only created when a file is skipped)
  failed/      inputs that failed (e.g. already has grain, check mismatch)
  conv_logs/   one log per file (simplified entry for skipped files)

Default (no grain option given, and no <name>.tbl next to the MKV): --preset MaxMid.
Use either --iso or --preset, not both. (Av1an's --photon-noise N corresponds to
--iso N*100, luma only unless --chroma is also given.)

Grain tables: if <name>.tbl sits next to <name>.mkv (mdegrain.py writes one per
movie, measured from the grainy original), that table is applied to that movie
and wins over --iso and --preset (the log says so). MKVs without a table use
--iso / --preset as usual. A calibration pass (one extra grav1synth run and a
libdav1d decode) reorders the table, because grav1synth hands out table entries
in AV1 decode order; a second decode verifies every frame afterwards. The
table's frame count must match the movie. The used table moves with the input
(original/, failed/ or skipped/).
  --tables-only     MKVs without a table go to failed/
  --ignore-tables   never use tables

--check reports the CPU plan, grav1synth, mkvmerge, ffprobe and libdav1d, then exits.
It does not apply grain. grav1synth is at https://github.com/rust-av/grav1synth.

CPU pin matches mdegrain.py and xav_automation.py: counts logical CPUs and leaves
the last --reserve-threads (default 2) free, so a 32-thread CPU runs on CPUs 0-29.
libdav1d calibration and verify decodes use those allowed threads.""",
        epilog="""\
examples:
  av1grain.py --check
      check that grav1synth, mkvmerge and ffprobe are on PATH

  av1grain.py
      default: --preset MaxMid (or <name>.tbl when a measured table sits next to the MKV)

  av1grain.py --iso 400
      light grain (= Av1an --photon-noise 4), e.g. clean modern shows / anime

  av1grain.py --iso 800
      = Av1an --photon-noise 8

  av1grain.py --iso 1200
      = Av1an --photon-noise 12, "normal" TV shows

  av1grain.py --iso 1600
      = Av1an --photon-noise 16, grainier film-based shows

  av1grain.py --iso 2400
      = Av1an --photon-noise 24, heavy grain (old film)

  av1grain.py --iso 800 --chroma
      photon-noise grain also on the colour planes (= Av1an --photon-noise 8 --chroma-noise)

  av1grain.py --preset 16mm
      16mm film stock preset (Fujifilm Eterna 250D)

  av1grain.py --preset Classic35-2
      Super 35mm preset with Kodak Vision3 250D

  av1grain.py --iso 400 --replace
      overwrite grain that is already in the files

  av1grain.py --preset 16mm
      with movie.2016.mkv + movie.2016.tbl and show.s01e01.mkv in the folder:
      movie.2016.mkv gets its measured table, show.s01e01.mkv gets 16mm

  av1grain.py --tables-only
      apply only measured tables; MKVs without <name>.tbl go to failed/

  av1grain.py --reserve-threads 4
      leave the last 4 logical CPUs free (default = 2; 32 threads -> CPUs 0-27)

Av1an --photon-noise N  ->  --iso N*100   (4 -> 400, 8 -> 800, 12 -> 1200, 16 -> 1600)

presets: Super8, MaxMid, 16mm, Classic35, Modern35
stock suffix (16mm, Classic35, Modern35): none = Fujifilm Eterna 250D,
  -1 = Fujifilm Eterna 500T, -2 = Kodak Vision3 250D, -3 = Kodak Vision3 200T
see also: grav1synth presets""",
    )
    g = parser.add_mutually_exclusive_group()
    g.add_argument("--iso", type=int, metavar="N",
                   help="photon-noise grain strength, 100-6400 recommended (= Av1an --photon-noise N * 100)")
    g.add_argument("--preset", metavar="NAME",
                   help=f"built-in film stock preset, e.g. MaxMid, 16mm, or Classic35-2 (default: {DEFAULT_PRESET})")
    parser.add_argument("--chroma", action="store_true", help="with --iso: add grain to chroma as well")
    parser.add_argument("--replace", action="store_true", help="overwrite existing grain (otherwise such files go to failed/)")
    t = parser.add_mutually_exclusive_group()
    t.add_argument("--tables-only", action="store_true",
                   help=f"apply only <name>{TABLE_SUFFIX} grain tables; MKVs without one go to failed/")
    t.add_argument("--ignore-tables", action="store_true",
                   help=f"never use <name>{TABLE_SUFFIX} grain tables; always --iso/--preset")
    parser.add_argument(
        "--reserve-threads",
        type=int,
        default=RESERVED_THREADS,
        metavar="N",
        help=(
            "Logical CPUs at the high end that av1grain and its child processes must not use "
            f"(default: {RESERVED_THREADS}; 32 threads -> CPUs 0-29). "
            "Same reservation as mdegrain.py and xav_automation.py. "
            "libdav1d calibration and verify decodes use the CPUs that remain."
        ),
    )
    parser.add_argument("--check", action="store_true",
                        help="Show the CPU plan and check required programs, then exit. Does not apply grain. "
                             f"Prints {GRAV1SYNTH_URL} when grav1synth is missing.")
    a = parser.parse_args()
    if a.reserve_threads < 0:
        parser.error("--reserve-threads must be >= 0")
    if a.check:
        print(f"CPU plan: {affinity_log_line(cpu_plan(a.reserve_threads))}")
        check_tools(report_only=True)
        sys.exit(0)
    if a.iso is not None and a.iso < 1:
        parser.error("--iso must be >= 1")
    if a.tables_only and (a.iso is not None or a.preset is not None or a.chroma):
        parser.error("--tables-only applies only grain tables; drop --iso / --preset / --chroma")
    if a.chroma and a.iso is None:
        parser.error("--chroma only works with --iso")
    explicit = a.iso is not None or a.preset is not None
    if a.iso is None and a.preset is None:
        a.preset = DEFAULT_PRESET
    grain = ["--iso", str(a.iso)] if a.iso is not None else ["--preset", a.preset]
    if a.chroma:
        grain.append("--chroma")
    label = " ".join(grain) if explicit else f"the default --preset {DEFAULT_PRESET}"
    mode = "only" if a.tables_only else "ignore" if a.ignore_tables else "auto"
    main(grain, replace=a.replace, table_mode=mode, fallback_label=label, reserved_threads=a.reserve_threads)
