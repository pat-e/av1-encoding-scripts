#!/usr/bin/env python3

# mdegrain.py - standalone denoise. Output goes straight into the xav_automation.py queue.
#
# cd into a folder of MKVs and run `mdegrain.py`. For every *.mkv in that folder:
#   1. If packets are not CFR, or MediaInfo says VFR: convert to CFR in-memory via
#      ffms2 (fpsnum/fpsden) when possible; fall back to HandBrake --cfr --rate or
#      ffmpeg -fps_mode cfr if timestamps are negative or FPS cannot be parsed.
#   2. Promote to 16-bit 4:2:0 (Spline36 for RGB/4:2:2/4:4:4; lossless bit-shift
#      for 8/10/12-bit 4:2:0), run resolution-adaptive MDegrain2 (mvtools), then
#      error-diffusion dither to yuv420p10le (the format xav always encodes).
#      Strength: default thsad 250, --low 150, --high 350, or --thsad N (thsadc = thsad // 2).
#   3. Encode to visually transparent yuv420p10le (normal GOP, no fastdecode bloat):
#        <=1080p SDR        -> libx264 10-bit CRF 0 veryfast yuv420p10le
#        above 1080p or HDR -> libx265 10-bit CRF 0 superfast yuv420p10le
#      Neither 10-bit x264 CRF 0 (QP 12) nor x265 CRF 0 is bit-exact, avoiding
#      2.5-3.5x lossless filesize bloat while staying visually transparent for xav.
#   4. mkvmerge: new video first, then everything from the source except its video
#   5. Grain table (default --grain-table pair): SvtFgEssential compares the grainy
#      source frames (piped from the same VapourSynth clip, before MDegrain2) with the
#      denoised encode and writes completed/<name>.tbl, the grain that was removed,
#      one entry per frame. --grain-table auto measures the source alone
#      (--strength -1, with SvtScdEssential scene cuts); off skips it. A failed or
#      missing measurement only warns: the denoised file is still completed.
#      av1grain.py later applies <name>.tbl to the AV1 encode of <name>.mkv.
#   6. Result -> completed/<same name>, source -> original/<same name>,
#      on error the source -> failed/<same name>. One log per file in conv_logs/.
# CPU pin matches xav_automation.py. Detect the logical CPUs, leave the last
# --reserve-threads (default 2) free, and run on the first cores (32 threads
# → 0-29). The process mask is set directly so VapourSynth stays inside it.
# ffmpeg, HandBrake, and mkvmerge inherit that mask.

import argparse
from fractions import Fraction
import json
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

DIR_COMPLETED = Path("completed")
DIR_ORIGINAL = Path("original")
DIR_CONV_LOGS = Path("conv_logs")
DIR_FAILED = Path("failed")
TMP_SUFFIX = ".mdeg-tmp.mkv"
CFR_TMP_SUFFIX = ".mdeg-cfr.mkv"
TABLE_SUFFIX = ".tbl"
GRAIN_TABLE_MODES = ("pair", "auto", "off")
DEFAULT_GRAIN_TABLE = "pair"
FG_TOOL = "SvtFgEssential"
SCD_TOOL = "SvtScdEssential"
FG_MAX_JOBS = 256
REQUIRED_TOOLS = ["ffmpeg", "ffprobe", "mkvmerge", "mediainfo"]
# namespace, install name. ffms2 lives in /usr/lib/vapoursynth and needs the profile.d path.
REQUIRED_PLUGINS = (
    ("ffms2", "ffms2"),
    ("mv", "vapoursynth-plugin-mvtools"),
    ("zsmooth", "vapoursynth-plugin-zsmooth-bin"),
)
PLUGIN_PATH_FILE = Path("/etc/profile.d/vapoursynth-plugins.sh")
PLUGIN_PATH_LINE = (
    "echo 'export VAPOURSYNTH_EXTRA_PLUGIN_PATH=/usr/lib/vapoursynth' "
    "| sudo tee /etc/profile.d/vapoursynth-plugins.sh"
)

DEFAULT_THSAD = 250
THSAD_LOW = 150
THSAD_HIGH = 350
# Cap VapourSynth framebuffer cache so 30 threads at 4K cannot balloon RAM.
MAX_VS_CACHE_MIB = 8192
# Same reservation as xav_automation.py. 32 threads → CPUs 0-29.
RESERVED_THREADS = 2
INTERRUPTED = False  # set by Ctrl+C, so a dying child is never counted as a failure

# Resolution tiers for codec selection and MDegrain2 block size.
HEIGHT_SD = 576
HEIGHT_4K = 1080
XAV_PIX_FMTS = {"yuv420p", "yuv420p10le"}

# Packet-PTS CFR probe, copied from xav_automation.py. Fail closed.
# 1.2% is too tight for MKV 1ms ticks (24 fps = 41ms vs 42ms).
# A handful of outliers is GOP-start / window-edge noise, not VFR.
CFR_DURATION_REL_TOL = 0.012
CFR_DURATION_ABS_TOL = 0.002
CFR_PTS_MERGE = 0.0005
CFR_MAX_OUTLIER_RATIO = 0.01
CFR_MAX_OUTLIER_ABS = 4
CFR_EDGE_DROP = 1
CFR_MIN_PACKETS = 120
CFR_PROBE_PACKETS = 800
CFR_HEADER_FPS_REL_TOL = 0.03

HDR_TRANSFER_MARKERS = (
    "smpte2084", "smpte st 2084", "pq", "bt.2100", "bt2100",
    "arib-std-b67", "arib std-b67", "hlg", "hybrid log-gamma",
)
HDR_FORMAT_MARKERS = ("hdr10", "hdr10+", "dolby vision", "dolbyvision", "hlg")
HLG_MARKERS = ("arib-std-b67", "arib std-b67", "hlg", "hybrid log-gamma")
HDR_TRACK_KEYS = (
    "HDR_Format", "HDR_Format_String", "HDR_Format_Compatibility",
    "transfer_characteristics", "TransferCharacteristics",
    "Transfer_characteristics", "colour_transfer", "color_transfer",
)

# ffmpeg color name -> Matroska Colour element. Names x264 and x265 both accept.
PRIMARIES_ISO = {
    "bt709": 1, "bt470m": 4, "bt470bg": 5, "smpte170m": 6, "smpte240m": 7,
    "film": 8, "bt2020": 9, "smpte428": 10, "smpte431": 11, "smpte432": 12,
}
TRANSFER_ISO = {
    "bt709": 1, "smpte170m": 6, "smpte240m": 7, "linear": 8,
    "iec61966-2-4": 11, "iec61966-2-1": 13, "bt2020-10": 14, "bt2020-12": 15,
    "smpte2084": 16, "smpte428": 17, "arib-std-b67": 18,
}
MATRIX_ISO = {
    "gbr": 0, "rgb": 0, "bt709": 1, "fcc": 4, "bt470bg": 5, "smpte170m": 6,
    "smpte240m": 7, "ycgco": 8, "bt2020nc": 9, "bt2020c": 10,
}
ISO_PRIMARIES = {v: k for k, v in PRIMARIES_ISO.items()}
ISO_TRANSFER = {v: k for k, v in TRANSFER_ISO.items()}
ISO_MATRIX = {v: k for k, v in MATRIX_ISO.items() if k != "rgb"}

# ffprobe chroma_location -> (x264/x265 chromaloc, mkvmerge --chroma-siting or None, zimg chromaloc_s)
CHROMA_LOC_INFO = {
    "left": (0, "1,2", "left"),
    "center": (1, "2,2", "center"),
    "topleft": (2, "1,1", "top_left"),
    "top": (3, "2,1", "top"),
    "bottomleft": (4, None, "bottom_left"),
    "bottom": (5, None, "bottom"),
}

# Common NTSC decimal FPS -> exact rational (ffms2 CFR needs integer num/den).
COMMON_NTSC_FPS = (
    (24000 / 1001, (24000, 1001)),
    (30000 / 1001, (30000, 1001)),
    (48000 / 1001, (48000, 1001)),
    (60000 / 1001, (60000, 1001)),
    (120000 / 1001, (120000, 1001)),
)

_X264_10BIT = None


def on_sigint(signum, frame):
    global INTERRUPTED
    INTERRUPTED = True
    raise KeyboardInterrupt


class Tee:
    """Write to the log file and the real console at the same time."""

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

    def isatty(self):
        return any(getattr(f, "isatty", lambda: False)() for f in self.files)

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


class ProgressLine:
    """Single-line live progress written to the TTY only (never pollutes conv_logs/)."""

    def __init__(self, label, total):
        self.label = label
        self.total = max(0, int(total or 0))
        self.tty = tty_stream()
        self.start = time.monotonic()
        self.last_draw = 0.0
        self.last_len = 0
        self._lock = threading.Lock()

    def update(self, done, total=None):
        if not self.tty:
            return
        total = self.total if total is None else max(0, int(total))
        if total <= 0:
            return
        done = max(0, int(done))
        now = time.monotonic()
        with self._lock:
            if done < total and (now - self.last_draw) < 0.25:
                return
            elapsed = max(now - self.start, 0.001)
            fps = done / elapsed
            pct = min(100.0, 100.0 * done / total)
            if elapsed >= 0.5 and done < total and fps > 0:
                eta = format_duration((total - done) / fps)
            elif done >= total:
                eta = "00:00"
            else:
                eta = "--:--"
            msg = f"      {self.label}: {pct:5.1f}% ({done}/{total} frames, {fps:.0f} fps, ETA {eta})"
            pad = max(0, self.last_len - len(msg))
            try:
                self.tty.write(f"\r{msg}{' ' * pad}")
                self.tty.flush()
            except Exception:
                return
            self.last_len = len(msg)
            self.last_draw = now

    def clear(self):
        if not self.tty:
            return
        with self._lock:
            if self.last_len:
                try:
                    self.tty.write("\r" + " " * self.last_len + "\r")
                    self.tty.flush()
                except Exception:
                    pass
                self.last_len = 0


