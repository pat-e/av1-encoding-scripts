#!/usr/bin/env python3

# deint_degrain.py - unified 16-bit VapourSynth prep tool:
# automatic deinterlace / IVTC + MDegrain2 denoise in ONE single 16-bit pass.
# Output goes straight into the xav_automation.py queue.
#
# For every *.mkv in the current folder:
#   1. Inspect scan type, field order (TFF/BFF), MPEG-2 RFF soft-telecine flags,
#      and multi-window vivtc.VFM field cadence (or honor --mode ivtc / qtgmc /
#      fieldmatch / off). Catches both true interlacing, 3:2 telecine ("fake
#      interlaced" DVDs like Dilbert), PAL 2:2 phase-shifted progressive, and
#      progressive-in-interlaced containers.
#   2. Interlaced / telecined sources:
#        - Decode untouched raw fields via BestSource (rff=True; ffms2 fallback).
#        - Promote bit depth to 16-bit keeping native chroma subsampling so
#          interlaced chroma fields are never blended.
#        - Run 16-bit IVTC (vivtc.VFM + lazy 16-bit QTGMC fallback + VDecimate),
#          fieldmatch, or full 16-bit QTGMC (default preset: very-slow).
#        - Conform the now-progressive 16-bit clip to YUV420P16 (no intermediate
#          dither or encode!).
#      Already-progressive sources (deinterlace skipped or --mode off):
#        - Match mdegrain.py's CFR guard: VFR or failed packet-CFR probe is
#          converted to CFR via HandBrakeCLI --cfr --rate (ffmpeg fallback).
#        - Promote to YUV420P16 (lossless bit-shift for 4:2:0; Spline36 for
#          RGB/GRAY/4:2:2/4:4:4).
#   3. Run resolution-adaptive 16-bit MDegrain2 (mvtools, truemotion=0,
#      thsad=250 default / --low 150 / --high 350 / --thsad N, thsadc = thsad // 2;
#      skip with --no-degrain) directly in the SAME 16-bit VapourSynth graph.
#      Opt-in: --bm3d replaces MDegrain2 with CPU BM3D (float32), and
#      --deband low|medium|high debands last, before the dither. Both use vszip
#      (fallbacks on VapourSynth before R81: bm3dcpu, neo_f3kdb).
#   4. Perform a SINGLE error-diffusion dither to yuv420p10le and encode ONE
#      visually transparent CFR intermediate:
#        <=1080p SDR        -> libx264 10-bit CRF 0 veryfast yuv420p10le
#        above 1080p or HDR -> libx265 10-bit CRF 0 superfast yuv420p10le
#   5. mkvmerge: new progressive video first (preserving SAR/DAR, color/HDR10),
#      then all audio, subtitles, chapters, and attachments from the source.
#   6. Verify frames, duration, Progressive scan type, yuv420p10le, packet-CFR,
#      tracks (with legacy mkvmerge language_ietf handling), and chapters.
#
# CPU pin matches mdegrain.py, deinterlace.py, and xav_automation.py.

import argparse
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
DIR_SKIPPED = Path("skipped")
TMP_SUFFIX = ".prep-tmp.mkv"
CFR_TMP_SUFFIX = ".prep-cfr.mkv"

REQUIRED_TOOLS = ["ffmpeg", "ffprobe", "mkvmerge", "mediainfo"]

SOURCE_PLUGINS = (
    ("bs", "vapoursynth-plugin-bestsource", "preferred (Arch extra; exact MPEG-2 RFF & interlaced seeking)"),
    ("ffms2", "ffms2", "fallback (Arch extra; needs /etc/profile.d plugin path)"),
)

BASE_PLUGINS = (
    ("mv", "vapoursynth-plugin-mvtools", "MDegrain2 & QTGMC motion estimation / temporal stabilization (Arch extra)"),
    ("zsmooth", "vapoursynth-plugin-zsmooth-bin", "MDegrain2 prefilter & QTGMC shimmer removal/repair (AUR binary)"),
)
ZNEDI3_PLUGIN = (
    "znedi3",
    "vapoursynth-plugin-znedi3-git",
    "NNEDI3 edge-directed spatial interpolation for QTGMC (AUR)",
)
EEDI3_PLUGIN = (
    "eedi3m",
    "vapoursynth-plugin-eedi3m-git",
    "EEDI3+NNEDI3 interpolation for very-slow/placebo presets (AUR; GCC 16+ needs -include cfloat)",
)
VIVTC_PLUGIN = (
    "vivtc",
    "vapoursynth-plugin-vivtc-git",
    "VFM + VDecimate lossless IVTC & auto-cadence detection (AUR)",
)
# API 4, so it loads on VapourSynth R81 (Arch extra).
VSZIP_PLUGIN = (
    "vszip",
    "vapoursynth-plugin-vszip",
    "optional, only for --deband and --bm3d: CPU deband and BM3D denoise (AUR)",
)
# API 3 fallbacks, usable on VapourSynth before R81 only.
LEGACY_PLUGINS = (("neo_f3kdb", "--deband"), ("bm3dcpu", "--bm3d"))
# --deband plugins in order of preference. vszip renamed Deband to DebandF3K in 25.0.0.
DEBAND_BACKENDS = (("vszip", "DebandF3K"), ("vszip", "Deband"), ("neo_f3kdb", "Deband"))
# --bm3d plugins in order of preference.
BM3D_BACKENDS = (("vszip", "BM3D"), ("bm3dcpu", "BM3Dv2"))

PLUGIN_PATH_FILE = Path("/etc/profile.d/vapoursynth-plugins.sh")
PLUGIN_PATH_LINE = (
    "echo 'export VAPOURSYNTH_EXTRA_PLUGIN_PATH=/usr/lib/vapoursynth' "
    "| sudo tee /etc/profile.d/vapoursynth-plugins.sh"
)

DEFAULT_THSAD = 250
THSAD_LOW = 150
THSAD_HIGH = 350

# --deband thresholds on vszip's 8-bit 0..255 scale (y = cb = cr). Halved for PQ/HLG sources.
DEBAND_PRESETS = {"low": 0.5, "medium": 0.75, "high": 1.0}
DEBAND_NEO_SCALE = 64  # neo_f3kdb thresholds are 14-bit: vszip 1.0 == neo_f3kdb 64
DEBAND_RANGE = 15

# --bm3d (CPU only). Chroma sigma is half of luma.
DEFAULT_BM3D_SIGMA = 3.0
BM3D_SIGMA_MIN, BM3D_SIGMA_MAX = 0.5, 25.0
DEFAULT_BM3D_RADIUS = 1
BM3D_RADIUS_MAX = 2

MAX_VS_CACHE_MIB = 8192
RESERVED_THREADS = 2
INTERRUPTED = False

HEIGHT_SD = 576
HEIGHT_4K = 1080
XAV_PIX_FMTS = {"yuv420p", "yuv420p10le"}

DEFAULT_MODE = "auto"
DEFAULT_PRESET = "very-slow"
DEFAULT_FIELD_ORDER = "auto"
DEFAULT_SOURCE = "auto"

VALID_MODES = ("auto", "ivtc", "fieldmatch", "qtgmc", "off")
VALID_PRESETS = ("medium", "slow", "slower", "very-slow", "placebo")
VALID_FIELD_ORDERS = ("auto", "tff", "bff")
VALID_SOURCES = ("auto", "bestsource", "ffms2")

QTGMC_PRESETS = {
    "medium": {
        "tr0": 2, "tr1": 2, "tr2": 1, "rep0": 4, "rep1": 0, "rep2": 4,
        "edi_mode": "nnedi3", "nsize": 1, "nns": 1, "qual": 1, "eedi3_hp": False,
        "search": 4, "searchparam": 2,
        "source_match": 0, "lossless": 0, "sharpness": 1.0, "sl_mode": 2,
        "thsad1": 640, "thsad2": 256, "thscd1": 180, "thscd2": 98,
    },
    "slow": {
        "tr0": 2, "tr1": 2, "tr2": 1, "rep0": 4, "rep1": 0, "rep2": 4,
        "edi_mode": "nnedi3", "nsize": 1, "nns": 2, "qual": 1, "eedi3_hp": False,
        "search": 4, "searchparam": 2,
        "source_match": 1, "lossless": 0, "sharpness": 0.2, "sl_mode": 2,
        "thsad1": 640, "thsad2": 256, "thscd1": 180, "thscd2": 98,
    },
    "slower": {
        "tr0": 2, "tr1": 2, "tr2": 2, "rep0": 4, "rep1": 0, "rep2": 4,
        "edi_mode": "nnedi3", "nsize": 1, "nns": 2, "qual": 2, "eedi3_hp": False,
        "search": 5, "searchparam": 2,
        "source_match": 3, "lossless": 2, "sharpness": 0.2, "sl_mode": 2,
        "thsad1": 640, "thsad2": 256, "thscd1": 180, "thscd2": 98,
    },
    "very-slow": {
        "tr0": 2, "tr1": 2, "tr2": 2, "rep0": 4, "rep1": 0, "rep2": 4,
        "edi_mode": "eedi3+nnedi3", "nsize": 1, "nns": 2, "qual": 2, "eedi3_hp": False,
        "search": 5, "searchparam": 2,
        "source_match": 3, "lossless": 2, "sharpness": 0.2, "sl_mode": 2,
        "thsad1": 640, "thsad2": 256, "thscd1": 180, "thscd2": 98,
    },
    "placebo": {
        "tr0": 2, "tr1": 2, "tr2": 3, "rep0": 4, "rep1": 0, "rep2": 4,
        "edi_mode": "eedi3+nnedi3", "nsize": 3, "nns": 3, "qual": 2, "eedi3_hp": True,
        "search": 5, "searchparam": 3,
        "source_match": 3, "lossless": 2, "sharpness": 0.2, "sl_mode": 2,
        "thsad1": 640, "thsad2": 256, "thscd1": 180, "thscd2": 98,
    },
}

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

CHROMA_LOC_INFO = {
    "left": (0, "1,2", "left"),
    "center": (1, "2,2", "center"),
    "topleft": (2, "1,1", "top_left"),
    "top": (3, "2,1", "top"),
    "bottomleft": (4, None, "bottom_left"),
    "bottom": (5, None, "bottom"),
}

_X264_10BIT = None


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
            msg = f"      {self.label}: {pct:5.1f}% ({done}/{total} frames, {fps:.1f} fps, ETA {eta})"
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
    text = str(path)
    if text.startswith(("-", "@")):
        return str(Path(path).resolve())
    return text


def safe_move(src, dest):
    src = Path(src)
    dest = Path(dest)
    if dest.exists() or dest.is_symlink():
        raise FileExistsError(f"destination already exists: {dest}")
    try:
        os.link(src, dest)
    except FileExistsError:
        raise FileExistsError(f"destination already exists: {dest}") from None
    except OSError:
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


# --- CPU affinity (matches mdegrain.py / deinterlace.py / xav_automation.py) ---

def logical_cpu_count():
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
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetActiveProcessorCount.argtypes = [wintypes.WORD]
    kernel32.GetActiveProcessorCount.restype = wintypes.DWORD
    return int(kernel32.GetActiveProcessorCount(0xFFFF))


def windows_process_affinity_mask():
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
            "cpu_list": cpu_list, "allowed": allowed, "total": total,
            "mask": mask, "cpus": None,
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
        "cpu_list": cpu_list, "allowed": allowed, "total": total,
        "mask": None, "cpus": allowed_cpus,
    }


def affinity_log_line(plan):
    total = plan["total"]
    allowed = plan["allowed"]
    left = total - allowed
    if sys.platform == "win32":
        return f"Windows CPUs {plan['cpu_list']} ({total} logical CPUs, {allowed} allowed, {left} left free)"
    return f"taskset -c {plan['cpu_list']}  ({total} logical CPUs, last {left} reserved)"


def apply_windows_affinity(mask):
    import ctypes
    from ctypes import wintypes

    if not mask:
        raise RuntimeError("Windows affinity mask is empty.")
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.SetProcessAffinityMask.argtypes = [wintypes.HANDLE, ctypes.c_size_t]
    kernel32.SetProcessAffinityMask.restype = wintypes.BOOL
    if not kernel32.SetProcessAffinityMask(kernel32.GetCurrentProcess(), ctypes.c_size_t(int(mask))):
        raise ctypes.WinError(ctypes.get_last_error())


def apply_cpu_plan(plan):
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


# --- Subprocess helpers ---

def run_json(cmd):
    return json.loads(subprocess.run(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True, text=True,
    ).stdout)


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
    kwargs = {"stdout": subprocess.PIPE, "stderr": subprocess.STDOUT, "text": True}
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
    print(f"    - Running: {' '.join(str(a) for a in args)}")
    kwargs = {"stdout": subprocess.PIPE, "stderr": subprocess.STDOUT, "bufsize": 0}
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
    return sorted(
        f for f in current_dir.glob("*.mkv")
        if f.is_file() and not f.name.startswith(".")
    )


# --- MediaInfo / ffprobe / color / codec / CFR helpers ---

def mediainfo_json(path):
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


def video_fps(track, source_file=None):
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
    text = _hdr_text(track)
    if any(marker in text for marker in HDR_FORMAT_MARKERS):
        return True
    return any(marker in text for marker in HDR_TRANSFER_MARKERS)