def safe_path_arg(path):
    """Avoid leading '-' or '@' being parsed as CLI options or mkvmerge option files."""
    text = str(path)
    if text.startswith(("-", "@")):
        return str(Path(path).resolve())
    return text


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
    """CPU list and counts. Same rule as xav_automation.xav_cpu_plan.

    The last `reserved` logical CPUs stay free. Too few CPUs → use all of the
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
    """Pin this process. Later children, including ffmpeg, inherit the mask."""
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
    """Pin this process to the plan. Returns how many CPUs the mask actually holds.

    VapourSynth runs in this process, so a taskset wrapper on ffmpeg alone
    would still leave the denoise on the reserved cores. Children inherit.
    """
    if sys.platform == "win32":
        apply_windows_affinity(plan["mask"])
        return plan["allowed"]
    wanted = set(plan["cpus"] if plan.get("cpus") is not None else range(plan["allowed"]))
    try:
        os.sched_setaffinity(0, wanted)
    except AttributeError:
        print("CPU affinity is not available on this platform. Limiting thread counts only.")
        return plan["allowed"]
    except OSError as exc:
        raise RuntimeError(f"Could not pin CPUs {plan['cpu_list']}: {exc}") from exc
    actual = sorted(os.sched_getaffinity(0))
    if set(actual) != wanted:
        plan["allowed"] = len(actual)
        plan["cpu_list"] = format_cpu_list(actual)
        plan["cpus"] = actual
    return len(actual)


def run_json(cmd):
    return json.loads(subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                     check=True, text=True).stdout)


def file_is_usable(path):
    try:
        return path.exists() and path.is_file() and path.stat().st_size > 0
    except OSError:
        return False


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


def pipe_output(stream):
    while True:
        chunk = stream.read(256)
        if not chunk:
            break
        sys.stdout.write(chunk.decode("utf-8", errors="replace"))
        sys.stdout.flush()


def run_logged(args):
    """Run a command. Its output is teed to the console and the log file."""
    print(f"    - Running: {' '.join(str(a) for a in args)}")
    kwargs = {
        "stdout": subprocess.PIPE,
        "stderr": subprocess.STDOUT,
        "bufsize": 0,
    }
    if sys.platform != "win32":
        kwargs["start_new_session"] = True
    proc = subprocess.Popen(args, **kwargs)
    try:
        pipe_output(proc.stdout)
    except BaseException:
        stop_proc(proc)
        raise
    ret = proc.wait()
    if ret != 0:
        raise RuntimeError(f"{args[0]} exited with code {ret}")


def list_source_mkvs(current_dir):
    return sorted(f for f in current_dir.glob("*.mkv")
                  if f.is_file() and not f.name.startswith("."))


def mediainfo_json(path):
    # -f so HDR_Format and the original frame rate are present.
    return run_json(["mediainfo", "--Output=JSON", "-f", safe_path_arg(path)])


def video_track(media_info):
    for track in media_info.get("media", {}).get("track", []):
        if track.get("@type") == "Video":
            return track
    return None


def video_height(track):
    if not track:
        return 0
    try:
        return int(float(str(track.get("Height", "0")).split()[0]))
    except (TypeError, ValueError):
        return 0


def video_bit_depth(track):
    if not track:
        return 8
    raw = track.get("BitDepth") or track.get("Bit_depth") or "8"
    try:
        return int(float(str(raw).split()[0]))
    except (TypeError, ValueError):
        return 8


def video_fps(track, source_file=None):
    """MediaInfo original rate first. ffprobe r_frame_rate is often a fake 29.97 on MKV."""
    if track:
        orig_str = track.get("FrameRate_Original_String") or ""
        match = re.search(r"\((\d+/\d+)\)", str(orig_str))
        if match:
            return match.group(1)
        orig_num = track.get("FrameRate_Original_Num")
        orig_den = track.get("FrameRate_Original_Den")
        if orig_num and orig_den:
            return f"{orig_num}/{orig_den}"
        orig = track.get("FrameRate_Original")
        if orig:
            return str(orig).split()[0]
        num, den = track.get("FrameRate_Num"), track.get("FrameRate_Den")
        if num and den:
            return f"{num}/{den}"
        fr = track.get("FrameRate")
        if fr:
            return str(fr).split()[0]
    if source_file:
        try:
            info = run_json([
                "ffprobe", "-v", "error", "-select_streams", "v:0",
                "-show_entries", "stream=avg_frame_rate,r_frame_rate",
                "-of", "json", safe_path_arg(source_file),
            ])
            streams = info.get("streams") or []
            if streams:
                for key in ("avg_frame_rate", "r_frame_rate"):
                    val = streams[0].get(key)
                    if val and val not in ("0/0", "0"):
                        return val
        except (subprocess.CalledProcessError, json.JSONDecodeError, TypeError, ValueError):
            pass
    return None


def video_chroma(track):
    if not track:
        return ""
    raw = track.get("ChromaSubsampling") or track.get("Chroma_subsampling") or ""
    match = re.search(r"(\d:\d:\d)", str(raw))
    return match.group(1) if match else ""


def video_color_space(track):
    if not track:
        return ""
    return str(track.get("ColorSpace") or track.get("Color_space") or "").upper()


def _fps_float(raw):
    if not raw:
        return None
    raw = str(raw).split()[0]
    try:
        if "/" in raw:
            num, den = map(float, raw.split("/", 1))
            return (num / den) if den else None
        return float(raw)
    except (TypeError, ValueError):
        return None


def _hdr_text(track):
    if not track:
        return ""
    parts = []
    for key in HDR_TRACK_KEYS:
        val = track.get(key)
        if val:
            parts.append(str(val).lower())
    return " ".join(parts)


def is_hdr(track):
    """True HDR (PQ/HLG/DoVi). 10-bit BT.709 Hi10p is SDR, not HDR."""
    text = _hdr_text(track)
    if any(marker in text for marker in HDR_FORMAT_MARKERS):
        return True
    return any(marker in text for marker in HDR_TRANSFER_MARKERS)


def is_hlg(track):
    return any(marker in _hdr_text(track) for marker in HLG_MARKERS)


def is_4k_path(track):
    return video_height(track) > HEIGHT_4K


def is_4k_or_hdr(track):
    return is_4k_path(track) or is_hdr(track)


def x264_supports_10bit():
    """libx264 is 10-bit capable on some builds and 8-bit only on others."""
    global _X264_10BIT
    if _X264_10BIT is None:
        try:
            out = subprocess.run(
                ["ffmpeg", "-hide_banner", "-h", "encoder=libx264"],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                text=True, check=False,
            ).stdout
        except OSError:
            out = ""
        line = next((ln for ln in out.splitlines() if "Supported pixel formats" in ln), "")
        _X264_10BIT = "yuv420p10le" in line.split()
    return _X264_10BIT


def codec_plan(track):
    """xav-compatible yuv420p10le, normal GOP, visually transparent (no fastdecode bloat).

    MDegrain2 runs in 16-bit and dithers to yuv420p10le (what xav always encodes).
    <=1080p SDR uses libx264 10-bit CRF 0 veryfast (QP 12, fast encode, ~2.6x smaller
    than -qp 0). Above 1080p or HDR uses libx265 10-bit CRF 0 superfast (~3x smaller
    than lossless, native HDR10 SEI).
    """
    if is_4k_or_hdr(track):
        kind = "HDR" if is_hdr(track) else "above 1080p"
        return {
            "codec": "libx265",
            "preset": "superfast",
            "pix_fmt": "yuv420p10le",
            "bit_depth": 10,
            "hb_encoder": "x265_10bit",
            "label": f"libx265 10-bit CRF 0 superfast yuv420p10le, normal GOP ({kind})",
            "bit_exact": False,
        }
    if not x264_supports_10bit():
        return {
            "codec": "libx265",
            "preset": "superfast",
            "pix_fmt": "yuv420p10le",
            "bit_depth": 10,
            "hb_encoder": "x265_10bit",
            "label": "libx265 10-bit CRF 0 superfast yuv420p10le, normal GOP (ffmpeg libx264 has no yuv420p10le)",
            "bit_exact": False,
        }
    return {
        "codec": "libx264",
        "preset": "veryfast",
        "pix_fmt": "yuv420p10le",
        "bit_depth": 10,
        "hb_encoder": "x264_10bit",
        "label": "libx264 10-bit CRF 0 veryfast yuv420p10le, normal GOP (<=1080p SDR)",
        "bit_exact": False,
    }


def detect_vfr(media_info):
    """MediaInfo FrameRate_Mode. Same target-FPS choice as xav_automation.py."""
    is_vfr = False
    target_cfr_fps = None
    track = video_track(media_info)
    if not track:
        return is_vfr, target_cfr_fps

    frame_rate_mode = track.get("FrameRate_Mode")
    if not (frame_rate_mode and frame_rate_mode.upper() in ["VFR", "VARIABLE"]):
        print("    - Video appears to be CFR or FrameRate_Mode not specified as VFR/Variable by MediaInfo.")
        return is_vfr, target_cfr_fps

    is_vfr = True
    print(f"    - Detected VFR based on MediaInfo FrameRate_Mode: {frame_rate_mode}")
    original_fps_str = track.get("FrameRate_Original_String")
    if original_fps_str:
        match = re.search(r"\((\d+/\d+)\)", original_fps_str)
        if match:
            target_cfr_fps = match.group(1)
        else:
            target_cfr_fps = track.get("FrameRate_Original")
    if not target_cfr_fps:
        target_cfr_fps = track.get("FrameRate_Original")
    if not target_cfr_fps:
        target_cfr_fps = track.get("FrameRate")
        if target_cfr_fps:
            print(f"    - Using MediaInfo FrameRate ({target_cfr_fps}) as fallback for HandBrake target FPS.")
    if target_cfr_fps:
        print(f"    - Target CFR for HandBrake: {target_cfr_fps}")
        if isinstance(target_cfr_fps, str) and "/" in target_cfr_fps:
            try:
                num, den = map(float, target_cfr_fps.split("/"))
                target_cfr_fps = f"{num / den:.3f}"
                print(f"    - Converted fractional FPS to decimal for HandBrake: {target_cfr_fps}")
            except ValueError:
                print(f"    - Warning: Could not parse fractional FPS '{target_cfr_fps}'. HandBrake will still run.")
    else:
        print("    - Warning: VFR detected, but could not determine target CFR. HandBrake will still run.")
    return is_vfr, target_cfr_fps


def _read_video_packets(source_file, limit):
    """First `limit` video packets. None on hard failure."""
    interval_cmd = [
        "ffprobe", "-v", "error", "-select_streams", "v:0",
        "-show_entries", "packet=pts_time,dts_time,duration_time",
        "-read_intervals", f"%+#{limit}",
        "-of", "json",
        safe_path_arg(source_file),
    ]
    try:
        packets = run_json(interval_cmd).get("packets") or []
        if packets:
            return packets[:limit]
    except (subprocess.CalledProcessError, json.JSONDecodeError, TypeError):
        pass
    csv_cmd = [
        "ffprobe", "-v", "error", "-select_streams", "v:0",
        "-show_entries", "packet=pts_time,dts_time,duration_time",
        "-of", "csv=p=0:nokey=1",
        safe_path_arg(source_file),
    ]
    try:
        proc = subprocess.Popen(
            csv_cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
        )
        packets = []
        assert proc.stdout is not None
        for line in proc.stdout:
            parts = [p.strip() for p in line.strip().split(",")]
            if not parts:
                continue
            packets.append({
                "pts_time": parts[0] if len(parts) > 0 else None,
                "dts_time": parts[1] if len(parts) > 1 else None,
                "duration_time": parts[2] if len(parts) > 2 else None,
            })
            if len(packets) >= limit:
                break
        proc.kill()
        proc.wait()
        return packets
    except (OSError, subprocess.SubprocessError):
        return None


def probe_true_cfr(source_file, track=None):
    """Return (is_true_cfr, reason, nominal_fps). Fail closed on any doubt.

    Uses unique display PTS (merge same-frame NALs). Allows ±2ms so 24 fps
    MKV files with 41ms/42ms ticks still count as CFR.
    """
    packets = _read_video_packets(source_file, CFR_PROBE_PACKETS)
    if packets is None:
        return False, "ffprobe error", None
    times = []
    for packet in packets:
        raw = packet.get("pts_time")
        if raw in (None, "", "N/A"):
            raw = packet.get("dts_time")
        try:
            value = float(raw)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(value):
            continue
        if value < 0:
            return False, "negative timestamp", None
        times.append(value)
    if len(times) < CFR_MIN_PACKETS:
        return False, f"too few packets ({len(times)})", None
    times.sort()
    unique = []
    for value in times:
        if unique and abs(value - unique[-1]) < CFR_PTS_MERGE:
            continue
        unique.append(value)
    if len(unique) < CFR_MIN_PACKETS:
        return False, f"too few unique PTS ({len(unique)})", None
    durations = [second - first for first, second in zip(unique, unique[1:])]
    if len(durations) < CFR_MIN_PACKETS:
        return False, f"too few durations ({len(durations)})", None
    if len(durations) > CFR_EDGE_DROP * 2 + 8:
        measured = durations[CFR_EDGE_DROP:-CFR_EDGE_DROP]
    else:
        measured = durations
    ordered = sorted(measured)
    mid = len(ordered) // 2
    if len(ordered) % 2:
        median = ordered[mid]
    else:
        median = 0.5 * (ordered[mid - 1] + ordered[mid])
    if median <= 0:
        return False, "non-positive median duration", None
    slop = max(median * CFR_DURATION_REL_TOL, CFR_DURATION_ABS_TOL)
    outliers = sum(1 for duration in measured if abs(duration - median) > slop)
    allowed = max(CFR_MAX_OUTLIER_ABS, int(len(measured) * CFR_MAX_OUTLIER_RATIO))
    if outliers > allowed:
        pct = 100.0 * outliers / len(measured)
        return False, f"{pct:.1f}% outliers ({outliers}/{len(measured)}, slop={slop*1000:.1f}ms)", None
    fps = 1.0 / median
    header = _fps_float(video_fps(track, source_file) if track is not None else None)
    if header and header > 0:
        if abs(fps - header) / header > CFR_HEADER_FPS_REL_TOL:
            return False, f"header {header:.3f} fps vs packets {fps:.3f} fps", None
    return (
        True,
        f"median {median*1000:.2f} ms, {outliers}/{len(measured)} outliers, ~{fps:.3f} fps",
        f"{fps:.3f}",
    )


def handbrake_rate(track, source_file, vfr_target=None):
    """Always pass --rate. Prefer MediaInfo original FPS (never HandBrake's fake 29.97)."""
    raw = vfr_target or video_fps(track, source_file)
    if not raw:
        return None
    raw = str(raw).split()[0]
    if "/" in raw:
        try:
            num, den = map(float, raw.split("/", 1))
            if den:
                return f"{num / den:.3f}"
        except ValueError:
            return raw
    try:
        return f"{float(raw):.3f}"
    except ValueError:
        return raw


def prep_is_vfr(path):
    try:
        mode = (video_track(mediainfo_json(path)) or {}).get("FrameRate_Mode") or ""
    except Exception:
        return False
    return str(mode).upper() in ("VFR", "VARIABLE")


def intermediate_cfr_ok(path):
    """A CFR intermediate we just wrote. Short files cannot fill the packet probe."""
    if prep_is_vfr(path):
        return False, "MediaInfo still VFR"
    ok, reason, _nominal = probe_true_cfr(path)
    if ok or "too few" in reason:
        return True, reason
    return False, reason


def fps_rational(raw):
    """Parse an FPS string ('24000/1001', '23.976', '25') into (num, den) ints, or None."""
    if not raw:
        return None
    text = str(raw).split()[0]
    try:
        if "/" in text:
            num_s, den_s = text.split("/", 1)
            num, den = int(round(float(num_s))), int(round(float(den_s)))
            if num > 0 and den > 0:
                frac = Fraction(num, den)
                return frac.numerator, frac.denominator
            return None
        val = float(text)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(val) or val <= 0:
        return None
    for ntsc_val, pair in COMMON_NTSC_FPS:
        if abs(val - ntsc_val) < 0.002:
            return pair
    if abs(val - round(val)) < 1e-4:
        return int(round(val)), 1
    frac = Fraction(val).limit_denominator(100000)
    return frac.numerator, frac.denominator


def run_handbrake_cfr(source_file, output_file, plan, target_fps):
    """Video-only CFR fallback. Normal GOP, no fastdecode."""
    if not shutil.which("HandBrakeCLI"):
        print("    - HandBrakeCLI is not in PATH.")
        return False
    print(f"    - HandBrakeCLI CFR: encoder={plan['hb_encoder']} ({plan['label']}), rate {target_fps}")
    args = [
        "HandBrakeCLI",
        "--input", safe_path_arg(source_file),
        "--output", safe_path_arg(output_file),
        "--cfr",
        "--rate", str(target_fps),
        "--encoder", plan["hb_encoder"],
        "--quality", "0",
        "--encoder-preset", plan["preset"],
        "--audio", "none",
        "--subtitle", "none",
        "--crop-mode", "none",
        "--no-markers",
    ]
    try:
        run_logged(args)
    except RuntimeError as exc:
        print(f"    - Warning: {exc}")
        return False
    return file_is_usable(output_file)


def run_ffmpeg_cfr(source_file, output_file, plan, track, color):
    """Fallback when HandBrake produces nothing usable. Forced constant timestamps."""
    fps = video_fps(track, source_file)
    print(f"    - ffmpeg CFR fallback: {plan['label']}")
    args = [
        "ffmpeg", "-hide_banner", "-v", "error", "-stats", "-y",
        "-fflags", "+genpts",
        "-i", safe_path_arg(source_file),
        "-map", "0:v:0",
        *ffmpeg_codec_args(plan, color),
        "-fps_mode", "cfr",
    ]
    if fps:
        args += ["-r", str(fps)]
        print(f"    - Forcing CFR at {fps}")
    args += [
        "-an", "-sn", "-dn",
        "-map_metadata", "-1",
        "-map_chapters", "-1",
        safe_path_arg(output_file),
    ]
    try:
        run_logged(args)
    except RuntimeError as exc:
        print(f"    - Warning: {exc}")
        return False
    return file_is_usable(output_file)


def make_cfr_intermediate(file_path, track, is_vfr, target_cfr_fps, plan, color):
    """Write a video-only CFR intermediate via HandBrakeCLI (or ffmpeg fallback)."""
    cfr_file = file_path.with_name(f".{file_path.stem}{CFR_TMP_SUFFIX}")
    cfr_file.unlink(missing_ok=True)
    fps = handbrake_rate(track, file_path, target_cfr_fps if is_vfr else None)
    made = False
    if fps:
        made = run_handbrake_cfr(file_path, cfr_file, plan, fps)
        if made:
            ok, why = intermediate_cfr_ok(cfr_file)
            if not ok:
                print(f"    - HandBrake output is not CFR ({why}). Falling back to ffmpeg.")
                made = False
        else:
            print("    - Warning: HandBrakeCLI produced no usable file. Falling back to ffmpeg.")
    else:
        print("    - Warning: could not determine FPS for HandBrake. Falling back to ffmpeg.")
    if not made:
        cfr_file.unlink(missing_ok=True)
        if not run_ffmpeg_cfr(file_path, cfr_file, plan, track, color):
            raise RuntimeError("CFR conversion failed (HandBrake and ffmpeg)")
        ok, why = intermediate_cfr_ok(cfr_file)
        if not ok:
            raise RuntimeError(f"CFR conversion output is not CFR ({why})")
    print(f"    - Denoise source is the CFR intermediate: {cfr_file.name}")
    return cfr_file


def prepare_cfr_source(file_path, track, is_vfr, target_cfr_fps, plan, color):
    """Decide how MDegrain reads the source. Returns (denoise_path, ffms2_fps, cfr_converted).

    Packet-CFR and MediaInfo not VFR: read source directly without resampling.
    VFR / failed CFR probe: prefer in-memory ffms2 CFR (fpsnum/fpsden, zero extra
    temp file or generation loss). Fall back to HandBrake/ffmpeg temp CFR when
    timestamps are negative or target FPS cannot be parsed.
    """
    true_cfr, cfr_reason, _nominal = probe_true_cfr(file_path, track)
    if true_cfr:
        print(f"    - Packet CFR probe: PASS ({cfr_reason})")
    else:
        print(f"    - Packet CFR probe: FAIL ({cfr_reason}) → CFR conversion")
    if is_vfr:
        print("    - MediaInfo VFR: CFR conversion required (probe cannot skip)")
    if true_cfr and not is_vfr:
        print("    - Denoise source is the original file.")
        return file_path, None, False

    raw_fps = video_fps(track, file_path) or target_cfr_fps
    rat = fps_rational(raw_fps)
    if rat and cfr_reason != "negative timestamp":
        print(f"    - Converting to CFR in-memory via ffms2 at {rat[0]}/{rat[1]} fps (no extra intermediate).")
        return file_path, rat, True

    cfr_file = make_cfr_intermediate(file_path, track, is_vfr, target_cfr_fps, plan, color)
    return cfr_file, None, True


def _known_color(value):
    if value is None:
        return None
    text = str(value).strip().lower()
    if text in ("", "unknown", "unspecified", "n/a"):
        return None
    return text


def _as_int(value):
    try:
        return int(float(str(value).split()[0]))
    except (TypeError, ValueError):
        return None


def _frac_float(text):
    raw = str(text)
    if "/" in raw:
        num, den = raw.split("/", 1)
        den_f = float(den)
        if not den_f:
            raise ValueError(raw)
        return float(num) / den_f
    return float(raw)


def _scaled_int(text, scale):
    return int(round(_frac_float(text) * scale))


def _master_from_side(item):
    if not item:
        return None
    try:
        rx, ry = _scaled_int(item["red_x"], 50000), _scaled_int(item["red_y"], 50000)
        gx, gy = _scaled_int(item["green_x"], 50000), _scaled_int(item["green_y"], 50000)
        bx, by = _scaled_int(item["blue_x"], 50000), _scaled_int(item["blue_y"], 50000)
        wx = _scaled_int(item["white_point_x"], 50000)
        wy = _scaled_int(item["white_point_y"], 50000)
        lmax = _scaled_int(item["max_luminance"], 10000)
        lmin = _scaled_int(item["min_luminance"], 10000)
    except (KeyError, TypeError, ValueError, ZeroDivisionError):
        return None
    if lmax <= lmin:
        return None
    return f"G({gx},{gy})B({bx},{by})R({rx},{ry})WP({wx},{wy})L({lmax},{lmin})"


def _master_from_container(props):
    chroma = props.get("chromaticity_coordinates")
    white = props.get("white_color_coordinates")
    if not chroma or not white:
        return None
    if props.get("max_luminance") is None or props.get("min_luminance") is None:
        return None
    try:
        rx, ry, gx, gy, bx, by = (float(part) for part in str(chroma).split(","))
        wx, wy = (float(part) for part in str(white).split(","))
        lmax = int(round(float(props["max_luminance"]) * 10000))
        lmin = int(round(float(props["min_luminance"]) * 10000))
    except (TypeError, ValueError):
        return None
    if lmax <= lmin:
        return None

    def unit(value):
        return int(round(value * 50000))

    return (
        f"G({unit(gx)},{unit(gy)})B({unit(bx)},{unit(by)})"
        f"R({unit(rx)},{unit(ry)})WP({unit(wx)},{unit(wy)})L({lmax},{lmin})"
    )


def _cll_from_side(item):
    if not item:
        return None
    try:
        return f"{int(item['max_content'])},{int(item['max_average'])}"
    except (KeyError, TypeError, ValueError):
        return None


def ffprobe_color(path):
    """Stream color tags, chroma_location, plus mastering-display / CLL from the first frame."""
    info = run_json([
        "ffprobe", "-v", "error", "-select_streams", "v:0",
        "-show_entries", "stream=color_range,color_space,color_transfer,color_primaries,chroma_location,pix_fmt",
        "-of", "json", safe_path_arg(path),
    ])
    stream = (info.get("streams") or [{}])[0]
    side = {}
    try:
        frames = run_json([
            "ffprobe", "-v", "error", "-select_streams", "v:0",
            "-read_intervals", "%+#1",
            "-show_frames", "-show_entries", "frame=chroma_location:frame_side_data",
            "-of", "json", safe_path_arg(path),
        ])
    except (subprocess.CalledProcessError, json.JSONDecodeError, TypeError, ValueError):
        frames = {}
    for frame in frames.get("frames") or []:
        if not _known_color(stream.get("chroma_location")) and _known_color(frame.get("chroma_location")):
            stream["chroma_location"] = frame["chroma_location"]
        for item in frame.get("side_data_list") or []:
            kind = item.get("side_data_type") or ""
            if "Mastering display" in kind and "master" not in side:
                side["master"] = item
            elif "Content light level" in kind and "cll" not in side:
                side["cll"] = item
    return stream, side


def _put_mux(mux, flag, value):
    if value is None or value == "":
        return
    mux[flag] = value


def _decimal_text(value):
    """mkvmerge rejects luminance written as '1e-05'."""
    number = float(value)
    text = f"{number:.8f}".rstrip("0").rstrip(".")
    return text or "0"


def resolve_color(src_props, probed, side, track, output_bits=10):
    """One color description for the encoder VUI and the MKV Colour elements.

    libx264 / libx265 ignore ffmpeg -color_primaries and -color_trc. The VUI
    has to be set with encoder params. Container Colour is set again in
    mkvmerge so a later video-only remux still carries HDR10 and chroma siting.
    """
    props = src_props or {}
    names = {
        "color_primaries": None,
        "color_transfer": None,
        "color_space": None,
        "color_range": None,
        "chroma_location": None,
    }
    iso = {
        "primaries": _as_int(props.get("color_primaries")),
        "transfer": _as_int(props.get("color_transfer_characteristics")),
        "matrix": _as_int(props.get("color_matrix_coefficients")),
        "range": _as_int(props.get("color_range")),
    }
    if iso["primaries"] in ISO_PRIMARIES:
        names["color_primaries"] = ISO_PRIMARIES[iso["primaries"]]
    if iso["transfer"] in ISO_TRANSFER:
        names["color_transfer"] = ISO_TRANSFER[iso["transfer"]]
    if iso["matrix"] in ISO_MATRIX:
        names["color_space"] = ISO_MATRIX[iso["matrix"]]
    if iso["range"] == 1:
        names["color_range"] = "tv"
    elif iso["range"] == 2:
        names["color_range"] = "pc"

    probed_names = {
        "color_primaries": _known_color(probed.get("color_primaries")),
        "color_transfer": _known_color(probed.get("color_transfer")),
        "color_space": _known_color(probed.get("color_space")),
        "color_range": _known_color(probed.get("color_range")),
        "chroma_location": _known_color(probed.get("chroma_location")),
    }
    if probed_names["color_range"] in ("mpeg", "limited"):
        probed_names["color_range"] = "tv"
    elif probed_names["color_range"] in ("jpeg", "full"):
        probed_names["color_range"] = "pc"
    for key, value in probed_names.items():
        if names[key] is None and value:
            names[key] = value

    if is_hdr(track):
        if names["color_primaries"] is None:
            names["color_primaries"] = "bt2020"
        if names["color_transfer"] is None:
            names["color_transfer"] = "arib-std-b67" if is_hlg(track) else "smpte2084"
        if names["color_space"] in (None, "gbr", "rgb"):
            names["color_space"] = "bt2020nc"
        if names["color_range"] is None:
            names["color_range"] = "tv"
    elif names["color_space"] in ("gbr", "rgb"):
        # Output is YUV. A GBR matrix tag would describe the source packing.
        names["color_space"] = "bt709"

    if names["color_primaries"] not in PRIMARIES_ISO:
        names["color_primaries"] = None
    if names["color_transfer"] not in TRANSFER_ISO:
        names["color_transfer"] = None
    if names["color_space"] not in MATRIX_ISO:
        names["color_space"] = None
    if names["chroma_location"] not in CHROMA_LOC_INFO:
        names["chroma_location"] = None

    mux = {}
    if names["color_primaries"]:
        _put_mux(mux, "--color-primaries", PRIMARIES_ISO[names["color_primaries"]])
    if names["color_transfer"]:
        _put_mux(mux, "--color-transfer-characteristics", TRANSFER_ISO[names["color_transfer"]])
    if names["color_space"]:
        _put_mux(mux, "--color-matrix-coefficients", MATRIX_ISO[names["color_space"]])
    if names["color_range"] == "tv":
        _put_mux(mux, "--color-range", 1)
    elif names["color_range"] == "pc":
        _put_mux(mux, "--color-range", 2)
    if names["chroma_location"]:
        mkv_siting = CHROMA_LOC_INFO[names["chroma_location"]][1]
        if mkv_siting:
            _put_mux(mux, "--chroma-siting", mkv_siting)
    if output_bits:
        _put_mux(mux, "--color-bits-per-channel", int(output_bits))

    master = _master_from_side(side.get("master")) or _master_from_container(props)
    cll = _cll_from_side(side.get("cll"))
    if cll is None and props.get("max_content_light") is not None and props.get("max_frame_light") is not None:
        cll = f"{int(float(props['max_content_light']))},{int(float(props['max_frame_light']))}"
    if props.get("chromaticity_coordinates"):
        _put_mux(mux, "--chromaticity-coordinates", props["chromaticity_coordinates"])
    elif side.get("master"):
        item = side["master"]
        try:
            coords = ",".join(
                f"{_frac_float(item[key]):.5f}"
                for key in ("red_x", "red_y", "green_x", "green_y", "blue_x", "blue_y")
            )
            white = f"{_frac_float(item['white_point_x']):.5f},{_frac_float(item['white_point_y']):.5f}"
            _put_mux(mux, "--chromaticity-coordinates", coords)
            _put_mux(mux, "--white-color-coordinates", white)
        except (KeyError, TypeError, ValueError, ZeroDivisionError):
            pass
    if props.get("white_color_coordinates") and "--white-color-coordinates" not in mux:
        _put_mux(mux, "--white-color-coordinates", props["white_color_coordinates"])
    if props.get("max_luminance") is not None:
        _put_mux(mux, "--max-luminance", _decimal_text(props["max_luminance"]))
    elif side.get("master") and side["master"].get("max_luminance") is not None:
        try:
            _put_mux(mux, "--max-luminance", _decimal_text(_frac_float(side["master"]["max_luminance"])))
        except (TypeError, ValueError, ZeroDivisionError):
            pass
    if props.get("min_luminance") is not None:
        _put_mux(mux, "--min-luminance", _decimal_text(props["min_luminance"]))
    elif side.get("master") and side["master"].get("min_luminance") is not None:
        try:
            _put_mux(mux, "--min-luminance", _decimal_text(_frac_float(side["master"]["min_luminance"])))
        except (TypeError, ValueError, ZeroDivisionError):
            pass
    if cll:
        content, average = cll.split(",", 1)
        _put_mux(mux, "--max-content-light", content)
        _put_mux(mux, "--max-frame-light", average)
    return {"names": names, "master": master, "cll": cll, "mux": mux}


def vui_parts(color, codec):
    names = color["names"]
    parts = []
    if names.get("color_primaries"):
        parts.append(f"colorprim={names['color_primaries']}")
    if names.get("color_transfer"):
        parts.append(f"transfer={names['color_transfer']}")
    if names.get("color_space"):
        parts.append(f"colormatrix={names['color_space']}")
    rng = names.get("color_range")
    if codec == "libx265":
        if rng == "tv":
            parts.append("range=limited")
        elif rng == "pc":
            parts.append("range=full")
    elif codec == "libx264" and rng in ("tv", "pc"):
        parts.append(f"range={rng}")
    cloc = names.get("chroma_location")
    if cloc in CHROMA_LOC_INFO:
        parts.append(f"chromaloc={CHROMA_LOC_INFO[cloc][0]}")
    return parts


def ffmpeg_codec_args(plan, color):
    """CRF 0, normal GOP, no fastdecode (keeps CABAC, avoids 12-20% size bloat)."""
    codec = plan["codec"]
    args = [
        "-c:v", codec,
        "-crf", "0",
        "-preset", plan["preset"],
        "-pix_fmt", plan["pix_fmt"],
    ]
    if codec == "libx265":
        params = ["info=0", *vui_parts(color, codec)]
        if color.get("master"):
            params.append("master-display=" + color["master"])
        if color.get("cll"):
            params.append("max-cll=" + color["cll"])
        trc = color["names"].get("color_transfer")
        if color.get("master") or color.get("cll") or trc in ("smpte2084", "arib-std-b67"):
            params.append("repeat-headers=1")
        args += ["-x265-params", ":".join(params)]
    else:
        params = vui_parts(color, codec)
        if params:
            args += ["-x264-params", ":".join(params)]
    return args


def ffprobe_pix_fmt(path):
    try:
        info = run_json([
            "ffprobe", "-v", "error", "-select_streams", "v:0",
            "-show_entries", "stream=pix_fmt", "-of", "json", safe_path_arg(path),
        ])
        return str((info.get("streams") or [{}])[0].get("pix_fmt") or "").lower()
    except (subprocess.CalledProcessError, json.JSONDecodeError, TypeError, ValueError, IndexError):
        return ""


def mkv_video_track(identify):
    for track in identify.get("tracks", []):
        if track.get("type") == "video":
            return track
    raise RuntimeError("no video track found")


def _zimg_matrix(color, track):
    space = (color or {}).get("names", {}).get("color_space")
    if space == "bt2020nc":
        return "2020ncl"
    if space == "smpte170m":
        return "170m"
    if space == "bt470bg":
        return "470bg"
    return "2020ncl" if is_hdr(track) else "709"


def conform_work_format(clip, track, color):
    """Convert any input to 16-bit YUV 4:2:0 before MDegrain2.

    8/10/12-bit 4:2:0 YUV uses a lossless bit-shift (Point). RGB, GRAY, and
    non-4:2:0 subsampling (4:2:2 / 4:4:4) use Spline36 to avoid nearest-neighbor
    chroma aliasing and preserve chroma siting.
    """
    import vapoursynth as vs
    core = vs.core
    if clip.format.id == vs.YUV420P16:
        return clip
    family = clip.format.color_family
    if family == vs.YUV and clip.format.subsampling_w == 1 and clip.format.subsampling_h == 1:
        if clip.format.sample_type == vs.INTEGER and clip.format.bits_per_sample <= 16:
            return core.resize.Point(clip, format=vs.YUV420P16)
        return core.resize.Spline36(clip, format=vs.YUV420P16)
    kwargs = {"format": vs.YUV420P16}
    if family == vs.RGB:
        kwargs["matrix_s"] = _zimg_matrix(color, track)
    elif family not in (vs.YUV, vs.GRAY):
        raise RuntimeError(f"unsupported color family {clip.format.name}")
    cloc = (color or {}).get("names", {}).get("chroma_location")
    if cloc in CHROMA_LOC_INFO:
        kwargs["chromaloc_s"] = CHROMA_LOC_INFO[cloc][2]
    print(f"    - Converting {clip.format.name} -> YUV420P16 (Spline36) before denoise")
    return core.resize.Spline36(clip, **kwargs)


def degrain_params(height, thsad):
    """Resolution-adaptive MDegrain2 parameters."""
    if height > HEIGHT_4K:
        pel, blksize, overlap = 1, 32, 16
    elif height <= HEIGHT_SD:
        pel, blksize, overlap = 2, 8, 4
    else:
        pel, blksize, overlap = 2, 16, 8
    thsadc = max(1, thsad // 2) if thsad > 0 else 0
    prefilter_passes = 2 if (thsad >= THSAD_HIGH or height > HEIGHT_4K) else 1
    return {
        "pel": pel,
        "blksize": blksize,
        "overlap": overlap,
        "thsad": thsad,
        "thsadc": thsadc,
        "prefilter_passes": prefilter_passes,
    }


def build_degrain(path, cachefile, thsad, threads, track, color, ffms2_fps=None):
    """Load source, promote to 16-bit 4:2:0, run MDegrain2, error-diffusion dither to 10-bit."""
    import vapoursynth as vs
    core = vs.core
    core.num_threads = threads
    if core.max_cache_size > MAX_VS_CACHE_MIB:
        core.max_cache_size = MAX_VS_CACHE_MIB

    src_kwargs = {"cachefile": str(cachefile)}
    if ffms2_fps is not None:
        src_kwargs["fpsnum"] = int(ffms2_fps[0])
        src_kwargs["fpsden"] = int(ffms2_fps[1])
    clip = core.ffms2.Source(str(path), **src_kwargs)
    work = conform_work_format(clip, track, color)

    params = degrain_params(work.height, thsad)
    pre = core.zsmooth.RemoveGrain(work, mode=12)
    for _ in range(params["prefilter_passes"] - 1):
        pre = core.zsmooth.RemoveGrain(pre, mode=12)

    pad = params["blksize"]
    sup_search = core.mv.Super(pre, pel=params["pel"], sharp=2, rfilter=4, hpad=pad, vpad=pad)
    sup_render = core.mv.Super(work, pel=params["pel"], sharp=2, hpad=pad, vpad=pad, levels=1)
    common = dict(
        blksize=params["blksize"],
        overlap=params["overlap"],
        search=4,
        searchparam=2,
        truemotion=0,
        chroma=1,
    )
    bv1 = core.mv.Analyse(sup_search, isb=True, delta=1, **common)
    fv1 = core.mv.Analyse(sup_search, isb=False, delta=1, **common)
    bv2 = core.mv.Analyse(sup_search, isb=True, delta=2, **common)
    fv2 = core.mv.Analyse(sup_search, isb=False, delta=2, **common)
    denoised = core.mv.Degrain2(
        work, sup_render, bv1, fv1, bv2, fv2,
        thsad=params["thsad"], thsadc=params["thsadc"], thscd1=400, thscd2=130,
    )
    out = core.resize.Point(denoised, format=vs.YUV420P10, dither_type="error_diffusion")
    # Same frames and format as `out`, without MDegrain2: the grainy reference for the grain table.
    grainy = core.resize.Point(work, format=vs.YUV420P10, dither_type="error_diffusion")
    return clip, out, params, grainy


def encode(out, tmp_video, plan, color):
    args = [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
        "-f", "yuv4mpegpipe", "-i", "-",
        "-map", "0:v:0",
        *ffmpeg_codec_args(plan, color),
        "-fps_mode", "cfr",
    ]
    if out.fps_num and out.fps_den:
        args += ["-r", f"{out.fps_num}/{out.fps_den}"]
    for key, opt in (
        ("color_range", "-color_range"),
        ("color_space", "-colorspace"),
        ("color_primaries", "-color_primaries"),
        ("color_transfer", "-color_trc"),
    ):
        value = color["names"].get(key)
        if value:
            args += [opt, value]
    args += ["-map_metadata", "-1", "-map_chapters", "-1", safe_path_arg(tmp_video)]
    print(f"    - ffmpeg: {' '.join(args)}")

    # Own session (POSIX): Ctrl+C in the terminal only reaches this script, not ffmpeg.
    kwargs = {"stdin": subprocess.PIPE, "stderr": subprocess.PIPE, "bufsize": 0}
    if sys.platform != "win32":
        kwargs["start_new_session"] = True
    proc = subprocess.Popen(args, **kwargs)
    progress = ProgressLine("Denoise encode", out.num_frames)

    def pump():
        for raw in iter(proc.stderr.readline, b""):
            text = raw.decode("utf-8", errors="replace").rstrip()
            if text:
                progress.clear()
                print(f"      {text}")

    feed_error = []

    def feed():
        try:
            out.output(proc.stdin, y4m=True, progress_update=progress.update)
            proc.stdin.close()
        except BaseException as exc:
            feed_error.append(exc)

    reader = threading.Thread(target=pump, daemon=True)
    feeder = threading.Thread(target=feed, daemon=True)
    reader.start()
    start = time.monotonic()
    feeder.start()
    try:
        while feeder.is_alive():
            feeder.join(0.5)  # short waits so Ctrl+C is handled right away
        if feed_error:
            stop_proc(proc)
            reader.join(5)
            raise feed_error[0]
        ret = proc.wait()
        reader.join()
    except BaseException:
        stop_proc(proc)
        feeder.join(10)
        reader.join(5)
        raise
    finally:
        progress.clear()
    elapsed = max(time.monotonic() - start, 0.001)
    if ret != 0:
        raise RuntimeError(f"ffmpeg exited with code {ret}")
    return elapsed


def remux(dest, tmp_video, source, src_vtrack, color):
    props = src_vtrack.get("properties", {})
    lang = props.get("language_ietf") or props.get("language") or "und"
    default_flag = "yes" if props.get("default_track", True) else "no"
    args = [
        "mkvmerge", "-o", safe_path_arg(dest),
        "--title", "",
        "--language", f"0:{lang}",
        "--track-name", "0:",
        "--default-track-flag", f"0:{default_flag}",
    ]
    # No --default-duration: the ffmpeg temp MKV already has correct timestamps, and
    # mkvmerge 102 can hang (stuck at ~20%) when it is forced on an MKV input.
    if props.get("display_dimensions"):
        args += ["--display-dimensions", f"0:{props['display_dimensions']}"]
    for flag, value in color["mux"].items():
        args += [flag, f"0:{value}"]
    args += [
        "--no-global-tags", "--no-track-tags", "--no-chapters", safe_path_arg(tmp_video),
        "--no-video", safe_path_arg(source),
    ]
    print(f"    - mkvmerge: {' '.join(str(a) for a in args)}")
    res = run_capture(args)
    for line in res.stdout.splitlines():
        if not line.startswith("Progress:"):
            print(f"      {line}")
    if res.returncode >= 2:  # 1 = warnings only
        raise RuntimeError(f"mkvmerge exited with code {res.returncode}")


def feed_clip(clip, args, label):
    """Pipe a VapourSynth clip as Y4M into a tool. Returns (exit code, output lines)."""
    print(f"    - {label}: {' '.join(str(a) for a in args)}")
    kwargs = {
        "stdin": subprocess.PIPE,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.STDOUT,
        "bufsize": 0,
    }
    if sys.platform != "win32":
        kwargs["start_new_session"] = True
    proc = subprocess.Popen(args, **kwargs)
    progress = ProgressLine(label, clip.num_frames)
    lines = []

    def pump():
        for raw in iter(proc.stdout.readline, b""):
            text = raw.decode("utf-8", errors="replace").rstrip()
            lines.append(text)
            progress.clear()
            print(f"      {text}")

    feed_error = []

    def feed():
        try:
            clip.output(proc.stdin, y4m=True, progress_update=progress.update)
            proc.stdin.close()
        except BaseException as exc:
            feed_error.append(exc)

    reader = threading.Thread(target=pump, daemon=True)
    feeder = threading.Thread(target=feed, daemon=True)
    reader.start()
    feeder.start()
    try:
        while feeder.is_alive():
            feeder.join(0.5)
        if feed_error:
            if isinstance(feed_error[0], (BrokenPipeError, OSError)):
                ret = proc.wait()
                reader.join(5)
                raise RuntimeError(f"{args[0]} stopped reading the frames (exit code {ret})")
            stop_proc(proc)
            reader.join(5)
            raise feed_error[0]
        ret = proc.wait()
        reader.join()
    except BaseException:
        stop_proc(proc)
        feeder.join(10)
        reader.join(5)
        raise
    finally:
        progress.clear()
    return ret, lines


def grain_tools_missing(mode):
    needed = [] if mode == "off" else [FG_TOOL] + ([SCD_TOOL] if mode == "auto" else [])
    return [tool for tool in needed if shutil.which(tool) is None]


def measure_grain_table(mode, grainy, denoised_file, table_out, scd_out, threads):
    """Write an AV1 film grain table (one entry per frame) for av1grain.py.

    pair: grain = grainy source minus the denoised encode (what MDegrain2 removed).
    auto: SvtFgEssential estimates the grain from the grainy source alone.
    """
    n_frames = grainy.num_frames
    if mode == "pair":
        args = [
            FG_TOOL, "--source", "-", "--target", safe_path_arg(denoised_file), "--table", safe_path_arg(table_out),
            "--table-events", "per-frame",
            "--jobs", str(max(1, min(FG_MAX_JOBS, threads))),
        ]
    else:
        # Scene cuts from the denoised encode (same frames); no periodic keyframes, so
        # the automatic analysis only restarts at real cuts.
        run_logged([SCD_TOOL, safe_path_arg(denoised_file), safe_path_arg(scd_out), "--keyint", "0"])
        if not file_is_usable(scd_out):
            raise RuntimeError(f"{SCD_TOOL} wrote no scene list")
        args = [
            FG_TOOL, "--source", "-", "--table", safe_path_arg(table_out),
            "--strength", "-1", "--keyframes", f"@{scd_out}",
        ]
    start = time.monotonic()
    ret, lines = feed_clip(grainy, args, f"Grain table ({mode})")
    elapsed = max(time.monotonic() - start, 0.001)
    if ret != 0:
        raise RuntimeError(f"{FG_TOOL} exited with code {ret}")
    processed = None
    for line in lines:
        match = re.search(r"Processed (\d+) frame", line)
        if match:
            processed = int(match.group(1))
    if processed != n_frames:
        raise RuntimeError(f"{FG_TOOL} processed {processed} frames, expected {n_frames}")
    if not file_is_usable(table_out):
        raise RuntimeError(f"{FG_TOOL} wrote no table")
    with table_out.open(encoding="utf-8", errors="replace") as handle:
        header = handle.readline().strip()
        entries = sum(1 for line in handle if line.startswith("E "))
    if header != "filmgrn1" or entries != n_frames:
        raise RuntimeError(f"table has {entries} entries for {n_frames} frames (header '{header}')")
    print(f"    - Grain table: {entries} per-frame entries in {format_duration(elapsed)} ({n_frames / elapsed:.1f} fps)")


def count_video_packets(path):
    info = run_json([
        "ffprobe", "-v", "error", "-select_streams", "v:0", "-count_packets",
        "-show_entries", "stream=nb_read_packets", "-of", "json", safe_path_arg(path),
    ])
    return int(info["streams"][0]["nb_read_packets"])


def track_summary(identify):
    rows = []
    for track in identify.get("tracks", []):
        if track["type"] == "video":
            continue
        props = track.get("properties", {})
        rows.append((
            track["type"], track["codec"],
            props.get("language_ietf") or props.get("language"),
            props.get("track_name"), props.get("default_track"), props.get("forced_track"),
        ))
    return rows


def container_duration(identify):
    return int(identify["container"]["properties"].get("duration", 0)) / 1e9


def process_file(file_path, thsad, threads, grain_table=DEFAULT_GRAIN_TABLE):
    tmp_video = file_path.with_name(f".{file_path.stem}{TMP_SUFFIX}")
    ffindex = file_path.with_name(f".{file_path.stem}.mdeg-tmp.ffindex")
    muxed = file_path.with_name(f".{file_path.stem}.mdeg-mux.mkv")
    # Registered up front so a failed CFR conversion still deletes its file.
    cfr_file = file_path.with_name(f".{file_path.stem}{CFR_TMP_SUFFIX}")
    table_tmp = file_path.with_name(f".{file_path.stem}.mdeg-tmp{TABLE_SUFFIX}")
    scd_tmp = file_path.with_name(f".{file_path.stem}.mdeg-scd.cfg")
    table_dest = DIR_COMPLETED / f"{file_path.stem}{TABLE_SUFFIX}"
    completed_dest = DIR_COMPLETED / file_path.name
    original_dest = DIR_ORIGINAL / file_path.name
    dests = (completed_dest, original_dest)
    temps = [tmp_video, ffindex, muxed, cfr_file, table_tmp, scd_tmp]
    denoise_path = file_path
    try:
        print(f"Analyzing file: {file_path.resolve()}")
        for dest in dests:
            if dest.exists() or dest.is_symlink():
                raise FileExistsError(f"destination already exists: {dest}")
        media_info = mediainfo_json(file_path)
        track = video_track(media_info)
        if not track:
            raise RuntimeError("no video track in MediaInfo")
        scan = track.get("ScanType") or "Progressive"
        if str(scan).lower() != "progressive":
            print(f"    - WARNING: ScanType is '{scan}'. MDegrain runs on full frames (no deinterlacing).")
        hdr_text = _hdr_text(track)
        if "dolby vision" in hdr_text or "dolbyvision" in hdr_text:
            print("    - WARNING: Dolby Vision RPU is not kept. Output is the HDR10/HLG base layer.")
        if "hdr10+" in hdr_text:
            print("    - WARNING: HDR10+ dynamic metadata is not kept. Static HDR10 metadata is copied.")

        plan = codec_plan(track)
        print(f"    - Encoder: {plan['label']}")
        is_vfr, target_cfr_fps = detect_vfr(media_info)
        probed, side = ffprobe_color(file_path)
        src_id = run_json(["mkvmerge", "-J", safe_path_arg(file_path)])
        src_vtrack = mkv_video_track(src_id)
        color = resolve_color(src_vtrack.get("properties") or {}, probed, side, track, output_bits=plan["bit_depth"])
        src_fmt = (probed.get("pix_fmt") or ffprobe_pix_fmt(file_path) or "unknown").lower()
        if src_fmt not in XAV_PIX_FMTS:
            print(f"    - Source pixels {src_fmt} are not yuv420p / yuv420p10le. Converting to 16-bit 4:2:0 before denoise.")

        denoise_path, ffms2_fps, cfr_converted = prepare_cfr_source(
            file_path, track, is_vfr, target_cfr_fps, plan, color,
        )

        print(f"    - Indexing (ffms2) and building 16-bit MDegrain2 (thsad={thsad}, threads={threads})...")
        try:
            clip, out, deg, grainy = build_degrain(
                denoise_path, ffindex, thsad, threads, track, color, ffms2_fps=ffms2_fps,
            )
        except Exception as exc:
            if ffms2_fps is None:
                raise
            print(f"    - Warning: in-memory ffms2 CFR failed ({exc}). Falling back to HandBrake/ffmpeg CFR.")
            ffindex.unlink(missing_ok=True)
            denoise_path = make_cfr_intermediate(file_path, track, is_vfr, target_cfr_fps, plan, color)
            ffms2_fps = None
            clip, out, deg, grainy = build_degrain(denoise_path, ffindex, thsad, threads, track, color)
        print(
            f"    - Denoise clip: {clip.width}x{clip.height} {clip.format.name} -> YUV420P16 -> {plan['pix_fmt']}, "
            f"pel={deg['pel']}, blksize={deg['blksize']}/{deg['overlap']}, "
            f"thsad={deg['thsad']}/{deg['thsadc']}, prefilter={deg['prefilter_passes']}x, "
            f"{out.fps_num}/{out.fps_den} fps, {out.num_frames} frames, scan={scan}"
        )

        print("    - Denoise encode...")
        elapsed = encode(out, tmp_video, plan, color)
        print(
            f"    - Denoise speed: {out.num_frames / elapsed:.1f} fps "
            f"({out.num_frames} frames in {format_duration(elapsed)})"
        )

        print("Remuxing with mkvmerge...")
        remux(muxed, tmp_video, file_path, src_vtrack, color)

        print("Checking output...")
        out_id = run_json(["mkvmerge", "-J", safe_path_arg(muxed)])
        out_frames = count_video_packets(muxed)
        if ffms2_fps is not None:
            src_frames = count_video_packets(file_path)
            print(f"    - Frames: source {src_frames}, ffms2 CFR {out.num_frames}, output {out_frames}")
            if out_frames != out.num_frames:
                raise RuntimeError("frame count mismatch against ffms2 CFR clip")
        else:
            denoise_frames = count_video_packets(denoise_path)
            print(f"    - Frames: denoise source {denoise_frames}, ffms2 {out.num_frames}, output {out_frames}")
            if not (out_frames == denoise_frames == out.num_frames):
                raise RuntimeError("frame count mismatch against the denoise source")
            if cfr_converted and denoise_path != file_path:
                src_frames = count_video_packets(file_path)
                print(f"    - VFR/CFR frame counts differ as expected: source {src_frames}, CFR {denoise_frames}")
        src_dur = container_duration(src_id)
        out_dur = container_duration(out_id)
        frame_dur = out.fps_den / out.fps_num if out.fps_num else 0.04
        print(f"    - Duration: source {src_dur:.3f} s, output {out_dur:.3f} s")
        if abs(src_dur - out_dur) > max(frame_dur * 3, 0.15):
            raise RuntimeError("duration mismatch")
        if track_summary(src_id) != track_summary(out_id):
            raise RuntimeError("non-video track list differs from source")
        if bool(src_id.get("chapters")) != bool(out_id.get("chapters")):
            raise RuntimeError("chapters differ from source")
        out_fmt = ffprobe_pix_fmt(muxed)
        if out_fmt not in XAV_PIX_FMTS:
            raise RuntimeError(f"output pix_fmt {out_fmt or 'unknown'} is not yuv420p or yuv420p10le")
        if out_fmt != plan["pix_fmt"]:
            raise RuntimeError(f"output pix_fmt {out_fmt} != planned {plan['pix_fmt']}")
        if prep_is_vfr(muxed):
            raise RuntimeError("output is still VFR")
        cfr_ok, cfr_why, _nominal = probe_true_cfr(muxed)
        if cfr_ok:
            print(f"    - Output packet CFR probe: PASS ({cfr_why})")
        elif "too few" in cfr_why:
            print(f"    - Output packet CFR probe skipped ({cfr_why}). MediaInfo is not VFR.")
        else:
            raise RuntimeError(f"output is not packet-CFR ({cfr_why})")
        print(f"    - OK: {out_fmt}, CFR, duration, audio/subtitle tracks and chapters match.")

        have_table = False
        if grain_table != "off":
            print(f"Measuring grain table ({grain_table})...")
            missing = grain_tools_missing(grain_table)
            if missing:
                print(f"    - WARNING: {', '.join(missing)} not found. No grain table for this file.")
            else:
                try:
                    measure_grain_table(grain_table, grainy, tmp_video, table_tmp, scd_tmp, threads)
                    have_table = True
                except Exception as exc:
                    if INTERRUPTED:
                        raise KeyboardInterrupt from exc
                    print(
                        f"    - WARNING: grain table not written ({exc}). The denoised file is still "
                        "completed; av1grain.py will use --iso / --preset for it."
                    )
                    table_tmp.unlink(missing_ok=True)

        print("Moving files to final destinations...")
        for dest in dests:
            if dest.exists() or dest.is_symlink():
                raise FileExistsError(f"destination already exists: {dest}")
        safe_move(muxed, completed_dest)
        safe_move(file_path, original_dest)
        if have_table:
            table_dest.unlink(missing_ok=True)
            try:
                safe_move(table_tmp, table_dest)
                print(f"    - Grain table: {table_dest}")
            except OSError as exc:
                print(f"    - WARNING: could not move {table_tmp.name} to {table_dest}: {exc}", file=sys.stderr)
        elif table_dest.exists():
            # A table from an earlier run would no longer match this denoised file.
            table_dest.unlink()
            print(f"    - Removed old {table_dest} (no new table for this file)")
    finally:
        for temp in temps:
            if temp != file_path and temp.exists():
                print(f"    Deleting: {temp}")
                temp.unlink(missing_ok=True)


def loaded_plugin_namespaces():
    """Namespaces VapourSynth actually loaded. Empty if the package is missing."""
    try:
        import vapoursynth as vs
    except ImportError:
        return None
    return {plugin.namespace for plugin in vs.core.plugins()}


def plugin_setup_lines(missing, path_file=PLUGIN_PATH_FILE):
    """Hints for a failed plugin check. `missing` is (namespace, package) pairs."""
    lines = ["Required VapourSynth plugin(s) not loaded:"]
    for namespace, package in missing:
        lines.append(f"  {namespace:8} package: {package}")
    namespaces = {namespace for namespace, _package in missing}
    if not path_file.is_file():
        lines.append("VapourSynth is not looking in /usr/lib/vapoursynth, so ffms2 stays hidden.")
        lines.append("Add the plugin path, then log out and back in, or reboot:")
        lines.append(f"  {PLUGIN_PATH_LINE}")
    elif "ffms2" in namespaces and not os.environ.get("VAPOURSYNTH_EXTRA_PLUGIN_PATH"):
        lines.append(f"{path_file} is installed, but this session does not have VAPOURSYNTH_EXTRA_PLUGIN_PATH.")
        lines.append("Log out and back in, or reboot, so new terminals inherit it.")
        lines.append(f"In this terminal: source {path_file}")
    return lines


def environment_status():
    """Required programs, HandBrake, and the VapourSynth plugins."""
    tool_missing = [tool for tool in REQUIRED_TOOLS if shutil.which(tool) is None]
    handbrake = shutil.which("HandBrakeCLI") is not None
    loaded = loaded_plugin_namespaces()
    if loaded is None:
        plugin_missing = list(REQUIRED_PLUGINS)
    else:
        plugin_missing = [(namespace, package) for namespace, package in REQUIRED_PLUGINS if namespace not in loaded]
    return tool_missing, handbrake, loaded, plugin_missing


def check_environment(report_only=False):
    """Exit if a required program or plugin is missing.

    report_only prints every item and does not encode. A normal run prints
    only the failures.
    """
    tool_missing, handbrake, loaded, plugin_missing = environment_status()
    if not report_only:
        if tool_missing:
            sys.exit(f"Required tool(s) not found in PATH: {', '.join(tool_missing)}")
        if loaded is None:
            sys.exit("Required Python package 'vapoursynth' is not installed.")
        if plugin_missing:
            for line in plugin_setup_lines(plugin_missing):
                print(line)
            sys.exit(1)
        return

    print("Check (no encode)")
    for tool in REQUIRED_TOOLS:
        state = "MISSING" if tool in tool_missing else "OK"
        print(f"  {state:7} {tool}")
    hb_state = "OK" if handbrake else "MISSING"
    print(f"  {hb_state:7} HandBrakeCLI (optional; fallback if ffms2 CFR fails)")
    if loaded is None:
        print("  MISSING vapoursynth (Python package)")
    else:
        print("  OK      vapoursynth (Python package)")
    missing_namespaces = {namespace for namespace, _package in plugin_missing}
    for namespace, package in REQUIRED_PLUGINS:
        state = "MISSING" if loaded is None or namespace in missing_namespaces else "OK"
        print(f"  {state:7} {namespace} (package {package})")
    path_state = "OK" if PLUGIN_PATH_FILE.is_file() else "MISSING"
    print(f"  {path_state:7} {PLUGIN_PATH_FILE}")
    extra = os.environ.get("VAPOURSYNTH_EXTRA_PLUGIN_PATH")
    if extra:
        print(f"  OK      VAPOURSYNTH_EXTRA_PLUGIN_PATH={extra}")
    else:
        print("  MISSING VAPOURSYNTH_EXTRA_PLUGIN_PATH in this session")
    if x264_supports_10bit():
        print("  OK      libx264 yuv420p10le")
    else:
        print("  note    libx264 has no yuv420p10le; <=1080p SDR uses libx265 CRF 0")
    for tool, use in ((FG_TOOL, "grain tables, --grain-table pair/auto"), (SCD_TOOL, "--grain-table auto")):
        state = "OK" if shutil.which(tool) else "MISSING"
        print(f"  {state:7} {tool} (optional; {use})")
    failed = bool(tool_missing or loaded is None or plugin_missing)
    if loaded is None:
        print("Required Python package 'vapoursynth' is not installed.")
    elif plugin_missing:
        for line in plugin_setup_lines(plugin_missing):
            print(line)
    if tool_missing:
        print(f"Missing required tools: {', '.join(tool_missing)}")
    if not handbrake:
        print("HandBrakeCLI was not found. VFR and failed CFR probes will use the ffmpeg fallback.")
    if failed:
        sys.exit(1)
    print("All required tools and plugins are available.")


def main(thsad, reserved_threads, grain_table=DEFAULT_GRAIN_TABLE):
    signal.signal(signal.SIGINT, on_sigint)
    plan = cpu_plan(reserved_threads)
    threads = apply_cpu_plan(plan)

    check_environment()
    if not shutil.which("HandBrakeCLI"):
        print("Warning: HandBrakeCLI not found. VFR and failed CFR probes will use the ffmpeg fallback.")
    missing_fg = grain_tools_missing(grain_table)
    if missing_fg:
        print(f"Warning: {', '.join(missing_fg)} not found. Files are denoised without a grain table "
              "(use --grain-table off to silence this).")

    current_dir = Path(".")
    if not list_source_mkvs(current_dir):
        print("No MKV files found to process. Exiting.")
        return
    for folder in (DIR_COMPLETED, DIR_ORIGINAL, DIR_CONV_LOGS, DIR_FAILED):
        folder.mkdir(exist_ok=True, parents=True)
    print(f"mdegrain: thsad={thsad}, grain table: {grain_table}, CPU affinity {affinity_log_line(plan)} ({threads} threads)")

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
        print(f"Processing: {file_path.name}")
        print(f"Logging output to: {log_file_path}")
        started = datetime.now()
        failed = False
        with open(log_file_path, "w", encoding="utf-8", buffering=1) as log:
            sys.stdout = Tee(log, console_out)
            sys.stderr = Tee(log, console_err)
            try:
                print(f"STARTING LOG FOR: {file_path.name}")
                print(f"Processing started at: {started}")
                print("-" * width)
                process_file(file_path, thsad, threads, grain_table)
            except KeyboardInterrupt:
                print("\nInterrupted. Source left in place, temp files removed.")
                sys.stdout, sys.stderr = console_out, console_err
                sys.exit(130)
            except Exception as exc:
                if INTERRUPTED:
                    print("\nInterrupted. Source left in place, temp files removed.")
                    sys.stdout, sys.stderr = console_out, console_err
                    sys.exit(130)
                print(f"ERROR: An error occurred while processing '{file_path.name}': {exc}", file=sys.stderr)
                failed = True
            finally:
                runtime = str(datetime.now() - started).split(".")[0]
                print(f"FINISHED LOG FOR: {file_path.name}")
                print(f"\nTotal runtime for this file: {runtime}")
                sys.stdout, sys.stderr = console_out, console_err
        if failed:
            any_failed = True
            if file_path.exists():
                failed_dest = DIR_FAILED / file_path.name
                try:
                    safe_move(file_path, failed_dest)
                    console_err.write(f"Moved to {failed_dest}\n")
                except OSError as exc:
                    unmoved.add(file_path.resolve())
                    console_err.write(f"ERROR: Could not move '{file_path.name}': {exc}. Left in place.\n")
            console_err.write(f"File: {file_path.name}\nLog: {log_file_path}\nRuntime: {runtime}\n")
        else:
            console_out.write(f"File: {file_path.name}\nLog: {log_file_path}\nRuntime: {runtime}\n")

    if any_failed:
        sys.exit(1)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        prog="mdegrain.py",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description="""\
Denoise every MKV in the current folder, one file at a time.

For each *.mkv:
  1. VFR, or a failed packet-CFR probe, is converted to CFR in-memory via
     ffms2 (fpsnum/fpsden). HandBrake --cfr --rate and ffmpeg are fallbacks
     when timestamps are negative or FPS cannot be parsed.
  2. Sources are promoted to 16-bit 4:2:0 (Spline36 for RGB/4:2:2/4:4:4),
     denoised with resolution-adaptive MDegrain2 (mvtools, truemotion=0,
     thsadc = thsad // 2), and error-diffusion dithered to yuv420p10le.
     Strength is thsad 250, or --low (150), --high (350), or --thsad N.
  3. encode to visually transparent yuv420p10le (normal GOP, no fastdecode)
       <=1080p SDR        -> libx264 10-bit CRF 0 veryfast (QP 12)
       above 1080p or HDR -> libx265 10-bit CRF 0 superfast
  4. remux: new video + all audio, subs, chapters, attachments from the source
  5. checks frames, duration, pixel format, CFR, tracks and chapters
  6. grain table (--grain-table, default pair): SvtFgEssential measures the
     grain MDegrain2 removed (grainy source frames vs the denoised encode,
     one entry per frame) and writes completed/<name>.tbl. Encode
     completed/<name>.mkv as usual (xav_automation.py), then put the AV1
     result and <name>.tbl in one folder and run av1grain.py there: it
     applies the measured grain instead of --iso / --preset.
       pair  what MDegrain2 removed (recommended)
       auto  SvtFgEssential --strength -1 on the grainy source alone,
             restarted at SvtScdEssential scene cuts
       off   no table
     A missing tool or a failed measurement only warns; the denoised file
     is still completed.

Folders (created in the current folder, like xav_automation.py):
  completed/   finished files (+ <name>.tbl), ready for the xav_automation.py queue
  original/    the untouched sources
  failed/      sources that failed
  conv_logs/   one log per file

HDR10 static metadata (primaries, PQ/HLG, chroma siting, mastering display,
MaxCLL) is copied onto the new video. Dolby Vision RPU and HDR10+ dynamic
metadata are not kept. Intermediates are visually transparent near-lossless
(~57-61 dB PSNR) to avoid 2.5-3.5x lossless filesize bloat before xav.

Needs ffmpeg, ffprobe, mkvmerge, mediainfo, and the VapourSynth plugins
ffms2, mvtools, and zsmooth. If a plugin does not load, the script names
the package and, when needed, the /etc/profile.d plugin-path line.
Grain tables need SvtFgEssential (and SvtScdEssential for auto) on PATH,
from SVT-AV1-Essential v4.3.1+.

CPU pin matches xav_automation.py. The script counts logical CPUs and
leaves the last --reserve-threads (default 2) free, so a 32-thread CPU
runs on CPUs 0-29. VapourSynth, ffmpeg, and HandBrake all stay on that
set. The last cores stay free for the desktop.

--help prints this text and exits. --check reports the CPU plan, programs,
and plugins, then exits. Neither one encodes.""",
        epilog="""\
examples:
  mdegrain.py --help
      show this help and exit

  mdegrain.py --check
      show the CPU plan and check programs and plugins, then exit. Does not encode.

  mdegrain.py
      denoise all MKVs in the current folder (thsad 250). On a 32-thread CPU
      this pins CPUs 0-29 and leaves CPUs 30-31 free.

  mdegrain.py --low
      lighter denoise (thsad 150, keeps more grain/detail)

  mdegrain.py --high
      stronger denoise (thsad 350)

  mdegrain.py --thsad 200
      set the strength yourself

  mdegrain.py --grain-table off
      denoise only, no completed/<name>.tbl

  mdegrain.py --reserve-threads 4
      leave the last 4 logical CPUs free (default = 2; 32 threads → CPUs 0-27)

  cd ~/video-input/somefolder && mdegrain.py
      typical run inside a GNU screen session

thsad guide: 150 = light, 250 = default, 350 = strong (thsadc is thsad // 2)""",
    )
    parser.add_argument("--thsad", type=int, default=None, metavar="N",
                        help=f"MDegrain2 luma thsad strength; thsadc is half (default: {DEFAULT_THSAD}).")
    parser.add_argument("--low", action="store_true",
                        help=f"Light denoise. Same as --thsad {THSAD_LOW}.")
    parser.add_argument("--high", action="store_true",
                        help=f"Strong denoise. Same as --thsad {THSAD_HIGH}.")
    parser.add_argument(
        "--reserve-threads",
        type=int,
        default=RESERVED_THREADS,
        metavar="N",
        help=(
            "Logical CPUs at the high end that denoise and encode must not use "
            f"(default: {RESERVED_THREADS}; 32 threads → CPUs 0-29). "
            "Same reservation as xav_automation.py. "
            "VapourSynth thread count is the CPUs that remain."
        ),
    )
    parser.add_argument(
        "--grain-table",
        choices=GRAIN_TABLE_MODES,
        default=DEFAULT_GRAIN_TABLE,
        help=(
            f"Write completed/<name>{TABLE_SUFFIX} for av1grain.py (default: {DEFAULT_GRAIN_TABLE}). "
            "pair = grain MDegrain2 removed (source vs denoised), "
            "auto = SvtFgEssential --strength -1 on the source alone, off = no table."
        ),
    )
    parser.add_argument("--check", action="store_true",
                        help="Show the CPU plan and check required programs and VapourSynth plugins, then exit. Does not encode.")
    args = parser.parse_args()
    if args.reserve_threads < 0:
        parser.error("--reserve-threads must be >= 0")
    chosen = []
    if args.low:
        chosen.append("--low")
    if args.high:
        chosen.append("--high")
    if args.thsad is not None:
        chosen.append("--thsad")
    if len(chosen) > 1:
        print(
            "Warning: " + " and ".join(chosen) + " cannot be combined. "
            "Nothing was done.\n"
            "Use one of these:\n"
            "  mdegrain.py\n"
            "  mdegrain.py --low\n"
            "  mdegrain.py --high\n"
            "  mdegrain.py --thsad N"
        )
        sys.exit(0)
    if args.low:
        thsad = THSAD_LOW
    elif args.high:
        thsad = THSAD_HIGH
    elif args.thsad is not None:
        if args.thsad < 0:
            parser.error("--thsad must be >= 0")
        thsad = args.thsad
    else:
        thsad = DEFAULT_THSAD
    if args.check:
        print(f"CPU plan: {affinity_log_line(cpu_plan(args.reserve_threads))}")
        check_environment(report_only=True)
        sys.exit(0)
    main(thsad, args.reserve_threads, args.grain_table)