def is_hlg(track):
    return any(marker in _hdr_text(track) for marker in HLG_MARKERS)


def is_4k_or_hdr(track):
    return video_height(track) > HEIGHT_4K or is_hdr(track)


def x264_supports_10bit():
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
    if is_4k_or_hdr(track):
        kind = "HDR" if is_hdr(track) else "above 1080p"
        return {
            "codec": "libx265",
            "preset": "superfast",
            "pix_fmt": "yuv420p10le",
            "bit_depth": 10,
            "hb_encoder": "x265_10bit",
            "label": f"libx265 10-bit CRF 0 superfast yuv420p10le, normal GOP ({kind})",
        }
    if not x264_supports_10bit():
        return {
            "codec": "libx265",
            "preset": "superfast",
            "pix_fmt": "yuv420p10le",
            "bit_depth": 10,
            "hb_encoder": "x265_10bit",
            "label": "libx265 10-bit CRF 0 superfast yuv420p10le, normal GOP (ffmpeg libx264 has no yuv420p10le)",
        }
    return {
        "codec": "libx264",
        "preset": "veryfast",
        "pix_fmt": "yuv420p10le",
        "bit_depth": 10,
        "hb_encoder": "x264_10bit",
        "label": "libx264 10-bit CRF 0 veryfast yuv420p10le, normal GOP (<=1080p SDR)",
    }


def detect_vfr(media_info):
    is_vfr = False
    target_cfr_fps = None
    track = video_track(media_info)
    if not track:
        return is_vfr, target_cfr_fps
    frame_rate_mode = track.get("FrameRate_Mode")
    if not (frame_rate_mode and frame_rate_mode.upper() in ["VFR", "VARIABLE"]):
        return is_vfr, target_cfr_fps
    is_vfr = True
    original_fps_str = track.get("FrameRate_Original_String")
    if original_fps_str:
        match = re.search(r"\((\d+/\d+)\)", original_fps_str)
        target_cfr_fps = match.group(1) if match else track.get("FrameRate_Original")
    if not target_cfr_fps:
        target_cfr_fps = track.get("FrameRate_Original")
    if not target_cfr_fps:
        target_cfr_fps = track.get("FrameRate")
    if target_cfr_fps and isinstance(target_cfr_fps, str) and "/" in target_cfr_fps:
        try:
            num, den = map(float, target_cfr_fps.split("/"))
            target_cfr_fps = f"{num / den:.3f}"
        except ValueError:
            pass
    return is_vfr, target_cfr_fps


def _read_video_packets(source_file, limit):
    interval_cmd = [
        "ffprobe", "-v", "error", "-select_streams", "v:0",
        "-show_entries", "packet=pts_time,dts_time,duration_time",
        "-read_intervals", f"%+#{limit}",
        "-of", "json", safe_path_arg(source_file),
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
        "-of", "csv=p=0:nokey=1", safe_path_arg(source_file),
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
    measured = durations[CFR_EDGE_DROP:-CFR_EDGE_DROP] if len(durations) > CFR_EDGE_DROP * 2 + 8 else durations
    ordered = sorted(measured)
    mid = len(ordered) // 2
    median = ordered[mid] if len(ordered) % 2 else 0.5 * (ordered[mid - 1] + ordered[mid])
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


def prep_is_vfr(path):
    try:
        mode = (video_track(mediainfo_json(path)) or {}).get("FrameRate_Mode") or ""
    except Exception:
        return False
    return str(mode).upper() in ("VFR", "VARIABLE")


def intermediate_cfr_ok(path):
    if prep_is_vfr(path):
        return False, "MediaInfo still VFR"
    ok, reason, _nominal = probe_true_cfr(path)
    if ok or "too few" in reason:
        return True, reason
    return False, reason


def handbrake_rate(track, source_file, vfr_target=None):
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


def run_handbrake_cfr(source_file, output_file, plan, target_fps):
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
    args += ["-an", "-sn", "-dn", "-map_metadata", "-1", "-map_chapters", "-1", safe_path_arg(output_file)]
    try:
        run_logged(args)
    except RuntimeError as exc:
        print(f"    - Warning: {exc}")
        return False
    return file_is_usable(output_file)


def prepare_cfr_progressive(file_path, cfr_file, track, is_vfr, target_cfr_fps, plan, color):
    """For progressive sources only (never interlaced): ensure CFR before MDegrain2."""
    true_cfr, cfr_reason, _nominal = probe_true_cfr(file_path, track)
    if true_cfr:
        print(f"    - Packet CFR probe: PASS ({cfr_reason})")
    else:
        print(f"    - Packet CFR probe: FAIL ({cfr_reason}) -> CFR conversion")
    if is_vfr:
        print("    - MediaInfo VFR: CFR conversion required (probe cannot skip)")
    if true_cfr and not is_vfr:
        return file_path, False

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
    print(f"    - Progressive MDegrain source is the CFR intermediate: {cfr_file.name}")
    return cfr_file, True


# --- Color, SAR, metadata helpers ---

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
        wx, wy = _scaled_int(item["white_point_x"], 50000), _scaled_int(item["white_point_y"], 50000)
        lmax, lmin = _scaled_int(item["max_luminance"], 10000), _scaled_int(item["min_luminance"], 10000)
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


def ffprobe_stream_info(path):
    info = run_json([
        "ffprobe", "-v", "error", "-select_streams", "v:0",
        "-show_entries", (
            "stream=codec_name,width,height,color_range,color_space,color_transfer,"
            "color_primaries,chroma_location,pix_fmt,field_order,"
            "sample_aspect_ratio,display_aspect_ratio,r_frame_rate,avg_frame_rate"
        ),
        "-of", "json", safe_path_arg(path),
    ])
    stream = (info.get("streams") or [{}])[0]
    side = {}
    try:
        frames = run_json([
            "ffprobe", "-v", "error", "-select_streams", "v:0",
            "-read_intervals", "%+#1",
            "-show_frames", "-show_entries", "frame=chroma_location,interlaced_frame,top_field_first:frame_side_data",
            "-of", "json", safe_path_arg(path),
        ])
    except (subprocess.CalledProcessError, json.JSONDecodeError, TypeError, ValueError):
        frames = {}
    for frame in frames.get("frames") or []:
        if not _known_color(stream.get("chroma_location")) and _known_color(frame.get("chroma_location")):
            stream["chroma_location"] = frame["chroma_location"]
        if "frame_tff" not in side and frame.get("top_field_first") is not None:
            side["frame_tff"] = int(frame["top_field_first"])
            side["frame_interlaced"] = int(frame.get("interlaced_frame") or 0)
        for item in frame.get("side_data_list") or []:
            kind = item.get("side_data_type") or ""
            if "Mastering display" in kind and "master" not in side:
                side["master"] = item
            elif "Content light level" in kind and "cll" not in side:
                side["cll"] = item
    return stream, side


def parse_sar(stream):
    raw = str((stream or {}).get("sample_aspect_ratio") or "").strip()
    if not raw or raw in ("N/A", "0:1", "0:0", "1:1"):
        return None
    sep = ":" if ":" in raw else ("/" if "/" in raw else None)
    if not sep:
        return None
    try:
        num, den = map(int, raw.split(sep, 1))
    except ValueError:
        return None
    if num <= 0 or den <= 0 or num == den:
        return None
    return num, den


def _put_mux(mux, flag, value):
    if value is None or value == "":
        return
    mux[flag] = value


def _decimal_text(value):
    number = float(value)
    text = f"{number:.8f}".rstrip("0").rstrip(".")
    return text or "0"


def resolve_color(src_props, probed, side, track, output_bits=10):
    props = src_props or {}
    names = {
        "color_primaries": None, "color_transfer": None, "color_space": None,
        "color_range": None, "chroma_location": None,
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
    codec = plan["codec"]
    args = ["-c:v", codec, "-crf", "0", "-preset", plan["preset"], "-pix_fmt", plan["pix_fmt"]]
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
    if is_hdr(track):
        return "2020ncl"
    if track:
        std = str(track.get("Standard") or "").upper()
        if "NTSC" in std:
            return "170m"
        if "PAL" in std:
            return "470bg"
        if video_height(track) <= HEIGHT_SD:
            return "170m"
    return "709"


# --- Field order, RFF soft-telecine, and cadence probing ---

def detect_field_order(cli_order, track, probed, side, vs_clip=None):
    if cli_order == "tff":
        return True, "CLI --field-order tff"
    if cli_order == "bff":
        return False, "CLI --field-order bff"

    if vs_clip is not None and vs_clip.num_frames > 0:
        tff_votes = bff_votes = 0
        n = vs_clip.num_frames
        for frac in (0.05, 0.25, 0.5, 0.75, 0.9):
            idx = max(0, min(n - 1, int(n * frac)))
            try:
                fb = int(vs_clip.get_frame(idx).props.get("_FieldBased", 0))
            except Exception:
                fb = 0
            if fb == 2:
                tff_votes += 1
            elif fb == 1:
                bff_votes += 1
        if tff_votes > bff_votes:
            return True, f"VapourSynth _FieldBased=2 ({tff_votes}/{tff_votes + bff_votes} samples)"
        if bff_votes > tff_votes:
            return False, f"VapourSynth _FieldBased=1 ({bff_votes}/{tff_votes + bff_votes} samples)"

    fo = str((probed or {}).get("field_order") or "").strip().lower()
    if fo in ("tt", "tb"):
        return True, f"ffprobe field_order={fo}"
    if fo in ("bb", "bt"):
        return False, f"ffprobe field_order={fo}"

    so = str((track or {}).get("ScanOrder") or (track or {}).get("ScanOrder_String") or "").strip().lower()
    if "tff" in so or "top" in so:
        return True, f"MediaInfo ScanOrder={so}"
    if "bff" in so or "bottom" in so:
        return False, f"MediaInfo ScanOrder={so}"

    if side and side.get("frame_interlaced"):
        tff = bool(side.get("frame_tff"))
        return tff, f"ffprobe frame top_field_first={int(tff)}"

    return True, "default TFF (source did not declare field order)"


def probe_mpeg2_rff(file_path, duration_sec):
    positions = [0.0] if not duration_sec or duration_sec <= 0 else [
        max(0.0, duration_sec * frac) for frac in (0.08, 0.30, 0.55, 0.80)
    ]
    total = repeated = 0
    for pos in positions:
        cmd = [
            "ffprobe", "-v", "error", "-select_streams", "v:0",
            "-read_intervals", f"{pos:.1f}%+#60",
            "-show_frames", "-show_entries", "frame=repeat_pict",
            "-of", "csv=p=0:nokey=1", safe_path_arg(file_path),
        ]
        try:
            out = subprocess.run(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=15,
            ).stdout
        except (OSError, subprocess.SubprocessError):
            continue
        for line in out.splitlines():
            part = line.strip().split(",")[0].strip()
            if not part:
                continue
            try:
                val = int(part)
            except ValueError:
                continue
            total += 1
            if val > 0:
                repeated += 1
    return repeated, total, (repeated / total) if total else 0.0


def _sample_window_slices(num_frames, num_windows=7, win_len=75):
    if num_frames <= 10 or num_frames <= win_len * 2:
        return [(0, num_frames)]
    starts = []
    lo = int(num_frames * 0.05)
    hi = max(lo + 1, int(num_frames * 0.90) - win_len)
    if num_windows <= 1 or hi <= lo:
        return [(lo, min(num_frames, lo + win_len))]
    for i in range(num_windows):
        s = lo + int(round((hi - lo) * i / (num_windows - 1)))
        e = min(num_frames, s + win_len)
        if e - s >= 20 and (not starts or s >= starts[-1][1]):
            starts.append((s, e))
    return starts or [(0, min(num_frames, win_len))]


def probe_cadence_vivtc(clip, tff, fps_val, scan_type, rff_ratio):
    """Multi-window vivtc.VFM(micout=1) + PlaneStats cadence probe."""
    import vapoursynth as vs
    core = vs.core

    windows = _sample_window_slices(clip.num_frames, num_windows=7, win_len=75)
    parts = [clip[s:e] for s, e in windows]
    sample = parts[0] if len(parts) == 1 else core.std.Splice(parts, mismatch=False)
    if sample.format.color_family == vs.RGB:
        sample8 = core.resize.Bicubic(sample, format=vs.YUV420P8, matrix_s="709")
    elif sample.format.bits_per_sample != 8 or sample.format.sample_type != vs.INTEGER:
        sample8 = core.resize.Point(
            sample, format=sample.format.replace(bits_per_sample=8, sample_type=vs.INTEGER).id,
        )
    else:
        sample8 = sample

    order = 1 if tff else 0
    matched = core.vivtc.VFM(
        sample8, order=order, mode=1, mchroma=True, cthresh=9, mi=80, chroma=True, micmatch=1, micout=1,
    )
    raw_prev = sample8[0] + sample8[:-1]
    mat_prev = matched[0] + matched[:-1]
    raw_diff_clip = core.std.PlaneStats(sample8, raw_prev, plane=0)
    mat_diff_clip = core.std.PlaneStats(matched, mat_prev, plane=0)

    active = raw_combed = matched_combed = alt_matches = mic_reduced = unmatched_combed = 0
    matched_diffs_by_win = []
    win_phase5_scores = []

    offset = 0
    for s, e in windows:
        wlen = e - s
        w_mat_diffs = []
        w_active = []
        phase_non_c = [0, 0, 0, 0, 0]
        phase_counts = [0, 0, 0, 0, 0]
        for j in range(wlen):
            idx = offset + j
            mf = matched.get_frame(idx)
            rd = float(raw_diff_clip.get_frame(idx).props.get("PlaneStatsDiff", 0.0))
            md = float(mat_diff_clip.get_frame(idx).props.get("PlaneStatsDiff", 0.0))
            props = mf.props
            mics = props.get("VFMMics")
            c_mic = int(mics[1]) if mics is not None and len(mics) >= 2 else 0
            match_code = int(props.get("VFMMatch", 1))
            chosen_mic = (
                int(mics[match_code]) if mics is not None and 0 <= match_code < len(mics) else c_mic
            )
            combed_after = int(props.get("_Combed", 0))

            w_mat_diffs.append(md)
            is_motion = j > 0 and rd >= 0.0025
            w_active.append(is_motion)
            if is_motion:
                active += 1
                phase = j % 5
                phase_counts[phase] += 1
                if match_code != 1:
                    phase_non_c[phase] += 1
                if c_mic >= 80:
                    raw_combed += 1
                if combed_after:
                    matched_combed += 1
                if match_code != 1 and chosen_mic < c_mic:
                    alt_matches += 1
                if c_mic >= 80 and chosen_mic <= c_mic * 0.75:
                    mic_reduced += 1
                if combed_after and chosen_mic >= 80 and chosen_mic >= c_mic * 0.80:
                    unmatched_combed += 1
        matched_diffs_by_win.append((w_mat_diffs, w_active))
        if sum(phase_counts) >= 20:
            rates = sorted(
                (phase_non_c[k] / phase_counts[k]) if phase_counts[k] else 0.0
                for k in range(5)
            )
            top_phases = max(rates[4], 0.5 * (rates[3] + rates[4]))
            bot_phases = sum(rates[:3]) / 3.0
            win_phase5_scores.append(max(0.0, top_phases - bot_phases))
        offset += wlen

    dup_cycles = total_cycles = 0
    for w_diffs, w_act in matched_diffs_by_win:
        for start in range(1, len(w_diffs) - 4, 5):
            if sum(w_act[start:start + 5]) < 2:
                continue
            grp = sorted(w_diffs[start:start + 5])
            max_d = grp[4]
            if max_d < 0.004:
                continue
            total_cycles += 1
            if grp[0] <= max_d * 0.35:
                dup_cycles += 1

    stats = {
        "method": "vivtc.VFM",
        "sampled_frames": sample8.num_frames,
        "active_frames": active,
        "raw_combed_rate": (raw_combed / active) if active else 0.0,
        "matched_combed_rate": (matched_combed / active) if active else 0.0,
        "unmatched_combed_rate": (unmatched_combed / active) if active else 0.0,
        "alt_match_rate": (alt_matches / active) if active else 0.0,
        "mic_reduction_rate": (mic_reduced / raw_combed) if raw_combed else 0.0,
        "cycle5_dup_rate": (dup_cycles / total_cycles) if total_cycles else 0.0,
        "cycle5_total": total_cycles,
        "phase5_lock": (sum(win_phase5_scores) / len(win_phase5_scores)) if win_phase5_scores else 0.0,
        "rff_ratio": rff_ratio,
    }
    return decide_mode_from_stats(stats, fps_val, scan_type)


def probe_cadence_ffmpeg(file_path, duration_sec, tff, fps_val, scan_type, rff_ratio):
    positions = [0.0] if not duration_sec or duration_sec <= 0 else [
        max(0.0, duration_sec * frac) for frac in (0.05, 0.20, 0.40, 0.60, 0.80)
    ]
    order = "tff" if tff else "bff"
    raw_tff = raw_bff = raw_prog = fm_prog = fm_combed = asym_frames = active_frames = 0
    try:
        sinfo = run_json([
            "ffprobe", "-v", "error", "-select_streams", "v:0",
            "-show_entries", "stream=width,height", "-of", "json", safe_path_arg(file_path),
        ])
        w, h = int(sinfo["streams"][0]["width"]), int(sinfo["streams"][0]["height"])
    except Exception:
        w, h = 720, 480
    probe_w = min(w, 160)
    frame_bytes = probe_w * h

    for pos in positions:
        p_idet = subprocess.run(
            ["ffmpeg", "-v", "info", "-ss", f"{pos:.2f}", "-t", "2.5",
             "-i", safe_path_arg(file_path), "-vf", "idet", "-an", "-f", "null", "-"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        m = re.findall(r"Multi frame detection:\s*TFF:\s*(\d+)\s*BFF:\s*(\d+)\s*Progressive:\s*(\d+)", p_idet.stderr)
        if m:
            t_c, b_c, p_c = map(int, m[-1])
            raw_tff += t_c
            raw_bff += b_c
            raw_prog += p_c

        p_fm = subprocess.run(
            ["ffmpeg", "-v", "info", "-ss", f"{pos:.2f}", "-t", "2.5",
             "-i", safe_path_arg(file_path), "-vf", f"fieldmatch=order={order}:combmatch=sc,showinfo",
             "-an", "-f", "null", "-"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        fm_prog += len(re.findall(r"i:P\b", p_fm.stderr))
        fm_combed += len(re.findall(r"i:[TB]\b", p_fm.stderr))

        raw_bytes = subprocess.run(
            ["ffmpeg", "-v", "error", "-ss", f"{pos:.2f}", "-i", safe_path_arg(file_path),
             "-vf", f"scale={probe_w}:{h}:flags=fast_bilinear,format=gray",
             "-frames:v", "55", "-f", "rawvideo", "-"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        ).stdout
        n_frames = len(raw_bytes) // frame_bytes
        if n_frames >= 10:
            prev_t = prev_b = None
            sample_rows = range(0, h - 1, 4)
            for fi in range(n_frames):
                base = fi * frame_bytes
                cur_t, cur_b = bytearray(), bytearray()
                for ry in sample_rows:
                    off_t = base + ry * probe_w
                    off_b = base + (ry + 1) * probe_w
                    cur_t.extend(raw_bytes[off_t:off_t + probe_w])
                    cur_b.extend(raw_bytes[off_b:off_b + probe_w])
                if prev_t is not None:
                    dt = sum(abs(a - b) for a, b in zip(cur_t, prev_t)) / len(cur_t)
                    db = sum(abs(a - b) for a, b in zip(cur_b, prev_b)) / len(cur_b)
                    hi_d, lo_d = max(dt, db), min(dt, db)
                    if hi_d >= 3.0:
                        active_frames += 1
                        if hi_d >= lo_d * 1.45 and (hi_d - lo_d) >= 1.2:
                            asym_frames += 1
                prev_t, prev_b = cur_t, cur_b

    raw_tot = raw_tff + raw_bff + raw_prog
    raw_comb_rate = ((raw_tff + raw_bff) / raw_tot) if raw_tot else 0.0
    fm_tot = fm_prog + fm_combed
    mat_comb_rate = (fm_combed / fm_tot) if fm_tot else 0.0
    alt_rate = (asym_frames / active_frames) if active_frames else 0.0
    dup5_rate = min(1.0, alt_rate * 2.0) if alt_rate >= 0.14 else 0.0

    stats = {
        "method": "ffmpeg fallback (vivtc not installed)",
        "sampled_frames": fm_tot,
        "active_frames": active_frames,
        "raw_combed_rate": raw_comb_rate,
        "matched_combed_rate": mat_comb_rate,
        "unmatched_combed_rate": mat_comb_rate,
        "alt_match_rate": alt_rate,
        "mic_reduction_rate": max(0.0, 1.0 - (mat_comb_rate / raw_comb_rate)) if raw_comb_rate > 0 else 0.0,
        "cycle5_dup_rate": dup5_rate,
        "cycle5_total": active_frames // 5,
        "phase5_lock": 0.0,
        "rff_ratio": rff_ratio,
    }
    return decide_mode_from_stats(stats, fps_val, scan_type)


def decide_mode_from_stats(stats, fps_val, scan_type):
    is_ntsc_30 = fps_val is not None and 28.5 <= fps_val <= 31.0
    is_pal_25 = fps_val is not None and 24.5 <= fps_val <= 26.0
    scan_is_prog = str(scan_type or "").strip().lower() == "progressive"

    raw_c = stats["raw_combed_rate"]
    mat_c = stats["matched_combed_rate"]
    unmat_c = stats.get("unmatched_combed_rate", mat_c)
    alt = stats["alt_match_rate"]
    mic_red = stats.get("mic_reduction_rate", 0.0)
    dup5 = stats["cycle5_dup_rate"]
    phase5 = stats.get("phase5_lock", 0.0)
    rff = stats["rff_ratio"]

    if rff >= 0.05 and (is_ntsc_30 or (fps_val is not None and 23.0 <= fps_val <= 31.0)):
        kind = "soft-telecine" if rff >= 0.35 else "mixed soft+hard telecine"
        return (
            "ivtc", kind,
            f"MPEG-2 RFF repeat_pict={rff*100:.1f}% -> BestSource(rff=True) + VFM + VDecimate (23.976p)",
            stats,
        )

    if is_ntsc_30:
        very_strong_phase5 = phase5 >= 0.40 and alt >= 0.15 and dup5 >= 0.45
        strong_phase5 = phase5 >= 0.25 and alt >= 0.10 and dup5 >= 0.35 and unmat_c < 0.45
        strong_match_clear = (
            alt >= 0.12 and unmat_c < 0.35
            and (dup5 >= 0.35 or mic_red >= 0.45 or (raw_c > 0 and mat_c <= raw_c * 0.55))
        )
        if very_strong_phase5 or strong_phase5 or strong_match_clear:
            return (
                "ivtc", "3:2 hard-telecine",
                (
                    f"3:2 cadence detected (raw={raw_c*100:.1f}%, unmatched={unmat_c*100:.1f}%, "
                    f"alt={alt*100:.1f}%, phase5={phase5*100:.0f}%, 3:2-cycle={dup5*100:.0f}%) -> lossless IVTC to 23.976p"
                ),
                stats,
            )
        if raw_c >= 0.08 or unmat_c >= 0.20:
            if not scan_is_prog:
                return (
                    "qtgmc", "true interlaced (NTSC)",
                    f"fields do not pair cleanly (raw={raw_c*100:.1f}%, unmatched={unmat_c*100:.1f}%, alt={alt*100:.1f}%, phase5={phase5*100:.0f}%) -> QTGMC",
                    stats,
                )
            return (
                "none", "already progressive (30p)",
                f"ScanType=Progressive and no 3:2 telecine cadence (alt={alt*100:.1f}%, phase5={phase5*100:.0f}%); skipping deinterlace",
                stats,
            )
        if not scan_is_prog:
            return (
                "fieldmatch", "progressive-in-interlaced (30p)",
                f"flagged '{scan_type}' but minimal combing (raw={raw_c*100:.1f}%) -> lossless VFM to 29.97p",
                stats,
            )
        return "none", "already progressive", f"ScanType=Progressive and minimal combing (raw={raw_c*100:.1f}%)", stats

    if is_pal_25:
        if alt >= 0.15 and unmat_c < 0.25:
            return (
                "fieldmatch", "PAL 2:2 field-shifted progressive",
                f"field-match cleared combing (raw={raw_c*100:.1f}% -> unmatched={unmat_c*100:.1f}%, alt={alt*100:.1f}%) -> lossless VFM to 25p",
                stats,
            )
        if raw_c >= 0.08 or unmat_c >= 0.20:
            if not scan_is_prog:
                return (
                    "qtgmc", "true interlaced (PAL)",
                    f"fields do not pair cleanly (raw={raw_c*100:.1f}%, unmatched={unmat_c*100:.1f}%) -> QTGMC to 50p",
                    stats,
                )
            return (
                "none", "already progressive (25p)",
                f"ScanType=Progressive and no 2:2 field shift (alt={alt*100:.1f}%); skipping deinterlace",
                stats,
            )
        if not scan_is_prog:
            return (
                "fieldmatch", "progressive-in-interlaced (PAL 25p)",
                f"flagged '{scan_type}' but minimal combing (raw={raw_c*100:.1f}%) -> lossless VFM to 25p",
                stats,
            )
        return "none", "already progressive", f"ScanType=Progressive and minimal combing (raw={raw_c*100:.1f}%)", stats

    if scan_is_prog:
        return "none", "already progressive", f"ScanType=Progressive ({fps_val or 0:.3f} fps); skipping deinterlace", stats
    return "qtgmc", "interlaced", f"ScanType='{scan_type}' ({fps_val or 0:.3f} fps, raw={raw_c*100:.1f}%) -> QTGMC", stats


# --- 16-bit QTGMC, IVTC, and MDegrain2 (single unified VapourSynth graph) ---

def zimg_range(color):
    """zimg range name of the source. GRAY -> YUV must set it: zimg's YUV output default is limited."""
    return "full" if (color or {}).get("names", {}).get("color_range") == "pc" else "limited"


def _promote_16bit_preserve_subsampling(clip, track, color):
    """Promote to 16-bit integer WITHOUT altering interlaced chroma subsampling."""
    import vapoursynth as vs
    core = vs.core
    fmt = clip.format
    if fmt.color_family == vs.RGB:
        matrix = _zimg_matrix(color, track)
        print(f"    - Promoting {fmt.name} -> YUV444P16 (matrix={matrix}) before deinterlace")
        return core.resize.Point(clip, format=vs.YUV444P16, matrix_s=matrix)
    if fmt.color_family not in (vs.YUV, vs.GRAY):
        raise RuntimeError(f"unsupported color family {fmt.name}")
    if fmt.sample_type == vs.INTEGER and fmt.bits_per_sample == 16:
        return clip
    target = fmt.replace(bits_per_sample=16, sample_type=vs.INTEGER)
    if fmt.sample_type == vs.INTEGER and fmt.bits_per_sample <= 16:
        return core.resize.Point(clip, format=target.id)
    return core.resize.Spline36(clip, format=target.id)


def _conform_progressive_yuv420p16(clip, track, color):
    """Ensure a progressive clip is YUV420P16 before MDegrain2 (no intermediate dithering)."""
    import vapoursynth as vs
    core = vs.core
    clip = core.std.SetFieldBased(clip, 0)
    clip = core.std.RemoveFrameProps(clip, props=["_Field"])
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
    elif family == vs.GRAY:
        kwargs["range_in_s"] = kwargs["range_s"] = zimg_range(color)
    elif family != vs.YUV:
        raise RuntimeError(f"unsupported color family {clip.format.name}")
    cloc = (color or {}).get("names", {}).get("chroma_location")
    if cloc in CHROMA_LOC_INFO:
        kwargs["chromaloc_s"] = CHROMA_LOC_INFO[cloc][2]
    print(f"    - Converting progressive {clip.format.name} -> YUV420P16 (Spline36)")
    return core.resize.Spline36(clip, **kwargs)


def _finalize_yuv420p10(clip, color):
    """Single final error-diffusion dither from progressive 16-bit or float32 to yuv420p10le."""
    import vapoursynth as vs
    core = vs.core
    clip = core.std.SetFieldBased(clip, 0)
    clip = core.std.RemoveFrameProps(clip, props=["_Field"])
    fmt = clip.format
    if fmt.color_family == vs.YUV and fmt.subsampling_w == 1 and fmt.subsampling_h == 1:
        return core.resize.Point(clip, format=vs.YUV420P10, dither_type="error_diffusion")
    kwargs = {"format": vs.YUV420P10, "dither_type": "error_diffusion"}
    if fmt.color_family == vs.GRAY:
        kwargs["range_in_s"] = kwargs["range_s"] = zimg_range(color)
    cloc = (color or {}).get("names", {}).get("chroma_location")
    if cloc in CHROMA_LOC_INFO:
        kwargs["chromaloc_s"] = CHROMA_LOC_INFO[cloc][2]
    print(f"    - Converting progressive {fmt.name} -> YUV420P10 (Spline36 + error diffusion)")
    return core.resize.Spline36(clip, **kwargs)


def _qtgmc_bob(clip, tff):
    import vapoursynth as vs
    core = vs.core
    return core.std.SetFieldBased(
        core.resize.Bob(clip, filter="bicubic", filter_param_a=0.0, filter_param_b=0.5, tff=tff),
        0,
    )


def _qtgmc_reinterlace(clip, tff):
    import vapoursynth as vs
    core = vs.core
    sf = core.std.SeparateFields(clip, tff=tff)
    re = core.std.DoubleWeave(core.std.SelectEvery(sf, cycle=4, offsets=[0, 3]), tff=tff)[::2]
    return core.std.SetFieldBased(re, 2 if tff else 1)


def _qtgmc_make_lossless(clip, orig, tff):
    import vapoursynth as vs
    core = vs.core
    orig_f = core.std.SeparateFields(orig, tff=tff)
    clip_f = core.std.SeparateFields(clip, tff=tff)
    even_frames = core.std.DoubleWeave(
        core.std.Interleave([orig_f[0::2], core.std.SelectEvery(clip_f, cycle=4, offsets=[1])]),
        tff=tff,
    )[::2]
    odd_frames = core.std.DoubleWeave(
        core.std.Interleave([core.std.SelectEvery(clip_f, cycle=4, offsets=[2]), orig_f[1::2]]),
        tff=tff,
    )[::2]
    woven = core.std.SetFieldBased(core.std.Interleave([even_frames, odd_frames]), 0)
    repaired = core.zsmooth.Repair(woven, clip, mode=1)
    rep_f = core.std.SeparateFields(repaired, tff=tff)
    even_clean = core.std.DoubleWeave(
        core.std.Interleave([orig_f[0::2], core.std.SelectEvery(rep_f, cycle=4, offsets=[1])]),
        tff=tff,
    )[::2]
    odd_clean = core.std.DoubleWeave(
        core.std.Interleave([core.std.SelectEvery(rep_f, cycle=4, offsets=[2]), orig_f[1::2]]),
        tff=tff,
    )[::2]
    return core.std.SetFieldBased(core.std.Interleave([even_clean, odd_clean]), 0)


def _qtgmc_keep_only_bob_shimmer_fixes(inp, ref, rep=4):
    import vapoursynth as vs
    core = vs.core
    if rep <= 0:
        return inp
    bits = inp.format.bits_per_sample
    neutral = 1 << (bits - 1)
    vert = [0, 1, 0, 0, 0, 0, 1, 0]
    horiz = [0, 0, 0, 1, 1, 0, 0, 0]
    ed = 1 if rep in (1, 2, 3) else 2
    od = 0 if rep in (1, 3) else (1 if rep in (2, 4) else 2)

    diff = core.std.MakeDiff(ref, inp)
    choke1 = core.std.Minimum(diff, coordinates=vert)
    if ed >= 2:
        choke1 = core.std.Minimum(choke1, coordinates=vert)
    if od >= 1:
        choke1 = core.std.Minimum(choke1, coordinates=horiz)
    if od >= 2:
        choke1 = core.std.Minimum(choke1, coordinates=horiz)
    choke1 = core.std.Maximum(choke1, coordinates=vert)
    if ed >= 2:
        choke1 = core.std.Maximum(choke1, coordinates=vert)
    if od >= 1:
        choke1 = core.std.Maximum(choke1, coordinates=horiz)
    if od >= 2:
        choke1 = core.std.Maximum(choke1, coordinates=horiz)

    choke2 = core.std.Maximum(diff, coordinates=vert)
    if ed >= 2:
        choke2 = core.std.Maximum(choke2, coordinates=vert)
    if od >= 1:
        choke2 = core.std.Maximum(choke2, coordinates=horiz)
    if od >= 2:
        choke2 = core.std.Maximum(choke2, coordinates=horiz)
    choke2 = core.std.Minimum(choke2, coordinates=vert)
    if ed >= 2:
        choke2 = core.std.Minimum(choke2, coordinates=vert)
    if od >= 1:
        choke2 = core.std.Minimum(choke2, coordinates=horiz)
    if od >= 2:
        choke2 = core.std.Minimum(choke2, coordinates=horiz)

    restored_diff = core.std.Expr(
        [diff, choke1, choke2],
        f"x {neutral} > y {neutral} max x min z {neutral} min x max ?",
    )
    return core.std.MergeDiff(inp, restored_diff)


def _qtgmc_edi(clip, tff, edi_mode, nsize, nns, qual, eedi3_hp=False):
    import vapoursynth as vs
    core = vs.core
    field = 3 if tff else 2
    nn = core.znedi3.nnedi3(clip, field=field, nsize=nsize, nns=nns, qual=qual)
    if edi_mode == "eedi3+nnedi3":
        edi = core.eedi3m.EEDI3(
            clip, field=field, sclip=nn,
            alpha=0.2, beta=0.25, gamma=40.0, nrad=2, mdis=20,
            hp=eedi3_hp, ucubic=True, cost3=True, vcheck=2,
        )
    else:
        edi = nn
    return core.std.SetFieldBased(edi, 0)


def _mv_degrain_tr(clip, sup, vecs, tr, thsad, thscd1, thscd2, chroma=True):
    import vapoursynth as vs
    core = vs.core
    plane = 4 if chroma else 0
    if tr <= 0:
        return clip
    if tr == 1:
        return core.mv.Degrain1(
            clip, sup, vecs["bv1"], vecs["fv1"],
            thsad=thsad, plane=plane, thscd1=thscd1, thscd2=thscd2,
        )
    if tr == 2:
        return core.mv.Degrain2(
            clip, sup, vecs["bv1"], vecs["fv1"], vecs["bv2"], vecs["fv2"],
            thsad=thsad, plane=plane, thscd1=thscd1, thscd2=thscd2,
        )
    return core.mv.Degrain3(
        clip, sup,
        vecs["bv1"], vecs["fv1"], vecs["bv2"], vecs["fv2"], vecs["bv3"], vecs["fv3"],
        thsad=thsad, plane=plane, thscd1=thscd1, thscd2=thscd2,
    )


def build_qtgmc(clip, tff, preset=DEFAULT_PRESET, fps_divisor=1):
    import vapoursynth as vs
    core = vs.core
    p = QTGMC_PRESETS[preset]
    chroma = clip.format.color_family != vs.GRAY
    pel, blksize, overlap = (1, 32, 16) if clip.height > HEIGHT_4K else (2, 16, 8)

    bobbed = _qtgmc_bob(clip, tff)
    sc = 28 if hasattr(core, "misc") else 0
    ts1 = core.zsmooth.TemporalSoften(bobbed, radius=1, threshold=[255], scenechange=sc, scalep=1)
    ts2 = core.zsmooth.TemporalSoften(bobbed, radius=2, threshold=[255], scenechange=sc, scalep=1)
    binomial0 = core.std.Merge(core.std.Merge(ts1, ts2, 0.357), bobbed, 0.125)
    repair0 = _qtgmc_keep_only_bob_shimmer_fixes(binomial0, bobbed, rep=p["rep0"])
    srch_blur = core.zsmooth.RemoveGrain(repair0, mode=12)
    srch_clip = core.std.Merge(srch_blur, repair0, 0.35)

    srch_super = core.mv.Super(
        srch_clip, pel=pel, sharp=2, rfilter=4, hpad=blksize, vpad=blksize, chroma=chroma,
    )
    max_tr = max(p["tr1"], p["tr2"], 1)
    common_mv = dict(
        blksize=blksize, overlap=overlap, search=p["search"],
        searchparam=p["searchparam"], truemotion=0, chroma=chroma,
    )
    vecs = {}
    for delta in range(1, max_tr + 1):
        vecs[f"bv{delta}"] = core.mv.Analyse(srch_super, isb=True, delta=delta, **common_mv)
        vecs[f"fv{delta}"] = core.mv.Analyse(srch_super, isb=False, delta=delta, **common_mv)

    edi = _qtgmc_edi(clip, tff, p["edi_mode"], p["nsize"], p["nns"], p["qual"], p["eedi3_hp"])
    edi_super = core.mv.Super(edi, pel=pel, sharp=2, levels=1, hpad=blksize, vpad=blksize, chroma=chroma)
    degrain1 = _mv_degrain_tr(
        edi, edi_super, vecs, p["tr1"], p["thsad1"], p["thscd1"], p["thscd2"], chroma=chroma,
    )
    if p["rep1"] > 0:
        degrain1 = _qtgmc_keep_only_bob_shimmer_fixes(degrain1, edi, rep=p["rep1"])

    matched = degrain1
    if p["source_match"] >= 1:
        re1 = _qtgmc_reinterlace(degrain1, tff)
        err1 = core.std.MakeDiff(clip, re1)
        if p["source_match"] >= 3:
            boosted = core.std.MergeDiff(clip, err1)
            match_edi = _qtgmc_edi(boosted, tff, "nnedi3", nsize=1, nns=2, qual=1)
            match_sup = core.mv.Super(
                match_edi, pel=pel, sharp=2, levels=1, hpad=blksize, vpad=blksize, chroma=chroma,
            )
            matched = _mv_degrain_tr(
                match_edi, match_sup, vecs, p["tr1"], p["thsad1"], p["thscd1"], p["thscd2"], chroma=chroma,
            )
            re2 = _qtgmc_reinterlace(matched, tff)
            err2 = core.std.MakeDiff(clip, re2)
            matched = core.std.MergeDiff(matched, _qtgmc_bob(err2, tff))
        else:
            matched = core.std.MergeDiff(degrain1, _qtgmc_bob(err1, tff))

    if p["lossless"] >= 2:
        matched = _qtgmc_make_lossless(matched, clip, tff)

    sharp_out = matched
    sharpness = p["sharpness"]
    if sharpness > 0:
        blur = core.zsmooth.RemoveGrain(matched, mode=12)
        sharp = core.std.Expr([matched, blur], f"x x y - {sharpness:.4f} * +")
        if p["sl_mode"] >= 2:
            m_super = core.mv.Super(
                matched, pel=pel, sharp=2, levels=1, hpad=blksize, vpad=blksize, chroma=chroma,
            )
            bcomp = core.mv.Compensate(
                matched, m_super, vecs["bv1"],
                thsad=p["thsad1"], thscd1=p["thscd1"], thscd2=p["thscd2"],
            )
            fcomp = core.mv.Compensate(
                matched, m_super, vecs["fv1"],
                thsad=p["thsad1"], thscd1=p["thscd1"], thscd2=p["thscd2"],
            )
            smin, smax = core.std.Minimum(matched), core.std.Maximum(matched)
            tmin = core.std.Expr([smin, bcomp, fcomp], "x y min z min")
            tmax = core.std.Expr([smax, bcomp, fcomp], "x y max z max")
            sharp_out = core.std.Expr([sharp, tmin, tmax], "x y max z min")
        else:
            smin, smax = core.std.Minimum(matched), core.std.Maximum(matched)
            sharp_out = core.std.Expr([sharp, smin, smax], "x y max z min")

    fin_super = core.mv.Super(
        sharp_out, pel=pel, sharp=2, levels=1, hpad=blksize, vpad=blksize, chroma=chroma,
    )
    degrain2 = _mv_degrain_tr(
        sharp_out, fin_super, vecs, p["tr2"], p["thsad2"], p["thscd1"], p["thscd2"], chroma=chroma,
    )
    out = _qtgmc_keep_only_bob_shimmer_fixes(degrain2, sharp_out, rep=p["rep2"])
    if fps_divisor == 2:
        out = out[::2]
    return core.std.SetFieldBased(out, 0)


def build_ivtc(work16, raw_clip, tff, preset=DEFAULT_PRESET, decimate=True, cthresh=9, mi=80):
    import vapoursynth as vs
    core = vs.core
    if (
        raw_clip.format.color_family == vs.YUV
        and raw_clip.format.bits_per_sample == 8
        and raw_clip.format.sample_type == vs.INTEGER
    ):
        proxy8 = raw_clip
    else:
        fmt8 = work16.format.replace(bits_per_sample=8, sample_type=vs.INTEGER)
        proxy8 = core.resize.Point(work16, format=fmt8.id)

    order = 1 if tff else 0
    matched16 = core.vivtc.VFM(
        proxy8, order=order, field=2, mode=1, mchroma=True,
        cthresh=cthresh, mi=mi, chroma=True, micmatch=1, clip2=work16,
    )
    qtgmc_fallback = build_qtgmc(work16, tff=tff, preset=preset, fps_divisor=2)
    combed_frames = set()

    def pick_frame(n, f):
        if f.props.get("_Combed", 0):
            combed_frames.add(n)
            return qtgmc_fallback
        return matched16

    post16 = core.std.SetFieldBased(core.std.FrameEval(matched16, pick_frame, prop_src=matched16), 0)
    out16 = core.vivtc.VDecimate(post16, cycle=5) if decimate else post16
    return core.std.SetFieldBased(out16, 0), combed_frames


def degrain_params(height, thsad):
    """Exact resolution-adaptive MDegrain2 parameters from mdegrain.py."""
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


def apply_mdegrain2(work16_420, thsad):
    """Apply 16-bit resolution-adaptive MDegrain2 directly to progressive YUV420P16 clip."""
    import vapoursynth as vs
    core = vs.core
    params = degrain_params(work16_420.height, thsad)
    pre = core.zsmooth.RemoveGrain(work16_420, mode=12)
    for _ in range(params["prefilter_passes"] - 1):
        pre = core.zsmooth.RemoveGrain(pre, mode=12)

    pad = params["blksize"]
    sup_search = core.mv.Super(pre, pel=params["pel"], sharp=2, rfilter=4, hpad=pad, vpad=pad)
    sup_render = core.mv.Super(work16_420, pel=params["pel"], sharp=2, hpad=pad, vpad=pad, levels=1)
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
        work16_420, sup_render, bv1, fv1, bv2, fv2,
        thsad=params["thsad"], thsadc=params["thsadc"], thscd1=400, thscd2=130,
    )
    return denoised, params


def find_backend(candidates):
    """First loaded (namespace, name, function) from (namespace, name) candidates, or None."""
    import vapoursynth as vs
    for namespace, name in candidates:
        function = getattr(getattr(vs.core, namespace, None), name, None)
        if function is not None:
            return namespace, name, function
    return None


def bm3d_params(height, bm3d):
    """Resolution-adaptive CPU BM3D parameters for a {"sigma", "radius"} request."""
    if height > HEIGHT_4K:
        block_step, bm_range = 8, 7
    elif height <= HEIGHT_SD:
        block_step, bm_range = 6, 9
    else:
        block_step, bm_range = 8, 9
    return {
        "sigma": bm3d["sigma"],
        "sigma_c": bm3d["sigma"] / 2,
        "radius": bm3d["radius"],
        "block_step": block_step,
        "bm_range": bm_range,
    }


def bm3d_label(params):
    kind = "temporal V-BM3D" if params["radius"] else "spatial only"
    return (
        f"sigma={params['sigma']:g}/{params['sigma_c']:g}, radius={params['radius']} ({kind}), "
        f"block_step={params['block_step']}, bm_range={params['bm_range']}"
    )


def apply_bm3d(work16, bm3d, track):
    """Two-stage CPU BM3D (basic, then Wiener final) on YUV420P16.

    Returns YUV420PS, so the deband stage or the final dither gets the undithered float result.
    """
    import vapoursynth as vs
    core = vs.core
    params = bm3d_params(work16.height, bm3d)
    backend = find_backend(BM3D_BACKENDS)
    if backend is None:
        raise RuntimeError("--bm3d needs the vszip plugin (or bm3dcpu on VapourSynth before R81)")
    namespace, name, denoise = backend
    params["backend"] = f"{namespace}.{name}"
    if is_hdr(track) and not bm3d["sigma_explicit"]:
        print(
            f"    - NOTE: HDR (PQ/HLG) source with the default BM3D sigma {params['sigma']:g}. "
            "If dark detail softens, use a lower --bm3d-sigma (1.5-2.0)."
        )
    if work16.height > HEIGHT_4K:
        frame_mib = work16.width * work16.height * 1.5 * 4 / 2**20
        print(
            f"    - NOTE: CPU BM3D above 1080p is slow and RAM-heavy: {frame_mib:.0f} MiB per float32 frame"
            + (f", {2 * (2 * params['radius'] + 1)}x that per temporal intermediate" if params["radius"] else "")
            + ". MDegrain2 is much faster."
        )
    work_s = core.resize.Point(work16, format=vs.YUV420PS)
    common = dict(
        sigma=[params["sigma"], params["sigma_c"], params["sigma_c"]],
        block_step=[params["block_step"]],
        bm_range=[params["bm_range"]],
        radius=params["radius"],
    )
    basic = denoise(work_s, **common)
    final = denoise(work_s, ref=basic, **common)
    return final, params


def deband_params(level, track):
    """Threshold for a --deband level (vszip 8-bit scale). PQ/HLG gets half the threshold."""
    hdr = is_hdr(track)
    thr = DEBAND_PRESETS[level]
    if hdr:
        thr /= 2
    return {"level": level, "thr": thr, "range": DEBAND_RANGE, "hdr": hdr}


def apply_deband(clip, level, track, color):
    """Grain-free deband on a PROGRESSIVE clip, before the 10-bit dither.

    vszip takes 16-bit int and float32 clips, GRAY included, and keeps the format.
    neo_f3kdb takes 16-bit YUV only, so float32 and GRAY clips are converted first (undithered).
    """
    import vapoursynth as vs
    core = vs.core
    params = deband_params(level, track)
    backend = find_backend(DEBAND_BACKENDS)
    if backend is None:
        raise RuntimeError("--deband needs the vszip plugin (or neo_f3kdb on VapourSynth before R81)")
    if params["hdr"]:
        print(
            f"    - NOTE: HDR (PQ/HLG) source: --deband {level} thresholds halved "
            f"({DEBAND_PRESETS[level]:g} -> {params['thr']:g}) to keep dark PQ/HLG gradients intact."
        )
    namespace, name, deband = backend
    keep_tv = zimg_range(color) != "full"
    thr = params["thr"]
    # grain stays 0: baked-in grain bloats the CRF 0 intermediate and fights
    # downstream film grain synthesis. The only dither is the final 10-bit one.
    if namespace == "vszip":
        out = deband(
            clip,
            range=params["range"],
            thr=[thr, thr, thr],
            grain=[0.0, 0.0],
            sample_mode=2,
            keep_tv_range=keep_tv,
        )
        params["label"] = f"{namespace}.{name} {clip.format.name}, thr={thr:g}"
    else:
        fmt = clip.format
        if fmt.color_family == vs.GRAY:
            print(f"    - Converting progressive {fmt.name} -> YUV420P16 (neo_f3kdb needs YUV)")
            rng = zimg_range(color)
            clip = core.resize.Spline36(
                clip, format=vs.YUV420P16, dither_type="none", range_in_s=rng, range_s=rng,
            )
        elif fmt.sample_type == vs.FLOAT:
            target = fmt.replace(bits_per_sample=16, sample_type=vs.INTEGER)
            clip = core.resize.Point(clip, format=target.id, dither_type="none")
        thr14 = round(thr * DEBAND_NEO_SCALE)
        out = deband(
            clip,
            range=params["range"],
            y=thr14, cb=thr14, cr=thr14,
            grainy=0, grainc=0,
            sample_mode=2,
            keep_tv_range=keep_tv,
            output_depth=16,
        )
        params["label"] = f"{namespace}.{name} {clip.format.name}, y/cb/cr={thr14}"
    params["label"] += f", range={params['range']}, grain=0"
    return out, params


def open_source_clip(path, bs_cache_dir, ffindex_path, source_pref, loaded_plugins, rff=True):
    import vapoursynth as vs
    core = vs.core
    if source_pref == "bestsource":
        if "bs" not in loaded_plugins:
            raise RuntimeError("BestSource requested (--source bestsource) but 'bs' plugin is not loaded")
        use_bs = True
    elif source_pref == "ffms2":
        if "ffms2" not in loaded_plugins:
            raise RuntimeError("ffms2 requested (--source ffms2) but 'ffms2' plugin is not loaded")
        use_bs = False
    else:
        if "bs" in loaded_plugins:
            use_bs = True
        elif "ffms2" in loaded_plugins:
            use_bs = False
        else:
            raise RuntimeError("neither 'bs' (bestsource) nor 'ffms2' VapourSynth plugin is loaded")

    if use_bs:
        clip = core.bs.VideoSource(
            str(path), rff=rff, cachepath=str(bs_cache_dir), showprogress=False,
        )
        return clip, f"bestsource (rff={rff})"
    clip = core.ffms2.Source(str(path), cachefile=str(ffindex_path))
    return clip, "ffms2"


# --- Encoding, remuxing, verification ---

def encode(out, tmp_video, plan, color, sar, label="Encode"):
    args = [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
        "-f", "yuv4mpegpipe", "-i", "-",
        "-map", "0:v:0",
    ]
    if sar:
        args += ["-vf", f"setsar={sar[0]}/{sar[1]}"]
    args += [*ffmpeg_codec_args(plan, color), "-fps_mode", "cfr"]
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

    kwargs = {"stdin": subprocess.PIPE, "stderr": subprocess.PIPE, "bufsize": 0}
    if sys.platform != "win32":
        kwargs["start_new_session"] = True
    proc = subprocess.Popen(args, **kwargs)
    progress = ProgressLine(label, out.num_frames)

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
            feeder.join(0.5)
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
    if res.returncode >= 2:
        raise RuntimeError(f"mkvmerge exited with code {res.returncode}")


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
        rows.append({
            "type": track["type"],
            "codec": track["codec"],
            "language": props.get("language"),
            "language_ietf": props.get("language_ietf"),
            "track_name": props.get("track_name"),
            "default_track": bool(props.get("default_track", False)),
            "forced_track": bool(props.get("forced_track", False)),
        })
    return rows


def tracks_match(src_id, out_id):
    """Compare non-video tracks, allowing mkvmerge to add BCP-47 language_ietf on legacy MKVs."""
    src_rows, out_rows = track_summary(src_id), track_summary(out_id)
    if len(src_rows) != len(out_rows):
        return False, f"track count {len(src_rows)} != {len(out_rows)}"
    for idx, (s, o) in enumerate(zip(src_rows, out_rows)):
        for key in ("type", "codec", "language", "track_name", "default_track", "forced_track"):
            if s[key] != o[key]:
                return False, f"track {idx} {key}: {s[key]!r} != {o[key]!r}"
        if s["language_ietf"] is not None and s["language_ietf"] != o["language_ietf"]:
            return False, f"track {idx} language_ietf: {s['language_ietf']!r} != {o['language_ietf']!r}"
    return True, "ok"


def container_duration(identify):
    return int(identify["container"]["properties"].get("duration", 0)) / 1e9


# --- Probe-only command (--probe) ---

def probe_single_file(file_path, opts, thsad, bm3d=None):
    print(f"Probing: {file_path}")
    media_info = mediainfo_json(file_path)
    track = video_track(media_info)
    if not track:
        raise RuntimeError("no video track in MediaInfo")

    probed, side = ffprobe_stream_info(file_path)
    src_id = run_json(["mkvmerge", "-J", safe_path_arg(file_path)])
    dur = container_duration(src_id)
    scan = track.get("ScanType") or "Progressive"
    fps_str = video_fps(track, file_path)
    fps_val = _fps_float(fps_str)
    sar = parse_sar(probed)
    codec_name = probed.get("codec_name") or track.get("Format") or "unknown"
    w = probed.get("width") or track.get("Width")
    h = int(probed.get("height") or video_height(track) or 0)

    print(
        f"  Stream:      {codec_name} {w}x{h} ({probed.get('pix_fmt', '?')}), "
        f"SAR={f'{sar[0]}:{sar[1]}' if sar else '1:1'}, DAR={probed.get('display_aspect_ratio', '?')}"
    )
    print(f"  Container:   ScanType={scan}, FPS={fps_str or '?'} ({fps_val or 0:.3f}), Duration={format_duration(dur)}")

    rep, tot, rff_ratio = (0, 0, 0.0)
    if "mpeg" in str(codec_name).lower():
        rep, tot, rff_ratio = probe_mpeg2_rff(file_path, dur)
        print(f"  MPEG-2 RFF:  {rep}/{tot} frames with repeat_pict>0 ({rff_ratio*100:.1f}%)")

    loaded = loaded_plugin_namespaces() or set()
    tmp_dir = None
    try:
        if loaded and ("bs" in loaded or "ffms2" in loaded) and "vivtc" in loaded:
            import tempfile
            tmp_dir = Path(tempfile.mkdtemp(prefix="prep-probe-"))
            vs_clip, src_used = open_source_clip(
                file_path, tmp_dir / "bscache", tmp_dir / "probe.ffindex", opts.source, loaded, rff=True,
            )
            tff, fo_src = detect_field_order(opts.field_order, track, probed, side, vs_clip=vs_clip)
            clip_fps = (vs_clip.fps_num / vs_clip.fps_den) if vs_clip.fps_den else fps_val
            mode, kind, reason, stats = probe_cadence_vivtc(vs_clip, tff, clip_fps, scan, rff_ratio)
            print(f"  Source:      {src_used} ({vs_clip.num_frames} frames @ {vs_clip.fps_num}/{vs_clip.fps_den})")
        else:
            tff, fo_src = detect_field_order(opts.field_order, track, probed, side, vs_clip=None)
            mode, kind, reason, stats = probe_cadence_ffmpeg(file_path, dur, tff, fps_val, scan, rff_ratio)
    finally:
        if tmp_dir is not None:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    fo_label = "TFF" if tff else "BFF"
    print(f"  Field order: {fo_label} ({fo_src})")
    print(
        f"  Cadence:     [{stats['method']}] active={stats['active_frames']}, "
        f"raw_combed={stats['raw_combed_rate']*100:.1f}%, "
        f"unmatched={stats.get('unmatched_combed_rate', stats['matched_combed_rate'])*100:.1f}%, "
        f"alt_matches={stats['alt_match_rate']*100:.1f}%, "
        f"phase5={stats.get('phase5_lock', 0.0)*100:.0f}%, "
        f"3:2_cycle={stats['cycle5_dup_rate']*100:.0f}%"
    )
    print(f"  Diagnosis:   {kind}")
    if mode == "none":
        deint_plan = "none (progressive; skip deinterlace)"
    elif mode == "ivtc":
        deint_plan = f"ivtc -> 23.976 CFR (lazy QTGMC[{opts.preset}] comb fallback)"
    elif mode == "fieldmatch":
        deint_plan = f"fieldmatch -> {fps_val or 0:.3f} CFR (lazy QTGMC[{opts.preset}] comb fallback)"
    else:
        rate_str = f"{fps_val or 0:.3f} single-rate" if opts.single_rate else f"{(fps_val or 0) * 2:.3f} double-rate"
        deint_plan = f"qtgmc[{opts.preset}] -> {rate_str} CFR"
    if bm3d:
        deg_plan = f"BM3D CPU ({bm3d_label(bm3d_params(h, bm3d))})"
    elif thsad > 0:
        deg = degrain_params(h, thsad)
        deg_plan = (
            f"MDegrain2 (pel={deg['pel']}, blk={deg['blksize']}/{deg['overlap']}, "
            f"thsad={deg['thsad']}/{deg['thsadc']}, prefilter={deg['prefilter_passes']}x)"
        )
    else:
        deg_plan = "off (--no-degrain)"
    plan_line = f"  Plan:        Stage 1: {deint_plan}  |  Stage 2: {deg_plan}"
    if opts.deband:
        db = deband_params(opts.deband, track)
        hdr_note = ", halved for HDR" if db["hdr"] else ""
        plan_line += f"  |  Stage 3: Deband {db['level']} (thr={db['thr']:g} on the 8-bit scale{hdr_note}, grain=0)"
    print(plan_line)
    print(f"  Reason:      {reason}")


# --- Per-file unified pipeline ---

def process_file(file_path, opts, thsad, threads, bm3d=None):
    import vapoursynth as vs

    tmp_video = file_path.with_name(f".{file_path.stem}{TMP_SUFFIX}")
    cfr_file = file_path.with_name(f".{file_path.stem}{CFR_TMP_SUFFIX}")
    bs_cache_dir = file_path.with_name(f".{file_path.stem}.prep-bscache")
    bs_cache_cfr_dir = file_path.with_name(f".{file_path.stem}.prep-cfr-bscache")
    ffindex = file_path.with_name(f".{file_path.stem}.prep-tmp.ffindex")
    ffindex_cfr = file_path.with_name(f".{file_path.stem}.prep-cfr.ffindex")
    muxed = file_path.with_name(f".{file_path.stem}.prep-mux.mkv")

    completed_dest = DIR_COMPLETED / file_path.name
    original_dest = DIR_ORIGINAL / file_path.name
    dests = (completed_dest, original_dest)
    temp_files = [tmp_video, cfr_file, ffindex, ffindex_cfr, muxed]
    temp_dirs = [bs_cache_dir, bs_cache_cfr_dir]

    try:
        print(f"Analyzing file: {os.path.relpath(file_path)}")
        for dest in dests:
            if dest.exists() or dest.is_symlink():
                raise FileExistsError(f"destination already exists: {dest}")

        media_info = mediainfo_json(file_path)
        track = video_track(media_info)
        if not track:
            raise RuntimeError("no video track in MediaInfo")

        scan = track.get("ScanType") or "Progressive"
        hdr_text = _hdr_text(track)
        if "dolby vision" in hdr_text or "dolbyvision" in hdr_text:
            print("    - WARNING: Dolby Vision RPU is not kept. Output is the HDR10/HLG base layer.")
        if "hdr10+" in hdr_text:
            print("    - WARNING: HDR10+ dynamic metadata is not kept. Static HDR10 metadata is copied.")

        plan = codec_plan(track)
        print(f"    - Encoder: {plan['label']}")

        is_vfr, target_cfr_fps = detect_vfr(media_info)
        probed, side = ffprobe_stream_info(file_path)
        src_id = run_json(["mkvmerge", "-J", safe_path_arg(file_path)])
        src_vtrack = mkv_video_track(src_id)
        color = resolve_color(
            src_vtrack.get("properties") or {}, probed, side, track, output_bits=plan["bit_depth"],
        )
        sar = parse_sar(probed)
        fps_str = video_fps(track, file_path)
        fps_val = _fps_float(fps_str)
        src_dur = container_duration(src_id)
        codec_name = probed.get("codec_name") or track.get("Format") or "unknown"

        print(
            f"    - Source: {codec_name} {probed.get('width', '?')}x{probed.get('height', '?')} "
            f"{probed.get('pix_fmt', '?')}, SAR={f'{sar[0]}:{sar[1]}' if sar else '1:1'}, "
            f"ScanType={scan}, FPS={fps_str or '?'}"
        )

        core = vs.core
        core.num_threads = threads
        if core.max_cache_size > MAX_VS_CACHE_MIB:
            core.max_cache_size = MAX_VS_CACHE_MIB

        loaded = loaded_plugin_namespaces() or set()
        chosen_mode = opts.mode
        raw_clip = None
        tff = True
        fo_label = "TFF"

        # Determine whether deinterlace/IVTC is needed
        if chosen_mode == "off":
            chosen_mode = "none"
            print("    - Deinterlace stage disabled (--mode off / --no-deinterlace).")
            if str(scan).lower() != "progressive":
                print(f"    - WARNING: ScanType is '{scan}', but deinterlace is disabled.")
        else:
            print("    - Indexing source (untouched raw fields)...")
            raw_clip, src_desc = open_source_clip(
                file_path, bs_cache_dir, ffindex, opts.source, loaded, rff=True,
            )
            print(
                f"    - Source clip ({src_desc}): {raw_clip.width}x{raw_clip.height} "
                f"{raw_clip.format.name}, {raw_clip.fps_num}/{raw_clip.fps_den} fps, {raw_clip.num_frames} frames"
            )
            tff, fo_src = detect_field_order(opts.field_order, track, probed, side, vs_clip=raw_clip)
            fo_label = "TFF" if tff else "BFF"
            print(f"    - Field order: {fo_label} ({fo_src})")

            if chosen_mode == "auto":
                rff_ratio = 0.0
                if "mpeg" in str(codec_name).lower():
                    rep, tot, rff_ratio = probe_mpeg2_rff(file_path, src_dur)
                    print(f"    - MPEG-2 RFF probe: {rep}/{tot} frames with repeat_pict>0 ({rff_ratio*100:.1f}%)")
                clip_fps = (raw_clip.fps_num / raw_clip.fps_den) if raw_clip.fps_den else fps_val
                chosen_mode, kind, reason, stats = probe_cadence_vivtc(
                    raw_clip, tff, clip_fps, scan, rff_ratio,
                )
                print(
                    f"    - Cadence probe: active={stats['active_frames']}, "
                    f"raw_combed={stats['raw_combed_rate']*100:.1f}%, "
                    f"unmatched={stats.get('unmatched_combed_rate', stats['matched_combed_rate'])*100:.1f}%, "
                    f"alt_matches={stats['alt_match_rate']*100:.1f}%, "
                    f"phase5={stats.get('phase5_lock', 0.0)*100:.0f}%, "
                    f"3:2_cycle={stats['cycle5_dup_rate']*100:.0f}%"
                )
                print(f"    - Auto decision: {chosen_mode} ({kind}) — {reason}")

        # Nothing to do if already progressive and neither denoise nor deband is on
        denoise_active = bool(bm3d) or thsad > 0
        if chosen_mode == "none" and not denoise_active and not opts.deband:
            print("    - Source is already progressive and degrain is disabled; skipping.")
            DIR_SKIPPED.mkdir(exist_ok=True, parents=True)
            skip_dest = DIR_SKIPPED / file_path.name
            safe_move(file_path, skip_dest)
            print(f"    - Moved untouched source to {skip_dest}")
            return "skipped"

        combed_frames = None
        cfr_converted = False
        active_src_path = file_path

        # --- Stage 1: Deinterlace / IVTC (16-bit) OR Progressive CFR prep ---
        if chosen_mode == "none":
            # Progressive path: check packet-CFR / VFR just like mdegrain.py
            active_src_path, cfr_converted = prepare_cfr_progressive(
                file_path, cfr_file, track, is_vfr, target_cfr_fps, plan, color,
            )
            if cfr_converted or raw_clip is None:
                raw_clip, src_desc = open_source_clip(
                    active_src_path,
                    bs_cache_cfr_dir if cfr_converted else bs_cache_dir,
                    ffindex_cfr if cfr_converted else ffindex,
                    opts.source,
                    loaded,
                    rff=False,
                )
                print(
                    f"    - Progressive clip ({src_desc}): {raw_clip.width}x{raw_clip.height} "
                    f"{raw_clip.format.name}, {raw_clip.fps_num}/{raw_clip.fps_den} fps, {raw_clip.num_frames} frames"
                )
            prog16 = _conform_progressive_yuv420p16(raw_clip, track, color)
        else:
            work16 = _promote_16bit_preserve_subsampling(raw_clip, track, color)
            if chosen_mode == "ivtc":
                print(
                    f"    - Stage 1 (IVTC): 16-bit vivtc.VFM + lazy QTGMC[{opts.preset}] fallback "
                    f"+ vivtc.VDecimate ({fo_label}, cthresh={opts.cthresh}, mi={opts.mi})"
                )
                prog16, combed_frames = build_ivtc(
                    work16, raw_clip, tff=tff, preset=opts.preset, decimate=True,
                    cthresh=opts.cthresh, mi=opts.mi,
                )
            elif chosen_mode == "fieldmatch":
                print(
                    f"    - Stage 1 (FieldMatch): 16-bit vivtc.VFM + lazy QTGMC[{opts.preset}] fallback "
                    f"({fo_label}, cthresh={opts.cthresh}, mi={opts.mi})"
                )
                prog16, combed_frames = build_ivtc(
                    work16, raw_clip, tff=tff, preset=opts.preset, decimate=False,
                    cthresh=opts.cthresh, mi=opts.mi,
                )
            elif chosen_mode == "qtgmc":
                fps_div = 2 if opts.single_rate else 1
                rate_desc = "single-rate (FPSDivisor=2)" if fps_div == 2 else "double-rate bob (FPSDivisor=1)"
                p = QTGMC_PRESETS[opts.preset]
                print(
                    f"    - Stage 1 (QTGMC): 16-bit preset={opts.preset} ({p['edi_mode']}, "
                    f"SourceMatch={p['source_match']}, Lossless={p['lossless']}, TR2={p['tr2']}, {rate_desc}, {fo_label})"
                )
                prog16 = build_qtgmc(work16, tff=tff, preset=opts.preset, fps_divisor=fps_div)
            else:
                raise RuntimeError(f"unsupported mode: {chosen_mode}")

        # --- Stage 2: MDegrain2 (16-bit) or BM3D (float32) in the SAME VapourSynth graph ---
        if bm3d:
            prog16_420 = _conform_progressive_yuv420p16(prog16, track, color)
            progressive, deg = apply_bm3d(prog16_420, bm3d, track)
            print(
                f"    - Stage 2 (BM3D CPU): {deg['backend']} YUV420P16 -> YUV420PS, {bm3d_label(deg)} "
                "(no intermediate encode/dither)"
            )
        elif thsad > 0:
            prog16_420 = _conform_progressive_yuv420p16(prog16, track, color)
            progressive, deg = apply_mdegrain2(prog16_420, thsad)
            print(
                f"    - Stage 2 (MDegrain2): 16-bit YUV420P16, pel={deg['pel']}, "
                f"blksize={deg['blksize']}/{deg['overlap']}, thsad={deg['thsad']}/{deg['thsadc']}, "
                f"prefilter={deg['prefilter_passes']}x (no intermediate encode/dither)"
            )
        else:
            progressive = prog16
            print("    - Stage 2 (MDegrain2): skipped (--no-degrain)")

        # --- Stage 3: optional deband (16-bit, or float32 after BM3D), always on progressive frames ---
        if opts.deband:
            progressive, db = apply_deband(progressive, opts.deband, track, color)
            print(f"    - Stage 3 (Deband {db['level']}): {db['label']}")

        out = _finalize_yuv420p10(progressive, color)
        stages = []
        if chosen_mode != "none":
            stages.append(chosen_mode)
        if bm3d:
            stages.append(f"bm3d({bm3d['sigma']:g})")
        elif thsad > 0:
            stages.append(f"mdegrain2({thsad})")
        if opts.deband:
            stages.append(f"deband({opts.deband})")
        pipe_label = " + ".join(stages)
        print(
            f"    - Output clip ({pipe_label}): {out.width}x{out.height} -> {plan['pix_fmt']}, "
            f"{out.fps_num}/{out.fps_den} fps ({out.fps_num / out.fps_den:.3f}), "
            f"{out.num_frames} frames, Progressive, threads={threads}"
        )

        print("    - Encoding progressive intermediate...")
        elapsed = encode(out, tmp_video, plan, color, sar, label=f"Prep ({pipe_label})")
        print(
            f"    - Speed: {out.num_frames / elapsed:.1f} fps "
            f"({out.num_frames} frames in {format_duration(elapsed)})"
        )
        if combed_frames is not None:
            n_combed = len(combed_frames)
            pct_combed = (100.0 * n_combed / raw_clip.num_frames) if raw_clip.num_frames else 0.0
            print(
                f"    - VFM fallback stats: {n_combed}/{raw_clip.num_frames} frames "
                f"({pct_combed:.2f}%) fell back to QTGMC[{opts.preset}]"
            )

        print("Remuxing with mkvmerge...")
        remux(muxed, tmp_video, file_path, src_vtrack, color)

        print("Checking output...")
        out_id = run_json(["mkvmerge", "-J", safe_path_arg(muxed)])
        out_frames = count_video_packets(muxed)
        print(f"    - Frames: VapourSynth {out.num_frames}, output {out_frames}")
        if out_frames != out.num_frames:
            raise RuntimeError(f"frame count mismatch (expected {out.num_frames}, got {out_frames})")
        if chosen_mode == "none":
            src_pkts = count_video_packets(active_src_path)
            if out_frames != src_pkts:
                raise RuntimeError(f"frame count mismatch against progressive source ({out_frames} != {src_pkts})")

        out_dur = container_duration(out_id)
        frame_dur = out.fps_den / out.fps_num if out.fps_num else 0.04
        print(f"    - Duration: source {src_dur:.3f} s, output {out_dur:.3f} s")
        if abs(src_dur - out_dur) > max(frame_dur * 4, 0.20):
            raise RuntimeError("duration mismatch")

        t_ok, t_why = tracks_match(src_id, out_id)
        if not t_ok:
            raise RuntimeError(f"non-video track list differs from source ({t_why})")
        if bool(src_id.get("chapters")) != bool(out_id.get("chapters")):
            raise RuntimeError("chapters differ from source")

        out_mi = mediainfo_json(muxed)
        out_vtrack = video_track(out_mi)
        out_scan = (out_vtrack or {}).get("ScanType") or "Progressive"
        if str(out_scan).strip().lower() != "progressive":
            raise RuntimeError(f"output ScanType is '{out_scan}', expected Progressive")

        out_fmt = ffprobe_pix_fmt(muxed)
        if out_fmt not in XAV_PIX_FMTS or out_fmt != plan["pix_fmt"]:
            raise RuntimeError(f"output pix_fmt {out_fmt or 'unknown'} != planned {plan['pix_fmt']}")
        if prep_is_vfr(muxed):
            raise RuntimeError("output is VFR")
        cfr_ok, cfr_why, _nominal = probe_true_cfr(muxed, out_vtrack)
        if cfr_ok:
            print(f"    - Output packet CFR probe: PASS ({cfr_why})")
        elif "too few" in cfr_why:
            print(f"    - Output packet CFR probe skipped ({cfr_why}). MediaInfo is not VFR.")
        else:
            raise RuntimeError(f"output is not packet-CFR ({cfr_why})")
        print(f"    - OK: Progressive, {out_fmt}, CFR, duration, audio/subtitle tracks and chapters match.")

        print("Moving files to final destinations...")
        for dest in dests:
            if dest.exists() or dest.is_symlink():
                raise FileExistsError(f"destination already exists: {dest}")
        safe_move(muxed, completed_dest)
        safe_move(file_path, original_dest)
        return "completed"
    finally:
        for temp in temp_files:
            if temp != file_path and temp.exists():
                print(f"    Deleting: {temp}")
                temp.unlink(missing_ok=True)
        for temp_dir in temp_dirs:
            if temp_dir.exists():
                print(f"    Deleting: {temp_dir}/")
                shutil.rmtree(temp_dir, ignore_errors=True)


# --- Environment checks (--check) ---

def loaded_plugin_namespaces():
    try:
        import vapoursynth as vs
    except ImportError:
        return None
    return {plugin.namespace for plugin in vs.core.plugins()}


def required_plugins_for(mode, preset, deband=None, bm3d=None, thsad=DEFAULT_THSAD):
    # mvtools and zsmooth serve QTGMC and MDegrain2. Without both (--mode off with
    # --bm3d or --no-degrain) neither plugin is used.
    uses_mdegrain = not bm3d and thsad > 0
    req = list(BASE_PLUGINS) if mode != "off" or uses_mdegrain else []
    if mode != "off":
        req.append(ZNEDI3_PLUGIN)
        if QTGMC_PRESETS[preset]["edi_mode"] == "eedi3+nnedi3":
            req.append(EEDI3_PLUGIN)
        if mode in ("auto", "ivtc", "fieldmatch"):
            req.append(VIVTC_PLUGIN)
    if deband or bm3d:
        req.append(VSZIP_PLUGIN)
    return req


def missing_plugins(required, loaded, deband, bm3d):
    """Entries of `required` that cannot run. A loaded neo_f3kdb or bm3dcpu stands in for vszip."""
    if loaded is None:
        return list(required)
    unmet = False
    if deband and find_backend(DEBAND_BACKENDS) is None:
        unmet = True
    if bm3d and find_backend(BM3D_BACKENDS) is None:
        unmet = True
    return [item for item in required if (unmet if item == VSZIP_PLUGIN else item[0] not in loaded)]


def vszip_setup_lines(loaded):
    """Notes for --deband and --bm3d, whose primary plugin is vszip."""
    lines = []
    if loaded and VSZIP_PLUGIN[0] in loaded:
        lines.append("vszip is loaded, but this version lacks a needed filter. Update it to 24.0.0 or later.")
    lines.append("With a pip-installed VapourSynth: pip install vapoursynth-vszip")
    lines.append("Arch ships VapourSynth R81, which only loads API 4 plugins. vszip is API 4.")
    lines.append("neo_f3kdb (--deband) and bm3dcpu (--bm3d) also work, but are API 3: VapourSynth before R81 only.")
    return lines


def plugin_setup_lines(missing, need_source, loaded=None, path_file=PLUGIN_PATH_FILE):
    lines = ["Required VapourSynth plugin(s) not loaded:"]
    pkgs = []
    if need_source:
        lines.append("  bs/ffms2  package: vapoursynth-plugin-bestsource (or ffms2)")
        pkgs.append("vapoursynth-plugin-bestsource")
    for namespace, package, desc in missing:
        lines.append(f"  {namespace:9} package: {package}  — {desc}")
        pkgs.append(package)
    if pkgs:
        regular_pkgs = [p for p in pkgs if p != "vapoursynth-plugin-eedi3m-git"]
        lines.append("")
        lines.append("Install on Arch Linux:")
        if regular_pkgs:
            lines.append(f"  paru -S {' '.join(regular_pkgs)}")
        if "vapoursynth-plugin-eedi3m-git" in pkgs:
            lines.append("  # GCC 16+ needs -include cfloat for eedi3m (upstream missing <cfloat>):")
            lines.append("  paru -G vapoursynth-plugin-eedi3m-git")
            lines.append('  cd vapoursynth-plugin-eedi3m-git && makepkg -si --cleanbuild "CXXFLAGS+= -include cfloat"')
    if VSZIP_PLUGIN in missing:
        lines.append("")
        lines.extend(vszip_setup_lines(loaded))
        if pkgs == [VSZIP_PLUGIN[1]]:
            return lines  # vszip installs into VapourSynth's own plugin folder, no path needed
    if not path_file.is_file():
        lines.append("")
        lines.append("VapourSynth is not looking in /usr/lib/vapoursynth (where AUR plugins & ffms2 install).")
        lines.append("Add the plugin path, then log out and back in, or reboot:")
        lines.append(f"  {PLUGIN_PATH_LINE}")
    elif not os.environ.get("VAPOURSYNTH_EXTRA_PLUGIN_PATH"):
        lines.append("")
        lines.append(f"{path_file} exists, but this session does not have VAPOURSYNTH_EXTRA_PLUGIN_PATH.")
        lines.append(f"Run: source {path_file}  (or open a new login shell)")
    return lines


def check_environment(mode, preset, source_pref, report_only=False, deband=None, bm3d=None, thsad=DEFAULT_THSAD):
    tool_missing = [tool for tool in REQUIRED_TOOLS if shutil.which(tool) is None]
    handbrake = shutil.which("HandBrakeCLI") is not None
    loaded = loaded_plugin_namespaces()
    req = required_plugins_for(mode, preset, deband, bm3d, thsad)

    if loaded is None:
        need_source = True
    else:
        if source_pref == "bestsource":
            need_source = "bs" not in loaded
        elif source_pref == "ffms2":
            need_source = "ffms2" not in loaded
        else:
            need_source = ("bs" not in loaded) and ("ffms2" not in loaded)
    plugin_missing = missing_plugins(req, loaded, deband, bm3d)

    if not report_only:
        if tool_missing:
            sys.exit(f"Required tool(s) not found in PATH: {', '.join(tool_missing)}")
        if loaded is None:
            sys.exit("Required Python package 'vapoursynth' is not installed.")
        if need_source or plugin_missing:
            for line in plugin_setup_lines(plugin_missing, need_source, loaded):
                print(line)
            sys.exit(1)
        return

    print(f"Check (no encode; mode={mode}, preset={preset}, source={source_pref})")
    for tool in REQUIRED_TOOLS:
        state = "MISSING" if tool in tool_missing else "OK"
        print(f"  {state:7} {tool}")
    hb_state = "OK" if handbrake else "opt"
    print(f"  {hb_state:7} HandBrakeCLI (optional; used for progressive VFR -> CFR, ffmpeg is fallback)")
    if loaded is None:
        print("  MISSING vapoursynth (Python package)")
    else:
        print("  OK      vapoursynth (Python package)")

    print("Source plugins (need at least one; bestsource preferred):")
    for ns, pkg, desc in SOURCE_PLUGINS:
        state = "OK" if (loaded is not None and ns in loaded) else "MISSING"
        print(f"  {state:7} {ns:9} ({pkg}) — {desc}")

    print("Processing plugins:")
    all_check = list(BASE_PLUGINS) + [ZNEDI3_PLUGIN, EEDI3_PLUGIN, VIVTC_PLUGIN, VSZIP_PLUGIN]
    missing_ns = {ns for ns, _, _ in plugin_missing}
    for ns, pkg, desc in all_check:
        present = loaded is not None and ns in loaded
        state = "MISSING" if ns in missing_ns else ("OK" if present else "opt")
        print(f"  {state:7} {ns:9} ({pkg}) — {desc}")
    for ns, flag in LEGACY_PLUGINS:
        if loaded is not None and ns in loaded:
            print(f"  OK      {ns:9} — legacy fallback for {flag}")

    misc_present = loaded is not None and "misc" in loaded
    misc_state = "OK" if misc_present else "opt"
    misc_note = (
        "scenechange in QTGMC TR0"
        if misc_present
        else "optional, NOT installed (improves QTGMC TR0 at scene cuts)"
    )
    print(f"  {misc_state:7} {'misc':9} (vapoursynth-plugin-misc-git) — {misc_note}")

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

    failed = bool(tool_missing or loaded is None or need_source or plugin_missing)
    if loaded is None:
        print("Required Python package 'vapoursynth' is not installed.")
    elif need_source or plugin_missing:
        print("")
        for line in plugin_setup_lines(plugin_missing, need_source, loaded):
            print(line)
    if tool_missing:
        print(f"Missing required tools: {', '.join(tool_missing)}")
    if failed:
        sys.exit(1)
    print("All required tools and plugins are available.")


def main(opts, thsad, bm3d=None):
    signal.signal(signal.SIGINT, on_sigint)
    plan = cpu_plan(opts.reserve_threads)
    threads = apply_cpu_plan(plan)

    check_environment(opts.mode, opts.preset, opts.source, deband=opts.deband, bm3d=bm3d, thsad=thsad)

    current_dir = Path(".")
    if not list_source_mkvs(current_dir):
        print("No MKV files found to process. Exiting.")
        return
    for folder in (DIR_COMPLETED, DIR_ORIGINAL, DIR_CONV_LOGS, DIR_FAILED):
        folder.mkdir(exist_ok=True, parents=True)

    rate_info = "single-rate" if opts.single_rate else "double-rate"
    if bm3d:
        deg_info = f"bm3d(sigma={bm3d['sigma']:g}, radius={bm3d['radius']})"
    else:
        deg_info = f"thsad={thsad}" if thsad > 0 else "off"
    if opts.deband:
        deg_info += f", deband={opts.deband}"
    print(
        f"deint_degrain: mode={opts.mode}, preset={opts.preset} ({rate_info}), degrain={deg_info}, "
        f"field-order={opts.field_order}, CPU affinity {affinity_log_line(plan)} ({threads} threads)"
    )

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
        outcome = "completed"
        with open(log_file_path, "w", encoding="utf-8", buffering=1) as log:
            sys.stdout = Tee(log, console_out)
            sys.stderr = Tee(log, console_err)
            try:
                print(f"STARTING LOG FOR: {file_path.name}")
                print(f"Processing started at: {started}")
                print("----")
                outcome = process_file(file_path, opts, thsad, threads, bm3d=bm3d)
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
            console_out.write(
                f"File: {file_path.name} ({outcome})\nLog: {log_file_path}\nRuntime: {runtime}\n"
            )

    if any_failed:
        sys.exit(1)


def build_arg_parser():
    parser = argparse.ArgumentParser(
        prog=Path(sys.argv[0]).name or "deint_degrain.py",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description="""\
Unified 16-bit VapourSynth prep: automatic deinterlacing / IVTC followed by
resolution-adaptive MDegrain2 denoising in ONE single 16-bit pass (no double
encode and no intermediate dithering). Output is progressive CFR yuv420p10le
ready for xav_automation.py.

Stage 1 — Deinterlace / IVTC (--mode):
  auto (default)  Inspects scan type, MPEG-2 RFF flags, and field cadence:
                    - NTSC 3:2 telecine ("fake interlaced" DVDs) -> IVTC (23.976p)
                    - PAL 2:2 phase-shifted / 25p-in-25i         -> fieldmatch (25p)
                    - True interlaced (480i/576i/1080i)          -> QTGMC (59.94p/50p)
                    - Already progressive                        -> skip Stage 1,
                      check VFR->CFR (HandBrakeCLI/ffmpeg), then run MDegrain2
  ivtc            Force 16-bit lossless vivtc.VFM + lazy QTGMC fallback + VDecimate
  fieldmatch      Force 16-bit lossless vivtc.VFM + lazy QTGMC fallback (no decimate)
  qtgmc           Force full 16-bit QTGMC (double-rate by default; --single-rate for 1x)
  off             Skip Stage 1 completely (same as --no-deinterlace; MDegrain2 only)

Stage 2 — 16-bit MDegrain2 (in the same VapourSynth graph):
  default         thsad 250 (thsadc = 125)
  --low           thsad 150 (lighter denoise, preserves more grain/detail)
  --high          thsad 350 (stronger denoise)
  --thsad N       custom strength (thsadc = N // 2)
  --bm3d          CPU BM3D instead of MDegrain2 (much slower; --bm3d-sigma F,
                  --bm3d-radius N; needs the optional vszip plugin)
  --no-degrain    skip Stage 2 (deinterlace/IVTC only)

Stage 3 — optional deband, after denoise and before the final dither:
  --deband LEVEL  low, medium, or high (default: off; no grain added; thresholds
                  halved for HDR; needs the optional vszip plugin)

vszip is the AUR package vapoursynth-plugin-vszip. On VapourSynth before R81,
bm3dcpu (--bm3d) and neo_f3kdb (--deband) are accepted instead.

Folders (created in the current folder):
  completed/   finished progressive, degrained CFR yuv420p10le MKVs
  original/    untouched sources
  skipped/     files skipped when already progressive AND --no-degrain (without --deband)
  failed/      sources that failed
  conv_logs/   one log per file""",
        epilog="""\
examples:
  %(prog)s --check
  %(prog)s --probe "/path/to/episode.mkv"
  %(prog)s                              # auto IVTC/QTGMC (very-slow) + MDegrain2 (thsad 250)
  %(prog)s --low                        # auto IVTC/QTGMC + lighter MDegrain2 (thsad 150)
  %(prog)s --high                       # auto IVTC/QTGMC + stronger MDegrain2 (thsad 350)
  %(prog)s --mode ivtc --thsad 200      # force 23.976p IVTC + custom MDegrain2
  %(prog)s --mode qtgmc --preset placebo --low
  %(prog)s --no-deinterlace --low       # progressive-only MDegrain2
  %(prog)s --no-degrain                 # deinterlace/IVTC only
  %(prog)s --low --deband low           # lighter MDegrain2 + light deband
  %(prog)s --bm3d-sigma 2 --deband medium  # CPU BM3D + medium deband""",
    )
    parser.add_argument("--mode", choices=VALID_MODES, default=DEFAULT_MODE,
                        help=f"Deinterlace/IVTC mode (default: {DEFAULT_MODE}).")
    parser.add_argument("--no-deinterlace", action="store_true",
                        help="Shortcut for --mode off (skip deinterlace/IVTC; run MDegrain2 only).")
    parser.add_argument("--preset", choices=VALID_PRESETS, default=DEFAULT_PRESET,
                        help=f"QTGMC preset, also used for IVTC _Combed fallback (default: {DEFAULT_PRESET}).")
    parser.add_argument("--single-rate", action="store_true",
                        help="For QTGMC mode: output same-rate (29.97p/25p) instead of double-rate bob (59.94p/50p).")
    parser.add_argument("--field-order", choices=VALID_FIELD_ORDERS, default=DEFAULT_FIELD_ORDER,
                        help=f"Override field order detection (default: {DEFAULT_FIELD_ORDER}).")
    parser.add_argument("--tff", action="store_true", help="Shortcut for --field-order tff.")
    parser.add_argument("--bff", action="store_true", help="Shortcut for --field-order bff.")
    parser.add_argument("--source", choices=VALID_SOURCES, default=DEFAULT_SOURCE,
                        help=f"VapourSynth source plugin: bestsource (preferred) or ffms2 (default: {DEFAULT_SOURCE}).")
    parser.add_argument("--cthresh", type=int, default=9, metavar="N",
                        help="vivtc.VFM combing detection threshold (default: 9).")
    parser.add_argument("--mi", type=int, default=80, metavar="N",
                        help="vivtc.VFM combed pixel block threshold (default: 80).")

    parser.add_argument("--thsad", type=int, default=None, metavar="N",
                        help=f"MDegrain2 luma thsad strength; thsadc is half (default: {DEFAULT_THSAD}).")
    parser.add_argument("--low", action="store_true", help=f"Light denoise (--thsad {THSAD_LOW}).")
    parser.add_argument("--high", action="store_true", help=f"Strong denoise (--thsad {THSAD_HIGH}).")
    parser.add_argument("--no-degrain", action="store_true", help="Skip MDegrain2 (deinterlace/IVTC only).")
    parser.add_argument("--bm3d", action="store_true",
                        help=(f"Denoise with CPU BM3D instead of MDegrain2 (sigma {DEFAULT_BM3D_SIGMA:g}, chroma half; "
                              "much slower, needs the optional vszip plugin)."))
    parser.add_argument("--bm3d-sigma", type=float, default=None, metavar="F",
                        help=f"BM3D luma sigma, {BM3D_SIGMA_MIN:g}-{BM3D_SIGMA_MAX:g}; chroma is half. Implies --bm3d.")
    parser.add_argument("--bm3d-radius", type=int, default=None, metavar="N",
                        help=(f"BM3D temporal radius, 0-{BM3D_RADIUS_MAX}; 0 is spatial only "
                              f"(default: {DEFAULT_BM3D_RADIUS})."))
    parser.add_argument("--deband", choices=tuple(DEBAND_PRESETS), default=None,
                        help=("Grain-free deband before the final 10-bit dither "
                              "(default: off; needs the optional vszip plugin)."))

    parser.add_argument("--reserve-threads", type=int, default=RESERVED_THREADS, metavar="N",
                        help=f"Logical CPUs at the high end to leave free (default: {RESERVED_THREADS}).")
    parser.add_argument("--probe", nargs="*", metavar="MKV",
                        help="Analyze MKV file(s) and print the planned deinterlace, denoise, and deband stages without encoding.")
    parser.add_argument("--check", action="store_true",
                        help="Show CPU plan and check required programs and VapourSynth plugins, then exit.")
    return parser


def resolve_bm3d(parser, args):
    """Turn the --bm3d* flags into a request dict, or None when BM3D is off."""
    enabled = args.bm3d or args.bm3d_sigma is not None
    if args.bm3d_radius is not None:
        if not enabled:
            parser.error("--bm3d-radius needs --bm3d or --bm3d-sigma")
        if not 0 <= args.bm3d_radius <= BM3D_RADIUS_MAX:
            parser.error(f"--bm3d-radius must be 0..{BM3D_RADIUS_MAX}")
    if args.bm3d_sigma is not None and not BM3D_SIGMA_MIN <= args.bm3d_sigma <= BM3D_SIGMA_MAX:
        parser.error(f"--bm3d-sigma must be {BM3D_SIGMA_MIN:g}..{BM3D_SIGMA_MAX:g}")
    if not enabled:
        return None
    return {
        "sigma": DEFAULT_BM3D_SIGMA if args.bm3d_sigma is None else args.bm3d_sigma,
        "radius": DEFAULT_BM3D_RADIUS if args.bm3d_radius is None else args.bm3d_radius,
        "sigma_explicit": args.bm3d_sigma is not None,
    }


if __name__ == "__main__":
    parser = build_arg_parser()
    args = parser.parse_args()

    if args.reserve_threads < 0:
        parser.error("--reserve-threads must be >= 0")
    if args.tff and args.bff:
        parser.error("--tff and --bff cannot be combined")
    if args.tff:
        if args.field_order == "bff":
            parser.error("--tff conflicts with --field-order bff")
        args.field_order = "tff"
    elif args.bff:
        if args.field_order == "tff":
            parser.error("--bff conflicts with --field-order tff")
        args.field_order = "bff"
    if args.no_deinterlace:
        if args.mode not in ("auto", "off"):
            parser.error("--no-deinterlace conflicts with --mode " + args.mode)
        args.mode = "off"
    if args.cthresh < 0 or args.mi < 0:
        parser.error("--cthresh and --mi must be >= 0")

    bm3d = resolve_bm3d(parser, args)
    chosen_deg = []
    if args.low:
        chosen_deg.append("--low")
    if args.high:
        chosen_deg.append("--high")
    if args.thsad is not None:
        chosen_deg.append("--thsad")
    if args.no_degrain:
        chosen_deg.append("--no-degrain")
    if bm3d:
        chosen_deg.append("--bm3d" if args.bm3d else "--bm3d-sigma")
    if len(chosen_deg) > 1:
        print(
            "Warning: " + " and ".join(chosen_deg) + " cannot be combined. Nothing was done.\n"
            "Use at most one of: --low, --high, --thsad N, --bm3d/--bm3d-sigma, or --no-degrain."
        )
        sys.exit(0)
    if args.no_degrain or bm3d:
        thsad = 0
    elif args.low:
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
        check_environment(
            args.mode, args.preset, args.source, report_only=True, deband=args.deband, bm3d=bm3d, thsad=thsad,
        )
        sys.exit(0)

    if args.probe is not None:
        tool_missing = [t for t in REQUIRED_TOOLS if shutil.which(t) is None]
        if tool_missing:
            sys.exit(f"Required tool(s) not found in PATH: {', '.join(tool_missing)}")
        targets = [Path(p) for p in args.probe] if args.probe else list_source_mkvs(Path("."))
        if not targets:
            print("No MKV files found to probe.")
            sys.exit(0)
        for idx, target in enumerate(targets):
            if idx:
                print("-" * 72)
            if not target.is_file():
                print(f"ERROR: file not found: {target}", file=sys.stderr)
                sys.exit(1)
            probe_single_file(target, args, thsad, bm3d=bm3d)
        sys.exit(0)

    main(args, thsad, bm3d=bm3d)
