#!/usr/bin/env python3

# Note: This script is configured to use a custom version of SVT-AV1
# called "SVT-AV1-Essential" from https://github.com/nekotrix/SVT-AV1-Essential
#
# Batch encode: av1an is VIDEO ONLY. Audio, subs, attachments, mux: this script.
# Auto-detects SDR vs HDR and 1080p vs 4K.
# 1080p SDR: HandBrake x264 all-intra intermediate, then VapourSynth BT.709.
# 4K or HDR CFR: mkvmerge video-only remux (no re-encode; keeps HDR/DoVi track metadata).
# VFR 4K/HDR (rare): HandBrake x265_10bit CFR fallback.
# ffmpeg is only a fallback if HandBrake produces an empty 1080p SDR file.
# ≤1080p SDR: --preset 1. Above 1080p or HDR: --preset 2.
# --crf 30 always (overrides Essential --quality medium, which would be CRF 35 above 1080p).
# --film-grain -1 --fgs-seed -1 by default (Essential automatic non-denoising grain analysis;
# use --grain 0 to disable; requires v4.3.1-Essential-fast / 2a341eb3+).
# Resolution-aware parallelism (reserving the last 2 logical CPUs by default):
# ≤1080p: --lp 2, allowed//2 workers, --set-thread-affinity 2 (15 workers on 32T).
# >1080p: --lp 4, allowed//5 workers, --set-thread-affinity 5 (6 workers on 32T).
# Audio: AAC/Opus remux by default unless downmix or filtering is requested.
# With --no-downmix (or a *nodownmix.mkv tag), remux layouts that Opus cannot represent.
# Opus processing: optional --audio-restore → stereo downmix (nightmode by default)
# or surround channel mapping → optional mono/stereo --audio-drc → 48 kHz resampling.
# Pass 1 measures EBU R128 I/TP/LRA (mono as dual-mono). Pass 2 applies linear gain,
# lowering the target as needed for -1.5 dBTP. Only --audio-drc enables a limiter.
# Default I: -23 LUFS without downmix (--no-downmix / nodownmix tag), -18 for nightmode/balanced,
# -20 for standard/lfe (--norm-i overrides, --no-norm skips)
# → 24-bit FLAC pipe → opusenc (~64 kbps per
# full-range channel, Lavf/Lavc tags stripped, RFC 7845 OpusHead Input Sample Rate restored)
# → post-encode verification (default on, --no-verify to skip): every encoded Opus track is
# re-measured (ebur128 I/TP/LRA + duration) with clipping, true-peak overshoot, loudness-drift,
# silence/corruption and duration-mismatch warnings in the log and the per-file/batch summaries.
# Final mkvmerge: av1an video + processed/remuxed audio + source subs/chapters.
# Font attachments: only those referenced by remaining ASS/SSA (skip with --nofontsclean / -nfc).
# Matching ignores case, spaces, hyphens, and underscores, and one leading @. Every face
# in a .ttf/.otf/.ttc is checked, including variable-font instances. A font that cannot
# be read is kept. Byte-identical font attachments are kept once. Kept attachments are
# copied straight from the source by ID (names, MIME types, descriptions, and UIDs stay).
# Encode log lines FONT_CLEAN kept/dropped/missing use the font's full name, not the attachment filename.
# Non-font attachments are always kept.

import argparse
import codecs
import hashlib
import json
import math
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter as _Counter_cropdetect
from concurrent.futures import ThreadPoolExecutor as _ThreadPoolExecutor_cropdetect, as_completed
from datetime import datetime
from pathlib import Path

REQUIRED_TOOLS = [
    "ffmpeg", "ffprobe", "mkvmerge", "mkvextract", "mkvpropedit",
    "opusenc", "mediainfo", "av1an", "HandBrakeCLI", "ffmsindex",
]
DIR_COMPLETED = Path("completed")
DIR_ORIGINAL = Path("original")
DIR_CONV_LOGS = Path("conv_logs")
DIR_FAILED = Path("failed")
REMUX_CODECS = {"aac", "opus"}

PREP_SUFFIX = ".prep.mkv"
CFR_SUFFIX = ".cfr.mkv"
CFR_FULL_SUFFIX = ".cfr_full.mkv"
NODOWNMIX_TAG_RE = re.compile(r"(?:^|[._\-\s])nodownmix$", re.IGNORECASE)

HEIGHT_4K = 1080
PRESET_1080 = 1
PRESET_4K = 2
DEFAULT_CRF = 30
DEFAULT_TUNE = 2
# SVT-AV1-Essential automatic film grain synthesis (-1 = auto, 0 = off, 1-50 = manual).
# Requires SVT-AV1-Essential v4.3.1-Essential-fast (2a341eb3+) for fixed auto-FGS.
DEFAULT_GRAIN = -1
DEFAULT_FGS_SEED = -1
AV1AN_RESERVED_THREADS = 2
# Resolution-aware SVT-AV1-Essential LevelOfParallelism (--lp) per av1an worker.
# 0 = auto-size a single SVT instance to the allowed CPUs.
DEFAULT_LP_1080 = 2
DEFAULT_LP_4K = 4
# Logical CPUs budgeted per av1an worker for each --lp level (0 → 1 worker).
SVT_LP_CPUS_PER_WORKER = {
    1: 1,
    2: 2,
    3: 4,
    4: 5,
    5: 8,
    6: 15,
}
TUNE_NAMES = {
    0: "VQ",
    1: "PSNR",
    2: "SSIM",
    3: "IQ (Image Quality)",
    4: "MS_SSIM",
}

# Two-pass EBU R128 normalization lowers the target when the measured peaks
# leave insufficient headroom for linear gain. DRC is a separate opt-in stage.
DEFAULT_NORM_I = -23.0  # No downmix (--no-downmix / *nodownmix.mkv): EBU R128 programme loudness
DEFAULT_NORM_I_BY_DOWNMIX = {
    # Dialogue-forward stereo for TV / laptop / late-night listening: surrounds
    # and LFE are attenuated, so the peak-to-loudness ratio is low enough for -18.
    "nightmode": -18.0,
    "balanced": -18.0,
    # Full-range cinematic fold-downs (keep surround energy, 'lfe' keeps the
    # LFE): 2 dB more peak headroom so typical film PLRs (18-20 dB) still reach
    # the target linearly instead of being auto-lowered title by title.
    "standard": -20.0,
    "lfe": -20.0,
}
# True-peak ceiling. Measured Opus overshoot on band-limited programme material
# is ~0.1-0.7 dB (up to ~2 dB only on pathological full-band 20 kHz+ content),
# so -1.5 dBTP keeps the decoded output below 0 dBTP in practice while costing
# only 0.5 dB of loudness versus the -1.0 dBTP streaming norm. The post-encode
# verification pass flags the rare tracks that still overshoot.
DEFAULT_NORM_TP = -1.5
NORM_I_RANGE = (-70.0, -5.0)   # Accepted --norm-i values (LUFS)
NORM_TP_RANGE = (-20.0, 0.0)   # Accepted --norm-tp values (dBTP)
SILENCE_GATE_LUFS = -70.0      # BS.1770 absolute gate: ebur128 reports -70.0 when nothing passes
MIN_GAIN_DB = 1e-4             # Below this, Pass 2 skips the volume filter entirely

# Post-encode verification thresholds
VERIFY_TP_OVERSHOOT_DB = 1.0       # Warn when post-Opus TP > --norm-tp + this (normal overshoot is 0.1-0.7 dB)
VERIFY_LOUDNESS_TOLERANCE_LU = 1.0 # Warn when post-Opus I deviates from the effective target by more
VERIFY_DURATION_TOLERANCE_SEC = 0.25

# 'lfe' downmix: zero-phase 4th-order Butterworth magnitude response, -3 dB at 120 Hz.
LFE_LOWPASS_HZ = 120
LFE_LOWPASS_DELAY_SEC = 0.04  # Half FIR length; firequalizer emits this much pre-ringing at negative PTS

DOWNMIX_MODES = ("nightmode", "balanced", "standard", "lfe")
DEFAULT_DOWNMIX_MODE = "nightmode"
AUDIO_DRC_PRESETS = {
    # threshold, ratio, attack (ms), release (ms)
    "mild": ("0.177", "1.5", 20, 250),
    "moderate": ("0.125", "2.5", 15, 220),
    "strong": ("0.063", "4.0", 10, 200),
}
AUDIO_RESTORE_FILTERS = {
    "declick": "adeclick",
    "declip": "adeclip",
    "fft": "afftdn=noise_reduction=10:noise_floor=-50",
    "nlmeans": "anlmdn=strength=0.00001:patch=0.002:research=0.006",
}

# FFmpeg standard channel layouts (`ffmpeg -layouts`) -> channel names in order.
_NAMED_LAYOUT_CHANNELS = {
    name: tuple(decomposition.split("+"))
    for name, decomposition in (
        ("mono", "FC"),
        ("stereo", "FL+FR"),
        ("2.1", "FL+FR+LFE"),
        ("3.0", "FL+FR+FC"),
        ("3.0(back)", "FL+FR+BC"),
        ("4.0", "FL+FR+FC+BC"),
        ("quad", "FL+FR+BL+BR"),
        ("quad(side)", "FL+FR+SL+SR"),
        ("3.1", "FL+FR+FC+LFE"),
        ("5.0", "FL+FR+FC+BL+BR"),
        ("5.0(back)", "FL+FR+FC+BL+BR"),
        ("5.0(side)", "FL+FR+FC+SL+SR"),
        ("4.1", "FL+FR+FC+LFE+BC"),
        ("5.1", "FL+FR+FC+LFE+BL+BR"),
        ("5.1(back)", "FL+FR+FC+LFE+BL+BR"),
        ("5.1(side)", "FL+FR+FC+LFE+SL+SR"),
        ("6.0", "FL+FR+FC+BC+SL+SR"),
        ("6.0(front)", "FL+FR+FLC+FRC+SL+SR"),
        ("3.1.2", "FL+FR+FC+LFE+TFL+TFR"),
        ("hexagonal", "FL+FR+FC+BL+BR+BC"),
        ("6.1", "FL+FR+FC+LFE+BC+SL+SR"),
        ("6.1(back)", "FL+FR+FC+LFE+BL+BR+BC"),
        ("6.1(front)", "FL+FR+LFE+FLC+FRC+SL+SR"),
        ("7.0", "FL+FR+FC+BL+BR+SL+SR"),
        ("7.0(front)", "FL+FR+FC+FLC+FRC+SL+SR"),
        ("7.1", "FL+FR+FC+LFE+BL+BR+SL+SR"),
        ("7.1(wide)", "FL+FR+FC+LFE+BL+BR+FLC+FRC"),
        ("7.1(wide-side)", "FL+FR+FC+LFE+FLC+FRC+SL+SR"),
        ("5.1.2", "FL+FR+FC+LFE+SL+SR+TFL+TFR"),
        ("5.1.2(back)", "FL+FR+FC+LFE+BL+BR+TFL+TFR"),
        ("octagonal", "FL+FR+FC+BL+BR+BC+SL+SR"),
        ("hexadecagonal", "FL+FR+FC+BL+BR+BC+SL+SR+TFL+TFC+TFR+TBL+TBC+TBR+WL+WR"),
        ("22.2", "FL+FR+FC+LFE+BL+BR+FLC+FRC+BC+SL+SR+TC+TFL+TFC+TFR+TBL+TBC+TBR+LFE2+TSL+TSR+BFC+BFL+BFR"),
        ("cube", "FL+FR+BL+BR+TFL+TFR+TBL+TBR"),
        ("5.1.4", "FL+FR+FC+LFE+SL+SR+TFL+TFR+TBL+TBR"),
        ("5.1.6", "FL+FR+FC+LFE+SL+SR+TC+TFL+TFC+TFR+TBL+TBR"),
        ("7.1.2", "FL+FR+FC+LFE+BL+BR+SL+SR+TFL+TFR"),
        ("7.1.4", "FL+FR+FC+LFE+BL+BR+SL+SR+TFL+TFR+TBL+TBR"),
        ("7.1.6", "FL+FR+FC+LFE+BL+BR+SL+SR+TC+TFL+TFC+TFR+TBL+TBR"),
        ("7.2.3", "FL+FR+FC+LFE+BL+BR+SL+SR+TFL+TFR+TBC+LFE2"),
        ("9.1.4", "FL+FR+FC+LFE+BL+BR+FLC+FRC+SL+SR+TFL+TFR+TBL+TBR"),
        ("9.1.6", "FL+FR+FC+LFE+BL+BR+FLC+FRC+SL+SR+TFL+TFR+TBL+TBR+TSL+TSR"),
    )
}
_KNOWN_CHANNEL_NAMES = frozenset(
    "FL FR FC LFE BL BR FLC FRC BC SL SR TC TFL TFC TFR TBL TBC TBR DL DR WL WR "
    "SDL SDR LFE2 TSL TSR BFC BFL BFR SSL SSR TTL TTR BIL BIR".split()
)
# Horizontal speakers supported by the fold-down matrices, including optional LFE.
_LFE_MATRIX_CHANNELS = frozenset({"FL", "FR", "FC", "LFE", "FLC", "FRC", "SL", "SR", "BL", "BR", "BC"})

# Quality-first Opus VBR bitrates (kbps): ~64 kbps per full-range channel
OPUS_BITRATE_BY_CHANNELS = {
    1: 64,   # Mono (transparent)
    2: 128,  # Stereo (transparent sweet spot)
    3: 192,  # 3.0 / 2.1
    4: 256,  # 4.0 / 3.1 / quad
    5: 320,  # 5.0 (5 full-range channels)
    6: 320,  # 5.1 (opusenc default; matches stereo 128k parity)
    7: 384,  # 6.1 (6 full-range channels)
    8: 448,  # 7.1 (7 full-range channels; above opusenc 416k default)
}

# Precomputed Ogg CRC-32 lookup table (polynomial 0x04C11DB7, MSB-first, no final XOR)
_OGG_CRC_TABLE = []
for _i in range(256):
    _r = _i << 24
    for _ in range(8):
        _r = ((_r << 1) ^ 0x04C11DB7) & 0xFFFFFFFF if (_r & 0x80000000) else ((_r << 1) & 0xFFFFFFFF)
    _OGG_CRC_TABLE.append(_r)

SVT_AV1_BASE = {
    "preset": PRESET_1080,
    "crf": DEFAULT_CRF,
    "color-primaries": 1,
    "transfer-characteristics": 1,
    "matrix-coefficients": 1,
    "scd": 0,
    "scm": 0,
    "keyint": 0,
    "lp": DEFAULT_LP_1080,
    "tune": DEFAULT_TUNE,
    "progress": 2,
}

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


def _format_duration(seconds):
    secs = max(0, int(round(seconds)))
    hours, rem = divmod(secs, 3600)
    mins, secs = divmod(rem, 60)
    if hours:
        return f"{hours}:{mins:02d}:{secs:02d}"
    return f"{mins:02d}:{secs:02d}"


_HMS_RE = re.compile(r"^\s*(-?\d+):(\d{2}):(\d{2}(?:\.\d+)?)\s*$")
_FFMPEG_TIME_RE = re.compile(r"time=(-?\d+):(\d{2}):(\d{2}(?:\.\d+)?)")
_FFMPEG_SPEED_RE = re.compile(r"speed=\s*([0-9]+(?:\.[0-9]+)?)x")


def _parse_hms_seconds(raw):
    if not raw:
        return None
    m = _HMS_RE.match(str(raw))
    if not m:
        return None
    val = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
    return val if math.isfinite(val) and val > 0 else None


class _AudioProgress:
    """Single-line live TTY progress bar parsed from ffmpeg -stats stderr chunks."""

    def __init__(self, label, duration_sec=None):
        self.label = label
        self.duration_sec = duration_sec if (duration_sec and duration_sec > 0) else None
        self.tty = tty_stream()
        self.start = time.monotonic()
        self.last_draw = 0.0
        self.last_len = 0
        self._buf = ""

    def feed(self, text_chunk):
        if not self.tty or not text_chunk:
            return
        self._buf += text_chunk
        if "\r" not in self._buf and "\n" not in self._buf:
            return
        parts = re.split(r"[\r\n]+", self._buf)
        self._buf = parts[-1]
        for line in parts[:-1]:
            self._handle_line(line)

    def _handle_line(self, line):
        m_time = _FFMPEG_TIME_RE.search(line)
        if not m_time:
            return
        cur_sec = (
            int(m_time.group(1)) * 3600
            + int(m_time.group(2)) * 60
            + float(m_time.group(3))
        )
        if cur_sec < 0:
            return
        now = time.monotonic()
        if now - self.last_draw < 0.20:
            return
        m_speed = _FFMPEG_SPEED_RE.search(line)
        speed = float(m_speed.group(1)) if m_speed else None
        if speed is None or speed <= 0:
            elapsed = now - self.start
            speed = (cur_sec / elapsed) if elapsed >= 0.25 else None
        speed_str = f"{speed:.1f}x" if (speed and speed > 0) else "--x"
        if self.duration_sec:
            pct = min(100.0, 100.0 * cur_sec / self.duration_sec)
            if speed and speed > 0 and cur_sec < self.duration_sec:
                eta = _format_duration((self.duration_sec - cur_sec) / speed)
            elif cur_sec >= self.duration_sec:
                eta = "00:00"
            else:
                eta = "--:--"
            bar_w = 20
            filled = int(round(bar_w * pct / 100.0))
            bar = "#" * filled + "-" * (bar_w - filled)
            msg = (
                f"        {self.label}: [{bar}] {pct:5.1f}% "
                f"({_format_duration(cur_sec)} / {_format_duration(self.duration_sec)}, "
                f"{speed_str}, ETA {eta})"
            )
        else:
            msg = f"        {self.label}: {_format_duration(cur_sec)} ({speed_str})"
        cols = shutil.get_terminal_size(fallback=(80, 24)).columns
        if cols > 10 and len(msg) >= cols:
            msg = msg[: cols - 1]
        pad = max(0, self.last_len - len(msg))
        try:
            self.tty.write(f"\r{msg}{' ' * pad}")
            self.tty.flush()
        except Exception:
            pass
        self.last_len = len(msg)
        self.last_draw = now

    def clear(self):
        if not self.tty or not self.last_len:
            return
        try:
            self.tty.write(f"\r{' ' * self.last_len}\r")
            self.tty.flush()
        except Exception:
            pass
        self.last_len = 0


def fonttools_available():
    try:
        import fontTools.ttLib  # noqa: F401
        return True
    except ImportError:
        return False


def _ffmpeg_has_soxr():
    """Return True when the installed ffmpeg build includes libsoxr in aresample."""
    try:
        res = subprocess.run(
            ["ffmpeg", "-hide_banner", "-h", "filter=aresample"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
        )
        return "soxr" in (res.stdout + res.stderr).lower()
    except OSError:
        return False


def _load_ffmpeg_layouts():
    """Use the installed FFmpeg speaker definitions (5.1.2/5.1.4 vary by version)."""
    try:
        listing = run_cmd(["ffmpeg", "-hide_banner", "-layouts"], capture_output=True)
    except (OSError, subprocess.CalledProcessError):
        return  # Keep the built-in layout table.
    for line in listing.splitlines():
        fields = line.split()
        if len(fields) == 2 and "+" in fields[1]:
            names = tuple(fields[1].split("+"))
            if _KNOWN_CHANNEL_NAMES.issuperset(names):
                _NAMED_LAYOUT_CHANNELS[fields[0].lower()] = names


def parse_audio_restore(value):
    tokens = {token.strip().lower() for token in value.split(",")}
    if tokens - AUDIO_RESTORE_FILTERS.keys():
        raise argparse.ArgumentTypeError("choose a comma-separated list from declick,declip,fft,nlmeans")
    return tuple(name for name in AUDIO_RESTORE_FILTERS if name in tokens)


def check_audio_filters(report_only, audio_drc, audio_restore):
    required = {"acompressor", "alimiter"} if audio_drc != "off" else set()
    required.update(AUDIO_RESTORE_FILTERS[token].split("=")[0] for token in audio_restore)
    if not (report_only or required):
        return []
    try:
        listing = run_cmd(["ffmpeg", "-hide_banner", "-filters"], capture_output=True)
        available = {fields[1] for line in listing.splitlines()
                     if len(fields := line.split()) >= 3 and "->" in fields[2]}
    except (OSError, subprocess.CalledProcessError) as exc:
        print(f"Could not list FFmpeg filters ({exc}).", file=sys.stderr)
        available = set()
    if report_only:
        for name in ("acompressor", "alimiter", "adeclick", "adeclip", "afftdn", "anlmdn", "channelmap"):
            print(f"  {'OK' if name in available else 'MISSING':7} ffmpeg filter {name}")
    missing = sorted(required - available)
    if missing and not report_only:
        sys.exit(f"Missing requested FFmpeg audio filters: {', '.join(missing)}")
    return missing


def _clean_console_lines(raw_text):
    """Split subprocess output into clean lines, dropping overwritten \\r spinner updates."""
    lines = []
    for raw_line in raw_text.splitlines():
        if "\r" in raw_line:
            parts = [p for p in raw_line.split("\r") if p.strip()]
            if not parts:
                continue
            line = parts[-1]
        else:
            line = raw_line
        stripped = line.rstrip()
        if stripped:
            lines.append(stripped)
    return lines


def _probe_svt_grain_capabilities():
    """Probe SvtAv1EncApp --help / --version for auto film-grain (-1) and --fgs-seed support."""
    caps = {
        "binary": shutil.which("SvtAv1EncApp"),
        "probed": False,
        "auto_grain": False,
        "fgs_seed": False,
        "version_line": None,
        "unpatched_v431_warning": False,
    }
    if not caps["binary"]:
        return caps
    try:
        res = subprocess.run(
            [caps["binary"], "--help"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=10,
        )
        help_text = res.stdout or ""
        if "--film-grain" in help_text:
            caps["probed"] = True
            caps["auto_grain"] = bool(
                re.search(r"--film-grain\b[^\n]*-1\b", help_text)
                or re.search(r"--film-grain\s+-1\b", help_text)
            )
            caps["fgs_seed"] = bool(re.search(r"--fgs-seed\b", help_text))
    except (OSError, subprocess.SubprocessError):
        return caps

    # Non-blocking heads-up for unpatched v4.3.1 (2026-11-22 / 9f7ebdc5f), which had a
    # B-frame auto-FGS grain-explosion bug fixed in v4.3.1-Essential-fast (2a341eb3+).
    try:
        ver_res = subprocess.run(
            [caps["binary"], "--version"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=10,
        )
        ver_text = ver_res.stdout or ""
        first_line = next((line.strip() for line in ver_text.splitlines() if line.strip()), None)
        caps["version_line"] = first_line
        if (
            "9f7ebdc5f" in ver_text
            or (
                re.search(r"SVT-AV1-Essential\s+v4\.3\.1\b(?!-fast)", ver_text)
                and "2026-11-22" in ver_text
            )
        ):
            caps["unpatched_v431_warning"] = True
    except (OSError, subprocess.SubprocessError):
        pass
    return caps


def resolve_svt_grain(grain_override=None, svt_caps=None):
    """Resolve effective (film_grain, use_fgs_seed, warnings) against SvtAv1EncApp capabilities."""
    requested = svt_grain(grain_override)
    warnings = []
    if requested == 0:
        return 0, False, warnings

    if svt_caps is None:
        return requested, True, warnings

    if not svt_caps.get("probed"):
        if requested == -1:
            warnings.append(
                "Could not probe SvtAv1EncApp --help in PATH; disabling default --film-grain -1 "
                "and --fgs-seed -1 for compatibility."
            )
            return 0, False, warnings
        warnings.append(
            "Could not probe SvtAv1EncApp --help in PATH; omitting --fgs-seed -1 for compatibility."
        )
        return requested, False, warnings

    effective_grain = requested
    if effective_grain == -1 and not svt_caps.get("auto_grain"):
        warnings.append(
            "SvtAv1EncApp does not support --film-grain -1 (older SVT-AV1 or non-Essential build); "
            "omitting --film-grain and --fgs-seed for compatibility."
        )
        return 0, False, warnings

    use_fgs_seed = bool(svt_caps.get("fgs_seed"))
    if not use_fgs_seed:
        warnings.append(
            "SvtAv1EncApp does not support --fgs-seed; omitting --fgs-seed -1."
        )

    if effective_grain == -1 and svt_caps.get("unpatched_v431_warning"):
        warnings.append(
            "SvtAv1EncApp appears to be unpatched SVT-AV1-Essential v4.3.1 (9f7ebdc5f / 2026-11-22), "
            "which had a B-frame auto-FGS grain bug; updating to v4.3.1-Essential-fast (2a341eb3+) is recommended."
        )
    return effective_grain, use_fgs_seed, warnings


def _probe_vapoursynth_ffms2():
    """Check whether Python vapoursynth and its ffms2 plugin are loadable."""
    try:
        import vapoursynth as vs
    except ImportError:
        return False, False
    try:
        return True, hasattr(vs.core, "ffms2")
    except Exception:
        return True, False


def _probe_av1an_ffms2():
    """Probe `av1an --version` to verify av1an sees the com.vapoursynth.ffms2 plugin."""
    av1an_bin = shutil.which("av1an")
    if not av1an_bin:
        return None, None
    try:
        res = subprocess.run(
            [av1an_bin, "--version"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=10,
        )
        out = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", res.stdout or "")
        first_line = next((line.strip() for line in out.splitlines() if line.strip()), None)
        m = re.search(r"com\.vapoursynth\.ffms2\s*:\s*(.+)", out, re.IGNORECASE)
        if m:
            status = m.group(1).strip().lower()
            return (status.startswith("found") and "not found" not in status), first_line
        return None, first_line
    except (OSError, subprocess.SubprocessError):
        return None, None


def check_tools(report_only=False, svt_caps=None, audio_drc="off", audio_restore=()):
    missing = [tool for tool in REQUIRED_TOOLS if shutil.which(tool) is None]
    has_svt_bin = shutil.which("SvtAv1EncApp") is not None
    if "ffmpeg" not in missing:
        _load_ffmpeg_layouts()
        missing_filters = check_audio_filters(report_only, audio_drc, audio_restore)
        missing.extend(f"ffmpeg filter {name}" for name in missing_filters)
    has_soxr = _ffmpeg_has_soxr() if "ffmpeg" not in missing else False
    if svt_caps is None:
        svt_caps = _probe_svt_grain_capabilities() if has_svt_bin else {
            "binary": None,
            "probed": False,
            "auto_grain": False,
            "fgs_seed": False,
            "version_line": None,
            "unpatched_v431_warning": False,
        }
    resampler_note = "soxr (high-precision)" if has_soxr else "swr (default)"
    if svt_caps["probed"]:
        fgs_note = (
            f"auto-grain={'yes' if svt_caps['auto_grain'] else 'no'}, "
            f"fgs-seed={'yes' if svt_caps['fgs_seed'] else 'no'}"
        )
        if svt_caps["version_line"]:
            fgs_note = f"{svt_caps['version_line']} ({fgs_note})"
    else:
        fgs_note = "SvtAv1EncApp not probed"

    if report_only:
        has_fonttools = fonttools_available()
        has_vs, has_ffms2 = _probe_vapoursynth_ffms2()
        av1an_ffms2, av1an_ver = _probe_av1an_ffms2() if "av1an" not in missing else (None, None)
        print("Tool check (no encode)")
        for tool in REQUIRED_TOOLS:
            state = "OK" if tool not in missing else "MISSING"
            print(f"  {state:7} {tool}")
        print(f"  {'OK' if has_svt_bin else 'MISSING':7} SvtAv1EncApp")
        print(f"  {'OK' if has_vs else 'MISSING':7} vapoursynth (Python package)")
        if has_vs:
            if has_ffms2:
                print("  OK      vapoursynth plugin: ffms2")
            else:
                print("  MISSING vapoursynth plugin: ffms2")
                if Path("/etc/profile.d/vapoursynth-plugins.sh").exists() and not os.environ.get("VAPOURSYNTH_EXTRA_PLUGIN_PATH"):
                    print("          Run in this shell: source /etc/profile.d/vapoursynth-plugins.sh")
                else:
                    print("          Arch (one-liner): echo 'export VAPOURSYNTH_EXTRA_PLUGIN_PATH=/usr/lib/vapoursynth' | sudo tee /etc/profile.d/vapoursynth-plugins.sh && source /etc/profile.d/vapoursynth-plugins.sh")
        if "av1an" not in missing:
            if av1an_ffms2 is True:
                print("  OK      av1an plugin: com.vapoursynth.ffms2")
            elif av1an_ffms2 is False:
                print("  MISSING av1an plugin: com.vapoursynth.ffms2")
                print("          av1an --version reports 'com.vapoursynth.ffms2 : Not found'.")
                if Path("/etc/profile.d/vapoursynth-plugins.sh").exists() and not os.environ.get("VAPOURSYNTH_EXTRA_PLUGIN_PATH"):
                    print("          Run in this shell: source /etc/profile.d/vapoursynth-plugins.sh")
                else:
                    print("          Arch (one-liner): echo 'export VAPOURSYNTH_EXTRA_PLUGIN_PATH=/usr/lib/vapoursynth' | sudo tee /etc/profile.d/vapoursynth-plugins.sh && source /etc/profile.d/vapoursynth-plugins.sh")
        if has_fonttools:
            print("  OK      fonttools (Python package)")
        else:
            print("  MISSING fonttools (Python package)")
            print("          Arch: sudo pacman -S python-fonttools")
            print("          Else: pip install fonttools")
            print("          Without it, font cleanup is skipped and every font stays attached.")
        if "ffmpeg" not in missing:
            print(f"  INFO    ffmpeg audio resampler: {resampler_note}")
        if av1an_ver:
            extra = "" if av1an_ffms2 is not None else " (plugin list not reported by av1an --version)"
            print(f"  INFO    av1an: {av1an_ver}{extra}")
        if has_svt_bin:
            print(f"  INFO    SvtAv1EncApp: {fgs_note}")
        missing_all = list(missing)
        if not has_svt_bin:
            missing_all.append("SvtAv1EncApp")
        if not has_vs:
            missing_all.append("vapoursynth")
        elif not has_ffms2:
            missing_all.append("vapoursynth-ffms2")
        if av1an_ffms2 is False:
            missing_all.append("av1an-ffms2")
        if missing_all:
            print(f"Missing required tools: {', '.join(missing_all)}")
            sys.exit(1)
        if not has_fonttools:
            print("Required tools are present. fonttools is missing, so font cleanup will be skipped.")
            sys.exit(1)
        print("All tools available.")
        return has_soxr, svt_caps

    if missing:
        for tool in missing:
            print(f"Required tool '{tool}' not found in PATH.")
        sys.exit(1)
    print(f"All required tools found. Audio resampler: {resampler_note} | SVT-AV1: {fgs_note}")
    return has_soxr, svt_caps


def run_cmd(cmd, capture_output=False, check=True):
    if capture_output:
        result = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=check,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        return result.stdout
    subprocess.run(cmd, check=check)


def run_ffmpeg_logged(args):
    """Run ffmpeg so -stats is teed to console and log as it happens."""
    proc = subprocess.Popen(
        args,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        bufsize=0,
    )
    try:
        while True:
            chunk = proc.stdout.read(256)
            if not chunk:
                break
            sys.stdout.write(chunk.decode("utf-8", errors="replace"))
            sys.stdout.flush()
    finally:
        ret = proc.wait()
    if ret != 0:
        raise subprocess.CalledProcessError(ret, args)


def file_is_usable(path):
    try:
        return path.exists() and path.is_file() and path.stat().st_size > 0
    except OSError:
        return False


def mediainfo_json(path):
    raw = run_cmd(["mediainfo", "--Output=JSON", "-f", str(path)], capture_output=True)
    return json.loads(raw)


def video_track(media_info):
    if not (media_info.get("media") and media_info["media"].get("track")):
        return None
    for track in media_info["media"]["track"]:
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
            raw = run_cmd([
                "ffprobe", "-v", "error", "-select_streams", "v:0",
                "-show_entries", "stream=avg_frame_rate,r_frame_rate",
                "-of", "json", str(source_file),
            ], capture_output=True)
            streams = (json.loads(raw).get("streams") or [])
            if streams:
                for key in ("avg_frame_rate", "r_frame_rate"):
                    val = streams[0].get(key)
                    if val and val not in ("0/0", "0"):
                        return val
        except (subprocess.CalledProcessError, json.JSONDecodeError, TypeError, ValueError):
            pass
    return None


def is_4k_path(track):
    return video_height(track) > HEIGHT_4K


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
    if any(m in text for m in HDR_FORMAT_MARKERS):
        return True
    return any(m in text for m in HDR_TRANSFER_MARKERS)


def is_hlg(track):
    return any(m in _hdr_text(track) for m in HLG_MARKERS)


def is_4k_or_hdr(track):
    return is_4k_path(track) or is_hdr(track)


def path_label(track):
    height = video_height(track)
    if is_hdr(track):
        kind = "HLG" if is_hlg(track) else "PQ/HDR10"
        return f"HDR {kind} (height={height})"
    if is_4k_path(track):
        return f"4K+ SDR (height={height})"
    return f"1080p or lower SDR (height={height})"


def svt_preset(track, override=None):
    if override is not None:
        return int(override)
    return PRESET_4K if is_4k_path(track) or is_hdr(track) else PRESET_1080


def svt_lp(track, override=None):
    if override is not None:
        return max(0, min(6, int(override)))
    return DEFAULT_LP_4K if is_4k_path(track) else DEFAULT_LP_1080


def svt_grain(override=None):
    resolved = int(DEFAULT_GRAIN) if override is None else int(override)
    return max(-1, min(50, resolved))


def svt_grain_label(grain, use_fgs_seed=True):
    if grain == 0:
        return "0 (off)"
    seed_note = f", --fgs-seed {DEFAULT_FGS_SEED}" if use_fgs_seed else ""
    if grain == -1:
        return f"-1 (auto{seed_note})"
    return f"{grain} (--fgs-seed {DEFAULT_FGS_SEED})" if use_fgs_seed else f"{grain}"


def svt_params_for_track(
    track,
    preset_override=None,
    crf_override=None,
    grain=None,
    tune_override=None,
    lp_override=None,
    svt_caps=None,
):
    params = dict(SVT_AV1_BASE)
    params["preset"] = svt_preset(track, preset_override)
    params["crf"] = int(crf_override) if crf_override is not None else DEFAULT_CRF
    params["tune"] = int(tune_override) if tune_override is not None else DEFAULT_TUNE
    params["lp"] = svt_lp(track, lp_override)
    if is_hdr(track):
        params["color-primaries"] = 9
        params["matrix-coefficients"] = 9
        params["transfer-characteristics"] = 18 if is_hlg(track) else 16
    resolved_grain, use_fgs_seed, _ = resolve_svt_grain(grain, svt_caps=svt_caps)
    if resolved_grain != 0:
        params["film-grain"] = resolved_grain
        if use_fgs_seed:
            params["fgs-seed"] = DEFAULT_FGS_SEED
    return params


def vs_matrix_in(track):
    return "2020ncl" if is_hdr(track) else "709"


def av1an_svt_param_string(params):
    return " ".join(f"--{key} {value}" for key, value in params.items())


def av1an_worker_plan(
    lp=DEFAULT_LP_1080,
    workers_override=None,
    reserved_threads=AV1AN_RESERVED_THREADS,
    total_cores=None,
):
    """Scale av1an workers and --set-thread-affinity to SVT-AV1 --lp density."""
    total = max(1, int(total_cores if total_cores is not None else (os.cpu_count() or 4)))
    reserved = max(0, int(reserved_threads))
    allowed = total - reserved
    if allowed < 1:
        allowed = total
    resolved_lp = max(0, min(6, int(DEFAULT_LP_1080 if lp is None else lp)))
    if resolved_lp == 0:
        default_workers = 1
        target_affinity = allowed
        logic = "1 (--lp 0 auto-sizes)"
    else:
        cpus_per_worker = SVT_LP_CPUS_PER_WORKER.get(resolved_lp, 2)
        default_workers = max(1, allowed // cpus_per_worker)
        target_affinity = cpus_per_worker
        logic = "allowed" if cpus_per_worker == 1 else f"allowed/{cpus_per_worker}"
    workers = max(1, int(workers_override)) if workers_override is not None else default_workers
    # Cap per-worker affinity so workers * affinity stays within allowed CPUs.
    thread_affinity = max(1, min(target_affinity, allowed // workers))
    return {
        "workers": workers,
        "thread_affinity": thread_affinity,
        "allowed": allowed,
        "total": total,
        "logic": logic,
    }


def intermediate_encoder(track):
    """Return (ffmpeg codec args, handbrake encoder, label, handbrake --encopts or None)."""
    ten = video_bit_depth(track) >= 10 or is_4k_or_hdr(track)
    if is_4k_or_hdr(track):
        ffmpeg_args = [
            "-c:v", "libx265",
            "-crf", "0",
            "-preset", "superfast",
            "-tune", "fastdecode",
            "-pix_fmt", "yuv420p10le",
            "-x265-params", "info=0",
        ]
        return ffmpeg_args, "x265_10bit", "libx265 10-bit CRF 0, normal GOP (VFR 4K/HDR fallback)", None
    if ten:
        ffmpeg_args = [
            "-c:v", "libx264",
            "-crf", "0",
            "-preset", "superfast",
            "-tune", "fastdecode",
            "-pix_fmt", "yuv420p10le",
            "-g", "1",
            "-bf", "0",
        ]
        return ffmpeg_args, "x264_10bit", "libx264 10-bit CRF 0 all-intra (1080p SDR Hi10p)", "keyint=1:bframes=0"
    ffmpeg_args = [
        "-c:v", "libx264",
        "-crf", "0",
        "-preset", "superfast",
        "-tune", "fastdecode",
        "-g", "1",
        "-bf", "0",
    ]
    return ffmpeg_args, "x264", "libx264 8-bit CRF 0 all-intra (1080p SDR)", "keyint=1:bframes=0"


def detect_vfr(media_info):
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
                print(f"    - Warning: Could not parse fractional FPS '{target_cfr_fps}'. Sending source as-is.")
                is_vfr = False
    else:
        print("    - Warning: VFR detected, but could not determine target CFR. Sending source as-is.")
        is_vfr = False
    return is_vfr, target_cfr_fps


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


def strip_prep_tags(path):
    """HandBrake/ffmpeg can copy a video title; av1an would copy it again."""
    try:
        run_cmd([
            "mkvpropedit", str(path),
            "--delete", "title",
            "--edit", "track:v1",
            "--delete", "name",
        ])
    except subprocess.CalledProcessError as e:
        print(f"    - Warning: could not strip intermediate titles ({e}).")


def prep_is_vfr(path):
    try:
        mode = (video_track(mediainfo_json(path)) or {}).get("FrameRate_Mode") or ""
    except Exception:
        return False
    return str(mode).upper() in ("VFR", "VARIABLE")


def first_video_track_id(source_file):
    """mkvmerge track id of the first video track (BL if dual-layer DoVi)."""
    try:
        for t in mkvmerge_identify(source_file).get("tracks") or []:
            if t.get("type") == "video":
                return t.get("id", 0)
    except (subprocess.CalledProcessError, json.JSONDecodeError, TypeError, RuntimeError):
        pass
    return 0


def run_mkvmerge_video_only(source_file, output_file):
    """Copy the video track only. No re-encode. Keeps HDR10/DoVi track properties."""
    vid = first_video_track_id(source_file)
    print(
        f"    - mkvmerge video-only remux (no re-encode, keep HDR/DoVi metadata), "
        f"video TID {vid}"
    )
    args = [
        "mkvmerge", "-o", str(output_file),
        "--title", "",
        "--no-audio",
        "--no-subtitles",
        "--no-buttons",
        "--no-attachments",
        "--no-chapters",
        "--no-global-tags",
        "--video-tracks", str(vid),
        "--track-name", f"{vid}:",
        str(source_file),
    ]
    print(f"    - Running mkvmerge: {' '.join(args)}")
    out_path = Path(output_file)
    out_path.unlink(missing_ok=True)
    try:
        result = subprocess.run(args)
    except BaseException:
        # Ctrl+C: never leave a half-written intermediate that resume would reuse.
        out_path.unlink(missing_ok=True)
        raise
    if _mkv_tool_failed(result) or not file_is_usable(out_path):
        out_path.unlink(missing_ok=True)
        if _mkv_tool_failed(result):
            print(f"    - Warning: mkvmerge exited with code {result.returncode}.")
        return False
    if result.returncode == 1:
        print("    - mkvmerge finished with warnings (see above); the intermediate is complete.")
    return True


def prep_is_handbrake_reencode(path):
    """Old 4K/HDR preps were HandBrake HEVC CRF 0. Remux path should not reuse those."""
    try:
        media = mediainfo_json(path)
        general = {}
        for t in media.get("media", {}).get("track", []):
            if t.get("@type") == "General":
                general = t
                break
        writing = " ".join(
            str(general.get(k) or "")
            for k in ("WritingApplication", "Encoded_Application", "Writing_library")
        )
        return "handbrake" in writing.lower()
    except Exception:
        return False


def run_handbrake_intermediate(source_file, output_file, track, target_fps):
    """Video-only CFR intermediate. All-intra for 1080p SDR; VFR 4K/HDR uses HEVC."""
    _ffmpeg_args, encoder, label, encopts = intermediate_encoder(track)
    print(f"    - HandBrakeCLI intermediate: encoder={encoder} ({label}), CFR {target_fps}")
    handbrake_args = [
        "HandBrakeCLI",
        "--input", str(source_file),
        "--output", str(output_file),
        "--cfr",
        "--rate", str(target_fps),
        "--encoder", encoder,
        "--quality", "0",
        "--encoder-preset", "superfast",
        "--encoder-tune", "fastdecode",
    ]
    if encopts:
        handbrake_args += ["--encopts", encopts]
    handbrake_args += [
        "--audio", "none",
        "--subtitle", "none",
        "--crop-mode", "none",
        "--no-markers",
    ]
    print(f"    - Running HandBrakeCLI: {' '.join(handbrake_args)}")
    run_cmd(handbrake_args)
    return file_is_usable(output_file)


def create_ffmpeg_intermediate(source_file, output_file, track):
    """Video-only all-intra CFR fallback. Strip metadata/chapters/titles."""
    video_args, _hb, label, _encopts = intermediate_encoder(track)
    fps = video_fps(track, source_file)
    print(f"    - Creating ffmpeg intermediate: {label} (forced CFR)")
    ffmpeg_args = [
        "ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-stats", "-y",
        "-fflags", "+genpts",
        "-i", str(source_file),
        "-map", "0:v:0",
        *video_args,
        "-fps_mode", "cfr",
    ]
    if fps:
        ffmpeg_args += ["-r", str(fps)]
        print(f"    - Forcing CFR at {fps}")
    ffmpeg_args += [
        "-an", "-sn", "-dn",
        "-map_metadata", "-1",
        "-map_chapters", "-1",
        "-metadata", "title=",
        "-metadata:s:v:0", "title=",
        str(output_file),
    ]
    print(f"    - Running ffmpeg: {' '.join(ffmpeg_args)}")
    run_ffmpeg_logged(ffmpeg_args)
    return file_is_usable(output_file)


def prepare_av1an_input(file_path, is_vfr, target_cfr_fps, track):
    """1080p SDR: HandBrake x264 all-intra. 4K/HDR CFR: mkvmerge video-only remux."""
    prep_file = Path(f"{file_path.stem}{PREP_SUFFIX}")
    temps = [prep_file]
    uhd_or_hdr = is_4k_or_hdr(track)
    if file_is_usable(prep_file):
        if prep_is_vfr(prep_file):
            print(f"    - Existing intermediate is VFR; deleting and remaking: {prep_file}")
            prep_file.unlink(missing_ok=True)
        elif uhd_or_hdr and not is_vfr and prep_is_handbrake_reencode(prep_file):
            print(
                f"    - Existing intermediate is a HandBrake re-encode; "
                f"deleting and remuxing video-only: {prep_file}"
            )
            prep_file.unlink(missing_ok=True)
        else:
            print(f"    - Reusing existing intermediate (resume): {prep_file}")
            return prep_file, temps

    if uhd_or_hdr and not is_vfr:
        if run_mkvmerge_video_only(file_path, prep_file):
            strip_prep_tags(prep_file)
            return prep_file, temps
        print("    - Warning: mkvmerge video-only remux failed. Falling back to HandBrake.")

    fps = handbrake_rate(track, file_path, target_cfr_fps if is_vfr else None)
    if fps:
        if run_handbrake_intermediate(file_path, prep_file, track, fps):
            strip_prep_tags(prep_file)
            return prep_file, temps
        print("    - Warning: HandBrakeCLI produced an empty file. Falling back to ffmpeg.")
    else:
        print("    - Warning: could not determine FPS for HandBrake. Falling back to ffmpeg.")

    if create_ffmpeg_intermediate(file_path, prep_file, track):
        strip_prep_tags(prep_file)
        return prep_file, temps
    print("    - Warning: ffmpeg intermediate failed. Sending source to av1an as-is.")
    return file_path, temps


def strip_titles(mkv_path):
    print("    - Clearing container and video-track titles...")
    try:
        run_cmd([
            "mkvpropedit", str(mkv_path),
            "--delete", "title",
            "--edit", "track:v1",
            "--delete", "name",
        ])
    except subprocess.CalledProcessError as e:
        print(f"    - Warning: mkvpropedit could not clear titles ({e}). Continuing.")


TRACK_FLAG_MAP = (
    ("default_track", "flag-default", 0),
    ("forced_track", "flag-forced", 0),
    ("enabled_track", "flag-enabled", 1),
    ("flag_hearing_impaired", "flag-hearing-impaired", 0),
    ("flag_visual_impaired", "flag-visual-impaired", 0),
    ("flag_text_descriptions", "flag-text-descriptions", 0),
    ("flag_original", "flag-original", 0),
    ("flag_commentary", "flag-commentary", 0),
)


def collect_track_meta(path):
    """Audio/subtitle names and Matroska flags from the prepared source."""
    mkv = mkvmerge_identify(path)
    audio, subs = [], []
    for t in mkv.get("tracks", []):
        kind = t.get("type")
        if kind not in ("audio", "subtitles"):
            continue
        props = t.get("properties") or {}
        flags = {}
        for json_key, prop_name, default in TRACK_FLAG_MAP:
            if json_key in props:
                flags[prop_name] = 1 if props[json_key] else 0
            else:
                flags[prop_name] = default
        meta = {
            "name": props.get("track_name") or "",
            "language": props.get("language") or "und",
            "language_ietf": props.get("language_ietf") or "",
            "flags": flags,
        }
        if kind == "audio":
            audio.append(meta)
        else:
            subs.append(meta)
    return audio, subs


def _append_track_restore(args, selector, meta, label):
    name = meta.get("name") or ""
    flags = meta.get("flags") or {}
    language = meta.get("language") or "und"
    language_ietf = meta.get("language_ietf") or ""
    args += ["--edit", selector]
    if name:
        args += ["--set", f"name={name}"]
        shown = name
    else:
        args += ["--delete", "name"]
        shown = "(no title)"
    args += ["--set", f"language={language}"]
    if language_ietf:
        args += ["--set", f"language-ietf={language_ietf}"]
    bits = []
    for _json_key, prop_name, _default in TRACK_FLAG_MAP:
        value = flags.get(prop_name, 0)
        args += ["--set", f"{prop_name}={value}"]
        if value:
            bits.append(prop_name.replace("flag-", ""))
    extra = f" [{', '.join(bits)}]" if bits else ""
    ietf = f"/{language_ietf}" if language_ietf else ""
    print(f"      - {label}: {language}{ietf}  {shown}{extra}")


def restore_track_meta(mkv_path, audio_meta, sub_meta):
    """Re-apply source audio/subtitle titles and flags."""
    if not audio_meta and not sub_meta:
        return
    print("    - Restoring audio and subtitle language, titles, and flags from source...")
    args = ["mkvpropedit", str(mkv_path)]
    out = mkvmerge_identify(mkv_path)
    out_audio = [t for t in out.get("tracks", []) if t.get("type") == "audio"]
    out_subs = [t for t in out.get("tracks", []) if t.get("type") == "subtitles"]
    for i, meta in enumerate(audio_meta[: len(out_audio)], start=1):
        _append_track_restore(args, f"track:a{i}", meta, f"audio a{i}")
    for i, meta in enumerate(sub_meta[: len(out_subs)], start=1):
        _append_track_restore(args, f"track:s{i}", meta, f"subtitle s{i}")
    if args == ["mkvpropedit", str(mkv_path)]:
        return
    try:
        run_cmd(args)
    except subprocess.CalledProcessError as e:
        print(f"    - Warning: mkvpropedit could not restore track titles/flags ({e}). Continuing.")


def ffprobe_json(path):
    raw = run_cmd(
        ["ffprobe", "-v", "quiet", "-print_format", "json", "-show_streams", str(path)],
        capture_output=True,
    )
    return json.loads(raw)


def _run_mkv_tool(command):
    return subprocess.run(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def _mkv_tool_failed(result):
    """MKVToolNix exits 0 on success and 1 on warnings (output is fine).

    Anything else failed: 2 is an error, and a negative code means the tool
    was killed by a signal (out of memory, a closed output pipe, ...).
    """
    return result.returncode not in (0, 1)


def _mkv_tool_error(result, default):
    """The last message line of an MKVToolNix run.

    MKVToolNix prints its errors to stdout, not stderr, so both are read.
    """
    lines = [
        line.strip()
        for line in re.split(r"[\r\n]+", f"{result.stdout or ''}\n{result.stderr or ''}")
        if line.strip()
    ]
    return lines[-1] if lines else default


def mkvmerge_identify(path):
    result = _run_mkv_tool(["mkvmerge", "-J", str(path)])
    if _mkv_tool_failed(result) or not result.stdout.strip():
        raise RuntimeError(_mkv_tool_error(result, "mkvmerge -J failed"))
    try:
        info = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"could not parse mkvmerge JSON ({exc})") from exc
    # mkvmerge -J exits 0 for a file it does not recognize at all.
    errors = [str(item) for item in info.get("errors") or []]
    container = info.get("container") or {}
    if errors:
        raise RuntimeError("; ".join(errors))
    if not container.get("recognized", True) or not container.get("supported", True):
        raise RuntimeError("mkvmerge does not recognize this file as a supported container")
    return info


def _ogg_crc32(data):
    """Compute the Ogg page CRC-32 checksum."""
    crc = 0
    for b in data:
        crc = ((crc << 8) ^ _OGG_CRC_TABLE[((crc >> 24) ^ b) & 0xFF]) & 0xFFFFFFFF
    return crc


def patch_opus_input_sample_rate(opus_path, sample_rate):
    """Patch OpusHead's informational Input Sample Rate field and Ogg page 0 CRC.

    Opus always encodes internally at 48 kHz. By resampling once directly to 48 kHz
    with ffmpeg (soxr) and recording the original source rate in OpusHead, we avoid
    an extra lossy resample inside opusenc while MKV headers still report the source
    sample rate accurately (RFC 7845 Section 5.1).
    """
    if sample_rate <= 0 or sample_rate == 48000:
        return False

    with open(opus_path, "r+b") as f:
        header = f.read(27)
        if len(header) < 27 or header[:4] != b"OggS":
            return False
        num_segments = header[26]
        seg_table = f.read(num_segments)
        if len(seg_table) < num_segments:
            return False
        body_size = sum(seg_table)
        body = f.read(body_size)
        if len(body) < 19 or body[:8] != b"OpusHead":
            return False

        page = bytearray(header + seg_table + body)
        header_len = 27 + num_segments
        # RFC 7845 Section 5.1: bytes 12..15 of OpusHead are Input Sample Rate (uint32 LE)
        struct.pack_into("<I", page, header_len + 12, sample_rate)
        # Recompute Ogg page 0 CRC with bytes 22..25 zeroed
        page[22:26] = b"\x00\x00\x00\x00"
        crc = _ogg_crc32(bytes(page))
        struct.pack_into("<I", page, 22, crc)

        f.seek(0)
        f.write(page)
    return True


_EBUR128_SUMMARY_RE = re.compile(r"\[Parsed_ebur128_\d+ @ [^\]]*\] Summary:")
_EBUR128_FIELD_RES = {
    "i": re.compile(r"^\s*I:\s+(\S+)\s+LUFS", re.MULTILINE),
    "thresh": re.compile(r"^\s*Threshold:\s+(\S+)\s+LUFS", re.MULTILINE),
    "lra": re.compile(r"^\s*LRA:\s+(\S+)\s+LU\b", re.MULTILINE),
    "tp": re.compile(r"^\s*Peak:\s+(\S+)\s+dBFS", re.MULTILINE),
}


def _ebur128_meter(is_mono):
    """EBU R128 meter (integrated, LRA, 4x-oversampled true peak) for -f null passes.

    framelog=verbose keeps the per-100 ms frame log below ffmpeg's -v info level;
    only the end-of-stream summary is printed. Mono is measured as dual-mono so a
    mono dialogue track lands at the same perceived loudness on stereo speakers.
    """
    return "ebur128=peak=true:framelog=verbose" + (":dualmono=true" if is_mono else "")


def _finite_float(value, fallback):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return fallback
    return number if math.isfinite(number) else fallback


def _parse_ebur128_summary(stderr_output):
    """Extract integrated loudness, LRA, threshold and true peak from ebur128's summary.

    Only the text after the *last* '[Parsed_ebur128_N @ ...] Summary:' marker is
    parsed, so filenames echoed in ffmpeg's input banner can never be mistaken for
    meter output. Integrated loudness at/below the -70 LUFS absolute gate (nothing
    gated in: silent or near-silent track) and non-finite values map to None.
    """
    matches = list(_EBUR128_SUMMARY_RE.finditer(stderr_output))
    if not matches:
        raise ValueError("No ebur128 summary found in ffmpeg stderr.")
    block = stderr_output[matches[-1].end():]

    values = {}
    for key, pattern in _EBUR128_FIELD_RES.items():
        m = pattern.search(block)
        if not m:
            raise ValueError(f"ebur128 summary is missing the '{key}' field.")
        values[key] = _finite_float(m.group(1), None)

    integrated = values["i"]
    if integrated is not None and integrated <= SILENCE_GATE_LUFS + 0.05:
        values["i"] = None
    return values


def plan_linear_gain(measured_i, measured_tp, norm_i, norm_tp):
    """Plan Pass 2's single linear gain from Pass 1 measurements.

    gain = min(norm_i - measured_i, norm_tp - measured_tp): the loudness target is
    reached exactly when the true peak allows it; otherwise the target is lowered
    to measured_i + gain so peaks land on the ceiling with zero compression.
    Returns None when the measurement cannot support a safe gain (silent track or
    non-finite true peak).
    """
    if measured_i is None or not math.isfinite(measured_i):
        return None
    if measured_tp is None or not math.isfinite(measured_tp):
        return None
    needed_gain = norm_i - measured_i
    max_linear_gain = norm_tp - measured_tp
    gain_db = min(needed_gain, max_linear_gain)
    if abs(gain_db) < MIN_GAIN_DB:
        gain_db = 0.0
    return {
        "gain_db": gain_db,
        "needed_gain": needed_gain,
        "max_linear_gain": max_linear_gain,
        "auto_lowered": needed_gain > max_linear_gain,
        "effective_target": measured_i + gain_db,
        "expected_tp": measured_tp + gain_db,
    }


def get_opus_bitrate_kbps(channels):
    """Return the target Opus VBR bitrate (in kbps) for the given channel count."""
    if channels in OPUS_BITRATE_BY_CHANNELS:
        return OPUS_BITRATE_BY_CHANNELS[channels]
    return max(64, min(channels * 64, 512))


def layout_channel_names(channel_layout, channels=None):
    """Resolve an ffprobe channel_layout string to its ordered channel names.

    Handles FFmpeg's named layouts ('5.1(side)', '7.1', ...) and explicit channel
    lists ('FL+FR+FC+LFE+SL+SR' or '6 channels (FL+FR+...)'). Returns None for
    unnamed/unknown layouts ('unknown', '6 channels', '').
    """
    raw = (channel_layout or "").strip()
    named = _NAMED_LAYOUT_CHANNELS.get(raw.lower())
    if named is not None:
        return named if channels is None or len(named) == channels else None
    m = re.fullmatch(r"(?:\d+\s+channels\s*\(\s*)?([A-Za-z0-9]+(?:\+[A-Za-z0-9]+)+)\s*\)?", raw)
    if m:
        names = tuple(token.upper() for token in m.group(1).split("+"))
        if (channels is None or len(names) == channels) and all(name in _KNOWN_CHANNEL_NAMES for name in names):
            return names
    return None


def plan_opus_surround_layout(channel_layout, channels):
    """Return (action, output layout, filter) for the FLAC -> Opus family 1 path."""
    canonical = {3: "3.0", 4: "quad", 5: "5.0", 6: "5.1", 7: "6.1", 8: "7.1"}.get(channels)
    names = layout_channel_names(channel_layout)
    if not canonical or (names and len(names) != channels):
        return "remux", channel_layout, None
    if not names:
        return "unknown", channel_layout, None
    target = _NAMED_LAYOUT_CHANNELS[canonical]
    if names == target:
        return "native", canonical, None

    # Only a single surround pair can be relabeled. In 6.1(back) BC must
    # move ahead of BL/BR to occupy the BC slot of the canonical 6.1 mask.
    alternate = {4: "quad(side)", 5: "5.0(side)", 6: "5.1(side)", 7: "6.1(back)"}.get(channels)
    if set(names) == set(target):
        order = target
    elif alternate and set(names) == set(_NAMED_LAYOUT_CHANNELS[alternate]):
        aliases = {"SL": "BL", "SR": "BR"} if channels == 7 else {"BL": "SL", "BR": "SR"}
        order = tuple(aliases.get(name, name) for name in target)
    else:
        return "remux", channel_layout, None
    mapping = "|".join(str(names.index(name)) for name in order)
    return "channelmap", canonical, f"channelmap={mapping}:{canonical}"


def _lfe_lowpass_chain(channel_selector):
    """Zero-phase 120 Hz 4th-order Butterworth low-pass applied to the LFE channel only.

    - asetpts=PTS-STARTPTS rebases the track to t=0 first. zero_phase=on emits
      LFE_LOWPASS_DELAY_SEC of pre-ringing at negative PTS which atrim=start=0
      removes; without the rebase a track starting at +0.5 s would keep that
      pre-ringing (+40 ms A/V offset in the FLAC pipe) and a track starting at a
      negative PTS would lose real audio. Container delays are re-applied by
      mkvmerge --sync, so rebasing does not move the track.
    - The muted first amix input limits the filtered branch to the exact input
      length, discarding the matching FIR tail without needing container metadata.
    - channel_selector is 'eq(chid,3)' (AV_CHAN_LOW_FREQUENCY) for named layouts
      or 'eq(ch,3)' (positional) for unnamed layouts, whose chid is AV_CHAN_NONE.
    - Non-LFE channels get a unity-gain (pure delay) FIR, so they pass unchanged.
    """
    gain = f"1/sqrt(1+(f/{LFE_LOWPASS_HZ})^8)"
    return (
        "asetpts=PTS-STARTPTS,asplit[duration][signal];"
        f"[signal]firequalizer=gain='if({channel_selector},{gain},1)'"
        f":scale=linlin:multi=on:delay={LFE_LOWPASS_DELAY_SEC}:fixed=on:zero_phase=on,"
        "atrim=start=0[filtered];"
        "[duration][filtered]amix=duration=first:weights='0 1':normalize=0"
    )


def _build_lfe_downmix_filter(channels, channel_layout, float_headroom):
    """LFE-preserving stereo fold-down ('--downmix lfe').

    Matrix per side: 1.0*front + 0.707*FC + 1.0*front-wide + 0.707*side + 0.707*back
    + 0.5*BC + 0.8*LFE (LFE low-passed at 120 Hz first). Channels absent from the
    layout are ignored by pan. With float_headroom the pan uses '=' (no
    renormalization): the float sum may exceed 0 dBFS, Pass 1 measures that true
    peak and Pass 2's linear gain brings it back under --norm-tp. Without a
    following measured gain (--no-norm / silent-track fallback) it uses '<' so
    24-bit output cannot clip.
    """
    op = "=" if float_headroom else "<"
    # Float pipeline: pan in an integer sample format would clip/renormalize in int math.
    chain = ["aformat=sample_fmts=fltp"]

    names = layout_channel_names(channel_layout, channels)
    if names is not None:
        if "LFE" in names:
            chain.append(_lfe_lowpass_chain("eq(chid,3)"))
        chain.append(
            f"pan=stereo"
            f"|FL{op}1.0*FL+0.707*FC+1.0*FLC+0.707*SL+0.707*BL+0.5*BC+0.8*LFE"
            f"|FR{op}1.0*FR+0.707*FC+1.0*FRC+0.707*SR+0.707*BR+0.5*BC+0.8*LFE"
        )
        return ",".join(chain)

    # Positional fallbacks when channel_layout is omitted in container metadata
    # (same channel-order assumptions as the other modes: 7.1 / 5.1 / 5.0).
    if channels == 8:
        chain.append(_lfe_lowpass_chain("eq(ch,3)"))
        chain.append(
            f"pan=stereo|c0{op}1.0*c0+0.707*c2+0.707*c4+0.707*c6+0.8*c3"
            f"|c1{op}1.0*c1+0.707*c2+0.707*c5+0.707*c7+0.8*c3"
        )
        return ",".join(chain)
    if channels == 6:
        chain.append(_lfe_lowpass_chain("eq(ch,3)"))
        chain.append(
            f"pan=stereo|c0{op}1.0*c0+0.707*c2+0.707*c4+0.8*c3"
            f"|c1{op}1.0*c1+0.707*c2+0.707*c5+0.8*c3"
        )
        return ",".join(chain)
    if channels == 5:
        chain.append(f"pan=stereo|c0{op}1.0*c0+0.707*c2+0.707*c3|c1{op}1.0*c1+0.707*c2+0.707*c4")
        return ",".join(chain)

    # Generic fallback for exotic unnamed layouts (consistent with other modes)
    return "aresample=ochl=stereo"


def downmix_unmixed_channels(names, mode):
    """Report omitted speakers, including LFE except in full-range or 2.1 mixes."""
    keep_lfe = mode == "lfe" or (mode != "nightmode" and set(names) == {"FL", "FR", "LFE"})
    return [name for name in names if name not in _LFE_MATRIX_CHANNELS or (name == "LFE" and not keep_lfe)]


def build_downmix_filter(channels, channel_layout, mode, float_headroom=False):
    """Build a renormalized stereo pan from horizontal speakers present on each side."""
    if mode == "lfe":
        return _build_lfe_downmix_filter(channels, channel_layout, float_headroom)

    names = layout_channel_names(channel_layout, channels)
    positional = names is None
    if positional:
        assumed = {5: "5.0", 6: "5.1", 8: "7.1"}.get(channels)
        if not assumed:
            return "aresample=ochl=stereo"
        names = _NAMED_LAYOUT_CHANNELS[assumed]

    # Front, single surround, paired surrounds, back center, quad surround, 2.1 LFE.
    front, single, paired, back_center, quad, bass = {
        "nightmode": ("0.30", "0.30", "0.30", "0.212", "0.50", None),
        "balanced":  ("0.50", "0.40", "0.35", "0.28", "0.707", "0.20"),
        "standard":  (None, "0.707", "0.50", "0.50", "0.707", "0.50"),
    }[mode]

    def side_mix(side):
        main, wide = "F" + side, "F" + side + "C"
        center = "FC" if "FC" in names else wide if wide in names else None
        surrounds = [sp for sp in ("S" + side, "B" + side, wide) if sp in names and sp != center]
        weight = paired if len(surrounds) > 1 else single if center else quad
        terms = []

        def add(speaker, coefficient=None):
            if speaker in names:
                label = f"c{names.index(speaker)}" if positional else speaker
                terms.append(f"{coefficient}*{label}" if coefficient else label)

        if mode == "standard":
            add(main)
            add(center, "0.707")
        else:
            add(center)
            add(main, front if center else None)
        for speaker in surrounds:
            add(speaker, weight)
        add("BC", back_center)
        if bass and set(names) == {"FL", "FR", "LFE"}:
            add("LFE", bass)
        return "+".join(terms) or "0*" + names[0]

    left, right = ("c0", "c1") if positional else ("FL", "FR")
    return f"pan=stereo|{left}<{side_mix('L')}|{right}<{side_mix('R')}"


def _build_resample_filter(has_soxr):
    """Single-step resample to 48 kHz for Opus encoding."""
    if has_soxr:
        return "aresample=48000:resampler=soxr:precision=28"
    return "aresample=48000"


def _restore_delay_sec(audio_restore, sample_rate):
    """Match FFmpeg's whole-sample lookahead before resampling to 48 kHz."""
    # afftdn buffers two 12.5 ms hops. anlmdn rounds patch and research separately.
    samples = 2 * (sample_rate // 80) if "fft" in audio_restore else 0
    if "nlmeans" in audio_restore:
        samples += round(sample_rate * 0.002) + round(sample_rate * 0.006)
    return samples / sample_rate


def build_audio_pre_gain_filters(layout_filter, audio_restore, audio_drc, source_sample_rate, has_soxr):
    """Common Pass 1 and Pass 2 signal path, up to the meter or gain stage."""
    filters = []
    if audio_restore or audio_drc != "off" or layout_filter or source_sample_rate != 48000:
        filters.append("aformat=sample_fmts=fltp")
    delay_sec = _restore_delay_sec(audio_restore, source_sample_rate)
    if delay_sec:
        # Pad the input so the denoisers flush real audio through the end of the track.
        filters.extend(["asetpts=PTS-STARTPTS", f"apad=pad_dur={delay_sec:.6f}"])
    filters.extend(spec for name, spec in AUDIO_RESTORE_FILTERS.items() if name in audio_restore)
    if delay_sec:
        filters.extend([f"atrim=start={delay_sec:.6f}", "asetpts=PTS-STARTPTS"])
    if layout_filter:
        # Reuse the float conversion and timestamp reset for the standalone LFE chain.
        layout_filter = layout_filter.removeprefix("aformat=sample_fmts=fltp,")
        if delay_sec:
            layout_filter = layout_filter.removeprefix("asetpts=PTS-STARTPTS,")
        filters.append(layout_filter)
    if audio_drc != "off":
        threshold, ratio, attack, release = AUDIO_DRC_PRESETS[audio_drc]
        filters.append(
            f"acompressor=threshold={threshold}:ratio={ratio}:attack={attack}:release={release}"
            ":makeup=1:knee=2.82843:detection=rms:link=average"
        )
    if source_sample_rate != 48000:
        filters.append(_build_resample_filter(has_soxr))
    return filters


def extract_stream_sample_rate(stream):
    """Extract integer sample rate in Hz from an already-loaded ffprobe stream dict."""
    try:
        rate = int(str(stream.get("sample_rate") or "0").split()[0])
        if rate > 0:
            return rate
    except (TypeError, ValueError):
        pass
    return 48000


def extract_stream_bitrate_label(stream, mkv_props):
    """Return a human-readable bitrate string from ffprobe and mkvmerge -J metadata."""
    candidates = [
        stream.get("bit_rate"),
        mkv_props.get("tag_bps"),
    ]
    tags = stream.get("tags") or {}
    for k, v in tags.items():
        if k.upper() == "BPS" or k.upper().startswith("BPS-"):
            candidates.append(v)

    for raw in candidates:
        if raw is None:
            continue
        try:
            bps = int(float(str(raw).strip()))
            if bps > 0:
                return f"{round(bps / 1000)}k"
        except (TypeError, ValueError):
            continue
    return "Unknown"


def extract_track_duration_sec(stream, mkv_props, mkv_info, track_only=False):
    """Best-effort audio track duration in seconds from ffprobe + mkvmerge -J.

    With track_only=True, container-level durations (which may belong to a longer
    video track) are not used as a fallback.
    """
    raw_dur = stream.get("duration")
    if raw_dur not in (None, "", "N/A"):
        try:
            val = float(raw_dur)
            if math.isfinite(val) and val > 0:
                return val
        except (TypeError, ValueError):
            pass
    tags = stream.get("tags") or {}
    for k, v in tags.items():
        ku = k.upper()
        if ku == "DURATION" or ku.startswith("DURATION-"):
            val = _parse_hms_seconds(v)
            if val:
                return val
    val = _parse_hms_seconds(mkv_props.get("tag_duration"))
    if val:
        return val
    if track_only:
        return None
    container_ns = (mkv_info.get("container") or {}).get("properties", {}).get("duration")
    if container_ns is not None:
        try:
            val = int(container_ns) / 1_000_000_000.0
            if math.isfinite(val) and val > 0:
                return val
        except (TypeError, ValueError):
            pass
    return None


def extract_track_delay_ms(mkv_props):
    """Extract exact track start timestamp offset in milliseconds from mkvmerge -J."""
    min_ts = mkv_props.get("minimum_timestamp")
    if min_ts is None:
        return 0
    try:
        # minimum_timestamp is in nanoseconds
        return int(round(int(min_ts) / 1_000_000))
    except (TypeError, ValueError):
        return 0


def source_duration_candidates(track_duration_sec, track_delay_ms):
    """Plausible source track lengths for the post-encode duration check.

    mkvmerge's DURATION statistics tag is the track's own length, while ffmpeg's
    Matroska muxer writes the track's *end* timestamp (length + start delay), so
    for delayed tracks both interpretations are accepted.
    """
    if not track_duration_sec or track_duration_sec <= 0:
        return []
    candidates = [track_duration_sec]
    delay_sec = track_delay_ms / 1000.0
    if delay_sec > 0 and track_duration_sec - delay_sec > 0:
        candidates.append(track_duration_sec - delay_sec)
    return candidates


def extract_track_language(mkv_props, stream):
    """Return BCP-47 language_ietf when available, falling back to ISO 639-2 / 'und'."""
    for candidate in (
        mkv_props.get("language_ietf"),
        mkv_props.get("language"),
        (stream.get("tags") or {}).get("language"),
    ):
        if candidate and str(candidate).strip():
            return str(candidate).strip()
    return "und"


def has_nodownmix_tag(file_path):
    """True when the filename ends with a case-insensitive 'nodownmix' tag before the extension."""
    return bool(NODOWNMIX_TAG_RE.search(Path(file_path).stem))


def resolve_file_no_downmix(file_path, global_no_downmix):
    """Return (no_downmix_bool, log_reason) for one file."""
    tagged = has_nodownmix_tag(file_path)
    if global_no_downmix and tagged:
        return True, "yes (--no-downmix flag + filename tag)"
    if global_no_downmix:
        return True, "yes (--no-downmix flag)"
    if tagged:
        return True, "yes (filename tag)"
    return False, "no (default)"


def default_norm_i(downmix_mode):
    """Mode-appropriate default loudness target (LUFS) for one file.

    downmix_mode is the file's *effective* mode: None when downmixing is disabled
    globally (--no-downmix) or per file (*nodownmix.mkv tag).
    """
    if downmix_mode is None:
        return DEFAULT_NORM_I
    return DEFAULT_NORM_I_BY_DOWNMIX.get(downmix_mode, DEFAULT_NORM_I)


def _run_ffmpeg_analysis(ffmpeg_args, label, duration_sec=None):
    """Run an analysis-only ffmpeg command (`-f null`) with a live TTY progress bar.

    Returns (exit code, full stderr text).
    """
    progress = _AudioProgress(label, duration_sec=duration_sec)
    stats_args = ["-stats", "-stats_period", "0.25"] if progress.tty else ["-nostats"]
    ff_proc = subprocess.Popen(
        ["ffmpeg", "-hide_banner", "-nostdin", "-v", "info", *stats_args, *ffmpeg_args],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        bufsize=0,
    )
    stderr_chunks = []
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    try:
        assert ff_proc.stderr is not None
        while True:
            chunk = ff_proc.stderr.read(1024)
            if not chunk:
                break
            stderr_chunks.append(chunk)
            progress.feed(decoder.decode(chunk, final=False))
        progress.feed(decoder.decode(b"", final=True))
        ff_rc = ff_proc.wait()
    except BaseException:
        if ff_proc.poll() is None:
            try:
                ff_proc.terminate()
            except OSError:
                pass
            try:
                ff_proc.wait(timeout=3)
            except Exception:
                try:
                    ff_proc.kill()
                    ff_proc.wait()
                except OSError:
                    pass
        raise
    finally:
        progress.clear()

    return ff_rc, b"".join(stderr_chunks).decode("utf-8", errors="replace")


def _fmt_level(value, unit, fmt=".1f"):
    return f"{value:{fmt}} {unit}" if value is not None else f"-inf {unit}"


def _measure_loudness(source_file, stream_index, pre_gain_filters, is_mono, duration_sec=None):
    """Pass 1: EBU R128 integrated loudness, LRA and true peak of exactly what Pass 2 encodes.

    The downmix filter (if any) runs before the meter, in float, so downmix peaks
    above 0 dBFS are measured unclipped. Returns {'i', 'tp', 'lra', 'thresh'} with
    'i' = None for silent/near-silent tracks, or None if the meter output could
    not be parsed.
    """
    af_chain = ",".join([*pre_gain_filters, _ebur128_meter(is_mono)])

    mono_note = " (mono measured as dual-mono)" if is_mono else ""
    print(f"      - [Norm] Pass 1 — measuring loudness, true peak & LRA (EBU R128){mono_note}...")
    ff_rc, stderr_text = _run_ffmpeg_analysis(
        [
            "-drc_scale", "0",
            "-i", str(source_file),
            "-map", f"0:{stream_index}",
            "-af", af_chain,
            "-f", "null", "-",
        ],
        label="Pass 1",
        duration_sec=duration_sec,
    )
    if ff_rc != 0:
        for line in _clean_console_lines(stderr_text)[-20:]:
            print(f"      - [ffmpeg] {line}", file=sys.stderr)
        raise RuntimeError(f"ffmpeg Pass 1 failed with exit code {ff_rc}.")

    try:
        stats = _parse_ebur128_summary(stderr_text)
    except ValueError as exc:
        print(
            f"      - [Norm] WARNING: Could not parse the ebur128 summary ({exc}). "
            "Encoding without gain adjustment.",
            file=sys.stderr,
        )
        return None

    print(
        f"      - [Norm] Measured: I={_fmt_level(stats['i'], 'LUFS')}, "
        f"TP={_fmt_level(stats['tp'], 'dBTP')}, LRA={_fmt_level(stats['lra'], 'LU')}"
    )
    return stats


def _probe_duration_sec(media_path):
    """Container duration of a single-stream file (e.g. Ogg Opus) via ffprobe."""
    try:
        res = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", str(media_path)],
            capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
        )
    except OSError:
        return None
    return _finite_float(res.stdout.strip(), None)


def evaluate_verification(
    post_i,
    post_tp,
    encoded_duration,
    *,
    norm_tp,
    expected_i,
    source_silent,
    source_durations,
    limiter=False,
):
    """Turn post-Opus measurements into (warnings, notes).

    expected_i is the effective loudness target when a Pass 2 gain was applied
    (None with --no-norm or when no gain could be planned); only then are the
    --norm-tp overshoot and loudness-drift checks meaningful. source_silent is
    True/False from Pass 1, or None when unknown (--no-norm / unparsable meter).
    """
    warnings = []
    notes = []
    normalized = expected_i is not None

    # Silence / corruption
    if post_i is None:
        if source_silent:
            notes.append("Output is silent, matching the silent source track.")
        elif source_silent is False:
            warnings.append(
                "SILENT OUTPUT: encoded Opus has no measurable loudness although the "
                "source measured non-silent in Pass 1 — the encode is likely corrupt."
            )
        else:
            warnings.append(
                "SILENT OUTPUT: encoded Opus has no measurable loudness (-inf / below "
                "-70 LUFS gate). Check the source track if this is unexpected."
            )

    # True peak / clipping risk
    if post_tp is not None:
        if post_tp > 0.0:
            warnings.append(
                f"CLIPPING RISK: post-Opus true peak {post_tp:+.1f} dBTP exceeds 0.0 dBTP; "
                f"fixed-point decoders/outputs will clip. Lower --norm-tp "
                f"(currently {norm_tp:.1f}) or use a higher bitrate."
                if normalized else
                f"CLIPPING RISK: post-Opus true peak {post_tp:+.1f} dBTP exceeds 0.0 dBTP; "
                f"fixed-point decoders/outputs will clip. Enable normalization (drop "
                f"--no-norm) to keep peaks under --norm-tp."
            )
        elif normalized and post_tp > norm_tp + VERIFY_TP_OVERSHOOT_DB:
            warnings.append(
                f"TRUE-PEAK OVERSHOOT: post-Opus true peak {post_tp:+.1f} dBTP is "
                f"{post_tp - norm_tp:.1f} dB above the {norm_tp:.1f} dBTP ceiling "
                f"(Opus coding overshoot > {VERIFY_TP_OVERSHOOT_DB:.1f} dB)."
            )

    # Loudness drift (normalized tracks only)
    if normalized and post_i is not None:
        drift = post_i - expected_i
        if limiter and drift < -VERIFY_LOUDNESS_TOLERANCE_LU:
            notes.append(f"Loudness is {abs(drift):.1f} LU below target. The DRC limiter can trim peaks.")
        elif abs(drift) > VERIFY_LOUDNESS_TOLERANCE_LU:
            warnings.append(
                f"LOUDNESS DRIFT: post-Opus integrated loudness {post_i:.1f} LUFS deviates "
                f"{drift:+.1f} LU from the expected {expected_i:.1f} LUFS "
                f"(tolerance ±{VERIFY_LOUDNESS_TOLERANCE_LU:.1f} LU)."
            )

    # Duration / sync sanity
    if encoded_duration is None:
        warnings.append("DURATION UNKNOWN: could not read the encoded Opus duration (file may be corrupt).")
    elif source_durations:
        reference = min(source_durations, key=lambda d: abs(encoded_duration - d))
        delta = encoded_duration - reference
        if abs(delta) > VERIFY_DURATION_TOLERANCE_SEC:
            warnings.append(
                f"DURATION MISMATCH: encoded {encoded_duration:.3f} s vs source "
                f"{reference:.3f} s ({delta:+.3f} s, tolerance ±{VERIFY_DURATION_TOLERANCE_SEC:.2f} s)."
            )
    else:
        notes.append("Duration check skipped (no per-track duration metadata in source).")

    return warnings, notes


def verify_opus_track(
    opus_path,
    *,
    is_mono,
    norm_tp,
    expected_i,
    source_silent,
    source_durations,
    duration_sec=None,
    limiter=False,
):
    """Post-encode verification: re-measure the decoded Opus file (EBU R128 + duration)."""
    print("    - Verifying encoded Opus (EBU R128 loudness, true peak, LRA, duration)...")
    ff_rc, stderr_text = _run_ffmpeg_analysis(
        [
            "-i", str(opus_path),
            "-map", "0:a:0",
            "-af", _ebur128_meter(is_mono),
            "-f", "null", "-",
        ],
        label="Verify",
        duration_sec=duration_sec,
    )
    stats = {"i": None, "tp": None, "lra": None}
    decode_error = None
    if ff_rc != 0:
        decode_error = f"ffmpeg could not decode the encoded Opus file (exit code {ff_rc})"
    else:
        try:
            stats.update(_parse_ebur128_summary(stderr_text))
        except ValueError as exc:
            decode_error = f"no loudness summary from the encoded Opus file ({exc})"

    encoded_duration = _probe_duration_sec(opus_path)
    if decode_error is not None:
        warnings = [f"VERIFICATION FAILED: {decode_error} — the encoded track may be corrupt."]
        notes = []
        if ff_rc != 0:
            for line in _clean_console_lines(stderr_text)[-10:]:
                print(f"      - [ffmpeg] {line}", file=sys.stderr)
    else:
        warnings, notes = evaluate_verification(
            stats["i"], stats["tp"], encoded_duration,
            norm_tp=norm_tp,
            expected_i=expected_i,
            source_silent=source_silent,
            source_durations=source_durations,
            limiter=limiter,
        )

    dur_text = f"{encoded_duration:.3f} s" if encoded_duration is not None else "unknown"
    if encoded_duration is not None and source_durations:
        reference = min(source_durations, key=lambda d: abs(encoded_duration - d))
        dur_text += f" (source {reference:.3f} s, Δ {encoded_duration - reference:+.3f} s)"
    print(
        f"      - [Verify] Post-Opus: I={_fmt_level(stats['i'], 'LUFS')}, "
        f"TP={_fmt_level(stats['tp'], 'dBTP')}, LRA={_fmt_level(stats['lra'], 'LU')}, "
        f"duration {dur_text}"
    )
    if expected_i is not None and stats["i"] is not None:
        print(f"      - [Verify] Expected I={expected_i:.1f} LUFS (drift {stats['i'] - expected_i:+.1f} LU)")
    for note in notes:
        print(f"      - [Verify] Note: {note}")
    for warning in warnings:
        print(f"      - [Verify] !!! WARNING: {warning}", file=sys.stderr)
    if not warnings:
        print("      - [Verify] OK")

    return {
        "i": stats["i"],
        "tp": stats["tp"],
        "lra": stats["lra"],
        "duration": encoded_duration,
        "warnings": warnings,
        "notes": notes,
    }


def _pipe_ffmpeg_to_opusenc(ffmpeg_cmd, opusenc_cmd, duration_sec=None):
    """Stream lossless FLAC from ffmpeg stdout directly into opusenc stdin.

    Drains ffmpeg stderr in a background thread to guarantee no pipe-buffer deadlock
    even on multi-hour tracks, renders live TTY progress, and logs summaries cleanly.
    """
    progress = _AudioProgress("Opus", duration_sec=duration_sec)
    ff_proc = subprocess.Popen(
        ffmpeg_cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        bufsize=0,
    )
    ff_stderr_chunks = []

    def _drain_ff_stderr():
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        while True:
            chunk = ff_proc.stderr.read(1024)
            if not chunk:
                break
            ff_stderr_chunks.append(chunk)
            progress.feed(decoder.decode(chunk, final=False))
        progress.feed(decoder.decode(b"", final=True))

    stderr_thread = threading.Thread(target=_drain_ff_stderr, daemon=True)
    stderr_thread.start()

    op_proc = None
    try:
        op_proc = subprocess.Popen(
            opusenc_cmd,
            stdin=ff_proc.stdout,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        # Close parent's handle so ffmpeg sees SIGPIPE immediately if opusenc fails
        ff_proc.stdout.close()

        op_stdout_bytes, op_stderr_bytes = op_proc.communicate()
        ff_rc = ff_proc.wait()
        stderr_thread.join()
    except BaseException:
        for proc in (op_proc, ff_proc):
            if proc is not None and proc.poll() is None:
                try:
                    proc.terminate()
                except OSError:
                    pass
        for proc in (op_proc, ff_proc):
            if proc is not None:
                try:
                    proc.wait(timeout=3)
                except Exception:
                    try:
                        proc.kill()
                        proc.wait()
                    except OSError:
                        pass
        stderr_thread.join(timeout=2)
        raise
    finally:
        progress.clear()

    ff_stderr_text = b"".join(ff_stderr_chunks).decode("utf-8", errors="replace")
    op_output_text = (op_stdout_bytes + op_stderr_bytes).decode("utf-8", errors="replace")

    if ff_rc != 0 or op_proc.returncode != 0:
        if ff_stderr_text.strip():
            print("      - [ffmpeg stderr]", file=sys.stderr)
            for line in _clean_console_lines(ff_stderr_text)[-25:]:
                print(f"          {line}", file=sys.stderr)
        if op_output_text.strip():
            print("      - [opusenc stderr]", file=sys.stderr)
            for line in _clean_console_lines(op_output_text)[-25:]:
                print(f"          {line}", file=sys.stderr)
        raise RuntimeError(
            f"Audio encoding pipeline failed (ffmpeg exit={ff_rc}, opusenc exit={op_proc.returncode})."
        )

    # A non-seekable pipe cannot rewrite its header, and many decoders have no
    # drc_scale option. Suppress only these expected notices and live progress.
    warning_count = 0
    warning_limit = 20
    for line in _clean_console_lines(ff_stderr_text):
        if re.match(r"^\s*(?:size|Lsize|frame)=", line) or line.endswith("unable to rewrite FLAC header."):
            continue
        if "Codec AVOption drc_scale" in line and "has not been used" in line:
            continue
        warning_count += 1
        if warning_count <= warning_limit:
            print(f"      - [ffmpeg] {line}", file=sys.stderr)
    if warning_count > warning_limit:
        print(f"      - ... ({warning_count - warning_limit} more FFmpeg warning line(s) suppressed)", file=sys.stderr)

    for line in _clean_console_lines(op_output_text):
        # Skip raw progress bar lines that might survive
        if re.match(r"^\[[/\\|\-\s]\]\s+\d{2}:\d{2}:", line):
            continue
        print(f"      - [opusenc] {line}")


def convert_audio_track(
    stream_index,
    channels,
    channel_layout,
    source_sample_rate,
    audio_temp_dir,
    source_file,
    downmix_mode,
    bitrate_info,
    norm_i,
    norm_tp,
    no_norm,
    has_soxr,
    duration_sec=None,
    verify=True,
    source_durations=None,
    audio_drc="off",
    audio_restore=(),
    channelmap=None,
):
    """Optionally downmix & normalize an audio stream, pipe it to Opus, then verify it.

    Returns (opus path, output channels, bitrate kbps, verification result or None).
    """
    final_opus = Path(audio_temp_dir) / f"track_{stream_index}_final.opus"

    should_downmix = downmix_mode is not None and channels > 2
    final_channels = 2 if should_downmix else channels
    is_mono = final_channels == 1
    layout_desc = channel_layout or f"{channels}ch"

    layout_filter = channelmap
    if should_downmix:
        layout_filter = build_downmix_filter(channels, channel_layout, downmix_mode, float_headroom=not no_norm)
        print(f"    - Downmix ({downmix_mode}): {layout_desc} -> stereo")
        names = layout_channel_names(channel_layout, channels)
        if names is None:
            fallback = "positional pan" if "pan=" in layout_filter else "generic stereo resampling"
            print(f"      - WARNING: Unknown speaker layout ({layout_desc}), using {fallback}.", file=sys.stderr)
        else:
            dropped = downmix_unmixed_channels(names, downmix_mode)
            if dropped:
                print(f"      - Channels dropped by {downmix_mode} downmix: {', '.join(dropped)}")
        if "firequalizer" in layout_filter:
            selector = "positional c3" if names is None else "LFE channel"
            print(f"      - LFE low-pass: {LFE_LOWPASS_HZ} Hz zero-phase Butterworth ({selector}, delay-compensated)")
    elif channelmap:
        print(f"    - Relabeling {layout_desc} for FLAC/Opus: {channelmap}")
    else:
        print(f"    - Preserving channel layout ({layout_desc})")

    if audio_drc != "off" and final_channels > 2:
        print("    - Skipping --audio-drc for surround output to avoid linking gain to LFE.")
        audio_drc = "off"
    limiter = audio_drc != "off"
    delay_sec = _restore_delay_sec(audio_restore, source_sample_rate)
    if delay_sec:
        print(f"    - Restore lookahead (~{delay_sec * 1000:.0f} ms) compensated via apad+atrim.")

    pre_gain = build_audio_pre_gain_filters(layout_filter, audio_restore, audio_drc, source_sample_rate, has_soxr)
    if pre_gain:
        print(f"      - Pre-gain filters: {','.join(pre_gain)}")

    # Pass 1: loudness measurement (unless --no-norm)
    norm_stats = None
    gain_plan = None
    source_silent = None
    if no_norm:
        print("    - Normalization: disabled (--no-norm)")
    else:
        norm_stats = _measure_loudness(
            source_file=source_file,
            stream_index=stream_index,
            pre_gain_filters=pre_gain,
            is_mono=is_mono,
            duration_sec=duration_sec,
        )
        if norm_stats is not None:
            source_silent = norm_stats["i"] is None
            gain_plan = plan_linear_gain(norm_stats["i"], norm_stats["tp"], norm_i, norm_tp)
            if source_silent:
                print("      - [Norm] Track is silent/near-silent (below the -70 LUFS gate). Skipping gain adjustment.")
            elif gain_plan is None:
                print(
                    "      - [Norm] WARNING: True peak could not be measured. Skipping gain adjustment.",
                    file=sys.stderr,
                )

    if gain_plan is not None:
        dynamics = f"{audio_drc} DRC, peak limiter" if limiter else "LRA preserved"
        print(f"      - [Norm] Pass 2 — linear gain {gain_plan['gain_db']:+.2f} dB ({dynamics})")
        if gain_plan["auto_lowered"]:
            print(
                f"      - [Norm] Target auto-lowered from {norm_i:.1f} to "
                f"{gain_plan['effective_target']:.1f} LUFS to stay "
                f"within {norm_tp:.1f} dBTP "
                f"(would need {gain_plan['needed_gain']:+.2f} dB, peak headroom allows "
                f"{gain_plan['max_linear_gain']:+.2f} dB)."
            )
        print(
            f"      - [Norm] Expected output: I={gain_plan['effective_target']:.1f} LUFS, "
            f"TP={gain_plan['expected_tp']:.1f} dBTP, LRA={_fmt_level(norm_stats['lra'], 'LU')}"
        )
    elif should_downmix and downmix_mode == "lfe" and not no_norm:
        # No gain follows, so the '=' pan could exceed 0 dBFS: renormalize instead.
        safe_mix = build_downmix_filter(channels, channel_layout, downmix_mode, float_headroom=False)
        pre_gain = build_audio_pre_gain_filters(safe_mix, audio_restore, audio_drc, source_sample_rate, has_soxr)
        print("      - [Norm] No linear gain will be applied. Using the renormalized '<' pan.")

    # Pass 2 (or single-pass when --no-norm): filtergraph -> 48 kHz FLAC pipe -> opusenc
    af_parts = pre_gain.copy()
    if gain_plan is not None and gain_plan["gain_db"] != 0.0:
        af_parts.append(f"volume={gain_plan['gain_db']:.4f}dB")
    if limiter:
        limit = min(1.0, max(0.0625, 10 ** (norm_tp / 20)))
        af_parts.append(f"alimiter=limit={limit:.10g}:attack=5:release=50:level=false:latency=true")
    af_parts.append("aformat=sample_fmts=s32:sample_rates=48000")

    bitrate_kbps = get_opus_bitrate_kbps(final_channels)
    print(f"    - Streaming directly to Opus ({bitrate_kbps}k VBR, {final_channels}ch)...")
    print(f"      - Source: {bitrate_info} ({source_sample_rate} Hz) -> Destination: Opus {bitrate_kbps}k ({final_channels}ch)")
    print(f"      - Pass 2 filter: {','.join(af_parts)}")

    stats_args = ["-stats", "-stats_period", "0.25"] if tty_stream() else ["-nostats"]
    ffmpeg_cmd = [
        "ffmpeg", "-hide_banner", "-nostdin",
        "-v", "warning",
        *stats_args,
        "-drc_scale", "0",
        "-i", str(source_file),
        "-map", f"0:{stream_index}",
        "-map_metadata", "-1",
        "-af", ",".join(af_parts),
        "-ar", "48000",
        "-c:a", "flac",
        "-compression_level", "0",
        "-frame_size", "4096",
        "-bits_per_raw_sample", "24",
        "-fflags", "+bitexact",
        "-f", "flac",
        "-",
    ]
    opusenc_cmd = [
        "opusenc",
        "--vbr",
        "--bitrate", str(bitrate_kbps),
        "--discard-comments",
        "--discard-pictures",
        "-",
        str(final_opus),
    ]

    _pipe_ffmpeg_to_opusenc(
        ffmpeg_cmd=ffmpeg_cmd,
        opusenc_cmd=opusenc_cmd,
        duration_sec=duration_sec,
    )

    if source_sample_rate != 48000:
        if patch_opus_input_sample_rate(final_opus, source_sample_rate):
            print(
                f"      - [Header] Tagged OpusHead Input Sample Rate = {source_sample_rate} Hz "
                "(encoded natively at 48000 Hz, single resample)"
            )

    verification = None
    if verify:
        verification = verify_opus_track(
            final_opus,
            is_mono=is_mono,
            norm_tp=norm_tp,
            expected_i=gain_plan["effective_target"] if gain_plan is not None else None,
            source_silent=source_silent,
            source_durations=source_durations or [],
            limiter=limiter,
            duration_sec=duration_sec,
        )

    return final_opus, final_channels, bitrate_kbps, verification


def print_verification_summary(audio_plan):
    """Per-file table of post-Opus measurements and any warnings (encoded tracks only)."""
    verified = [item for item in audio_plan if item.get("verification") is not None]
    if not verified:
        return
    print("    - Verification Summary (post-Opus, EBU R128):")
    for item in verified:
        ver = item["verification"]
        dur = ver["duration"]
        dur_text = f"{dur:.3f} s" if dur is not None else "unknown"
        status = "OK" if not ver["warnings"] else f"{len(ver['warnings'])} WARNING(S)"
        print(
            f"      - {item['desc']}: I={_fmt_level(ver['i'], 'LUFS')} | "
            f"TP={_fmt_level(ver['tp'], 'dBTP')} | LRA={_fmt_level(ver['lra'], 'LU')} | "
            f"duration={dur_text} -> {status}"
        )
        for warning in ver["warnings"]:
            print(f"          !!! {warning}")


def audio_verification_status(audio_plan, verify):
    """One-line audio/verification status for the per-file console summary and batch summary."""
    encoded = [item for item in audio_plan if item.get("kind") == "encode"]
    remuxed = len(audio_plan) - len(encoded)
    incompatible = [item["incompatible"] for item in audio_plan if item.get("incompatible")]
    reason = f" (Opus-incompatible: {', '.join(incompatible)})" if incompatible else ""
    remux_text = f", {remuxed} remuxed{reason}" if remuxed else ""
    if not audio_plan:
        return "no audio tracks"
    if not encoded:
        return f"{remuxed} track(s) remuxed{reason} (no Opus encode)"
    if not verify:
        return f"{len(encoded)} Opus track(s){remux_text}, not verified (--no-verify)"
    warning_count = sum(len((item.get("verification") or {}).get("warnings") or []) for item in encoded)
    if warning_count:
        return f"{len(encoded)} Opus track(s){remux_text}, {warning_count} verification WARNING(S) — see log"
    return f"{len(encoded)} Opus track(s){remux_text}, verified OK"


def print_batch_summary(batch_results):
    """End-of-run summary: one line per processed file (status + audio verification)."""
    if not batch_results:
        return
    print("\n=== Batch Summary ===")
    for name, status in batch_results:
        print(f" {name}: {status}")


def process_audio_tracks(
    source_file,
    audio_temp_dir,
    downmix_mode,
    norm_i,
    norm_tp,
    no_norm=False,
    has_soxr=False,
    verify=True,
    audio_drc="off",
    audio_restore=(),
):
    """Plan remuxes and Opus encodes, honoring requested processing and speaker layout.

    Encoded tracks are re-measured after opusenc unless verify is False; each encode
    entry of the returned plan carries its 'verification' result (or None).
    """
    probe = ffprobe_json(source_file)
    mkv = mkvmerge_identify(source_file)
    mkv_audio = [t for t in mkv.get("tracks", []) if t.get("type") == "audio"]
    plan = []
    audio_i = 0
    print("--- Starting Audio Processing ---")
    if downmix_mode:
        print(f"    - Audio downmix: enabled ({downmix_mode}, applies to all audio tracks with >2ch)")
    else:
        print("    - Audio downmix: disabled (preserving original channel layouts)")
    if no_norm:
        print("    - Loudness normalization: disabled (--no-norm)")
    else:
        processing = "pure linear gain" if audio_drc == "off" else f"DRC ({audio_drc}) + linear gain + limiter"
        print(
            f"    - Loudness normalization: I={norm_i} LUFS, TP={norm_tp} dBTP "
            f"(two-pass EBU R128, {processing}; target auto-lowered if peaks require)"
        )
    print(f"    - Post-encode verification: {'enabled' if verify else 'disabled (--no-verify)'}")

    for stream in probe.get("streams", []):
        if stream.get("codec_type") != "audio":
            continue
        idx = int(stream["index"])
        codec = (stream.get("codec_name") or "unknown").lower()
        channels = int(stream.get("channels") or 2)
        channel_layout = str(stream.get("channel_layout") or "")
        sample_rate = extract_stream_sample_rate(stream)

        mkv_track = None
        for t in mkv_audio:
            if t.get("properties", {}).get("stream_id") == idx:
                mkv_track = t
                break
        if mkv_track is None and audio_i < len(mkv_audio):
            mkv_track = mkv_audio[audio_i]
        audio_i += 1
        props = (mkv_track or {}).get("properties") or {}
        mkv_id = (mkv_track or {}).get("id")
        language = extract_track_language(props, stream)
        title = str(props.get("track_name") or "")
        delay = extract_track_delay_ms(props)
        bitrate = extract_stream_bitrate_label(stream, props)
        duration_sec = extract_track_duration_sec(stream, props, mkv)
        track_duration_sec = extract_track_duration_sec(stream, props, mkv, track_only=True)

        layout_str = f"{channels}ch ({channel_layout})" if channel_layout else f"{channels}ch"
        track_info = (
            f"Audio Stream #{idx} "
            f"(TID: {mkv_id}, Codec: {codec}, Bitrate: {bitrate}, "
            f"Channels: {layout_str}, Rate: {sample_rate} Hz)"
        )
        if title:
            track_info += f", Title: '{title}'"
        if language != "und":
            track_info += f", Language: {language}"
        if delay != 0:
            track_info += f", Delay: {delay}ms"
        print(f"Processing {track_info}")

        downmix = downmix_mode is not None and channels > 2
        track_drc = audio_drc
        channelmap = None
        output_layout = "stereo" if downmix else channel_layout
        if not downmix and channels > 2:
            if track_drc != "off":
                print("    - Skipping --audio-drc for surround output to avoid linking gain to LFE.")
                track_drc = "off"
            action, output_layout, channelmap = plan_opus_surround_layout(channel_layout, channels)
            if action == "remux" or (action == "unknown" and codec in REMUX_CODECS):
                if action == "remux":
                    reason = f"{layout_str} is incompatible with Opus mapping family 1."
                else:
                    reason = f"{codec.upper()} {layout_str} speaker layout is unreported or unknown."
                    if audio_restore:
                        reason += " Cannot safely re-encode for restoration."
                print(
                    f"    - WARNING: {reason} Remuxing the original track untouched, bypassing audio filters.",
                    file=sys.stderr,
                )
                if mkv_id is None:
                    raise RuntimeError(f"No mkvmerge track ID to safely remux audio stream #{idx}.")
                entry = {"kind": "remux", "mkv_id": str(mkv_id)}
                if action == "remux":
                    entry["incompatible"] = layout_str
                plan.append(entry)
                continue
            if action == "unknown":
                print(f"    - WARNING: Unknown {layout_str} speaker order. Cannot confirm Opus mapping.", file=sys.stderr)

        keep_as_is = codec in REMUX_CODECS and not downmix and mkv_id is not None
        if keep_as_is and not audio_restore and track_drc == "off":
            print(f"    - Remux (keeping original {codec.upper()} {bitrate}), skip re-encode")
            plan.append({"kind": "remux", "mkv_id": str(mkv_id)})
        else:
            bitrate_info = f"{codec.upper()} {bitrate}"
            if keep_as_is:
                print(f"    - Re-encoding {codec.upper()} to apply requested audio filters "
                      f"(DRC={track_drc}, restore={','.join(audio_restore) or 'none'}).")
            else:
                print(f"    - Re-encoding '{codec}' to Opus")
            opus_path, out_channels, _, verification = convert_audio_track(
                stream_index=idx,
                channels=channels,
                channel_layout=channel_layout,
                source_sample_rate=sample_rate,
                audio_temp_dir=audio_temp_dir,
                source_file=source_file,
                downmix_mode=downmix_mode,
                bitrate_info=bitrate_info,
                norm_i=norm_i,
                norm_tp=norm_tp,
                no_norm=no_norm,
                has_soxr=has_soxr,
                duration_sec=duration_sec,
                verify=verify,
                audio_drc=track_drc,
                audio_restore=audio_restore,
                channelmap=channelmap,
                source_durations=source_duration_candidates(track_duration_sec, delay),
            )
            plan.append({
                "kind": "encode",
                "path": opus_path,
                "layout": output_layout,
                "verification": verification,
                "desc": (
                    f"Stream #{idx} (TID {mkv_id}) {codec} {channel_layout or f'{channels}ch'} "
                    f"-> Opus {out_channels}ch"
                ),
                "language": language,
                "title": title,
                "delay": delay,
                "default": bool(props.get("default_track", False)),
                "forced": bool(props.get("forced_track", False)),
                "enabled": props.get("enabled_track"),
                "hearing_impaired": props.get("flag_hearing_impaired"),
                "visual_impaired": props.get("flag_visual_impaired"),
                "text_descriptions": props.get("flag_text_descriptions"),
                "commentary": props.get("flag_commentary"),
                "original": props.get("flag_original"),
            })
    print_verification_summary(plan)
    print("--- Finished Audio Processing ---")
    return plan


def _audio_starts(path):
    streams = ffprobe_json(path)["streams"]
    video = next((s for s in streams if s.get("codec_type") == "video"
                  and not s.get("disposition", {}).get("attached_pic")), {})
    video_start = _finite_float(video.get("start_time"), None)
    audio = []
    for stream in streams:
        if stream.get("codec_type") == "audio":
            start = _finite_float(stream.get("start_time"), None)
            offset = start - video_start if start is not None and video_start is not None else None
            audio.append((stream, offset))
    return audio


def verify_final_mkv(source, muxed, audio_plan, downmix_mode):
    """Check stream headers only. A resumed mux may have no in-memory audio plan."""
    warnings = []
    try:
        original = _audio_starts(source)
        final = _audio_starts(muxed)
        if len(final) != len(original):
            warnings.append(f"Expected {len(original)} audio streams, found {len(final)}.")
        for i, ((src, before), (dst, after)) in enumerate(zip(original, final)):
            label = f"Audio #{i + 1}"
            channels = int(src["channels"])
            layout = src.get("channel_layout")
            if downmix_mode and channels > 2:
                channels, layout = 2, "stereo"
            elif audio_plan is not None:
                layout = audio_plan[i].get("layout", layout)
            elif channels > 2 and src.get("codec_name") not in REMUX_CODECS:
                _, layout, _ = plan_opus_surround_layout(layout, channels)

            actual = dst.get("channel_layout")
            if dst.get("channels") != channels:
                warnings.append(f"{label} expected {channels}ch, found {dst.get('channels')}ch.")
            elif layout_channel_names(layout) and layout_channel_names(layout) != layout_channel_names(actual):
                warnings.append(f"{label} expected {layout}, found {actual or 'unknown layout'}.")
            if before is None or after is None:
                warnings.append(f"{label} cannot compare A/V starts (missing timestamp).")
            # Allow for Opus pre-skip and Matroska timestamp rounding.
            elif abs(after - before) > 0.050:
                warnings.append(f"{label} A/V offset changed from {before:+.3f}s to {after:+.3f}s.")
    except Exception as exc:
        warnings.append(f"Could not complete final stream check ({exc}).")
    for warning in warnings:
        print(f"    - [Final MKV] WARNING: {warning}", file=sys.stderr)
    if not warnings:
        print("    - [Final MKV] Audio stream count, layouts and relative A/V starts OK.")
    return warnings


def mux_final(dest, encoded_video, source_file, audio_plan, clean_fonts=True, work_dir=None):
    """av1an video only + audio in source order + source subs/chapters.

    Default: drop font attachments not referenced by remaining ASS/SSA.
    Matching ignores case, spaces, hyphens, and underscores. Every face in a
    collection is checked, including variable-font instances. Unreadable fonts
    stay. Kept attachments are copied straight from the source by ID, so their
    names, MIME types, descriptions, and UIDs stay intact. Non-font attachments
    stay. --nofontsclean copies every attachment.
    """
    extra = [
        "--no-video", "--no-subtitles", "--no-attachments",
        "--no-chapters", "--no-global-tags",
    ]
    source_tail = ["--no-video", "--no-audio"]
    if clean_fonts:
        kept_ids = fonts_to_keep(source_file, work_dir)
        if kept_ids is not None:
            if kept_ids:
                source_tail += ["--attachments", ",".join(map(str, sorted(kept_ids)))]
            else:
                source_tail.append("--no-attachments")
    args = [
        "mkvmerge", "-o", str(dest),
        "--title", "",
        "--track-name", "0:",
        "--no-audio", "--no-subtitles", "--no-attachments", "--no-chapters",
        str(encoded_video),
    ]
    for item in audio_plan:
        if item["kind"] == "remux":
            args += extra + ["--audio-tracks", item["mkv_id"], str(source_file)]
        else:
            args += ["--language", f"0:{item['language']}"]
            args += ["--track-name", f"0:{item.get('title') or ''}"]
            args += ["--default-track-flag", f"0:{1 if item.get('default') else 0}"]
            args += ["--forced-display-flag", f"0:{1 if item.get('forced') else 0}"]
            if item.get("enabled") is not None:
                args += ["--track-enabled-flag", f"0:{1 if item['enabled'] else 0}"]
            if item.get("hearing_impaired") is not None:
                args += ["--hearing-impaired-flag", f"0:{1 if item['hearing_impaired'] else 0}"]
            if item.get("visual_impaired") is not None:
                args += ["--visual-impaired-flag", f"0:{1 if item['visual_impaired'] else 0}"]
            if item.get("text_descriptions") is not None:
                args += ["--text-descriptions-flag", f"0:{1 if item['text_descriptions'] else 0}"]
            if item.get("commentary") is not None:
                args += ["--commentary-flag", f"0:{1 if item['commentary'] else 0}"]
            if item.get("original") is not None:
                args += ["--original-flag", f"0:{1 if item['original'] else 0}"]
            if item.get("delay"):
                args += ["--sync", f"0:{item['delay']}"]
            args.append(str(item["path"]))
    args += source_tail + [str(source_file)]
    print("Assembling final file with mkvmerge...")
    print(f"    - mkvmerge: {' '.join(args)}")
    dest_path = Path(dest)
    dest_path.unlink(missing_ok=True)
    proc = None
    try:
        proc = subprocess.Popen(
            args,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        raw_output = proc.stdout.read()
        returncode = proc.wait()
    except BaseException:
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=3)
            except Exception:
                try:
                    proc.kill()
                    proc.wait()
                except OSError:
                    pass
        # Ctrl+C: never leave a half-written file that resume would reuse.
        dest_path.unlink(missing_ok=True)
        raise

    for line in _clean_console_lines(raw_output):
        # Skip noisy percentage-only progress lines in the log
        if line.startswith("Progress:"):
            continue
        print(f"    - [mkvmerge] {line}")

    if returncode not in (0, 1) or not file_is_usable(dest_path):
        dest_path.unlink(missing_ok=True)
        if returncode not in (0, 1):
            raise RuntimeError(f"mkvmerge failed (exit {returncode})")
        raise RuntimeError(f"mkvmerge produced an empty file: {dest_path}")
    if returncode == 1:
        print("    - mkvmerge finished with warnings (exit code 1 — output is complete).")


FONT_MIME_MARKERS = ("font", "truetype", "opentype", "sfnt")
FONT_EXTENSIONS = {".ttf", ".otf", ".ttc", ".otc", ".tte", ".dfont", ".woff", ".woff2"}


def is_font_attachment(att):
    mime = str(att.get("content_type") or "").lower()
    if any(marker in mime for marker in FONT_MIME_MARKERS):
        return True
    suffix = Path(str(att.get("file_name") or "")).suffix.lower()
    return suffix in FONT_EXTENSIONS


def _remember_font_name(bucket, name):
    if name:
        bucket.setdefault(name.casefold(), name)


def log_font_clean(kept, dropped, missing):
    """One encode-log line per list. Names are separated with '; '.

    Commas appear in real font names, so they are not the delimiter.
    """
    for label, bucket in (("kept", kept), ("dropped", dropped), ("missing", missing)):
        names = sorted(bucket.values(), key=str.casefold)
        shown = "; ".join(names) if names else "(none)"
        print(f"    - FONT_CLEAN {label}: {shown}")


_FONT_NAME_IDS = (1, 2, 4, 6, 16, 17)
_ASS_STYLE_SECTIONS = {"[v4+ styles]", "[v4 styles]", "[v4++ styles]"}
_ASS_OVERRIDE_BLOCK = re.compile(r"\{([^}]*)\}")
_ASS_FN_TAG = re.compile(r"\\fn([^\\}]+)")


def normalize_font_key(name):
    """Compare font names ignoring case, spaces, hyphens, and underscores.

    A leading @ is the ASS marker for vertical text and is not part of the
    family name. Only one leading marker is removed.
    """
    text = name.strip().replace("\ufeff", "").replace("\x00", "")
    if text.startswith("@") or text.startswith("\uff20"):
        text = text[1:].strip()
    return "".join(ch for ch in text.casefold() if not ch.isspace() and ch not in "-_")


def _read_text(path):
    raw = Path(path).read_bytes()
    if raw.startswith(b"\xff\xfe") or raw.startswith(b"\xfe\xff"):
        return raw.decode("utf-16", errors="ignore")
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw.decode("utf-8-sig", errors="ignore")
    return raw.decode("utf-8", errors="ignore")


def read_ass_font_names(ass_path):
    """Fonts requested by Style lines and inline \\fn tags, in original spelling.

    Names come from every [V4 Styles] / [V4+ Styles] / [V4++ Styles] line and
    from every \\fn override inside {...} blocks in [Events], including Comment
    lines. The caller strips a leading @ when matching.
    """
    fonts = set()
    in_styles = False
    in_events = False
    fontname_idx = -1

    for raw_line in _read_text(ass_path).splitlines():
        line = raw_line.strip()
        if not line or line.startswith(";"):
            continue
        if line.startswith("["):
            header = line.lower()
            in_styles = header in _ASS_STYLE_SECTIONS
            in_events = header == "[events]"
            fontname_idx = -1
            continue
        if in_styles:
            lowered = line.lower()
            if lowered.startswith("format:"):
                columns = [part.strip().lower() for part in line.split(":", 1)[1].split(",")]
                fontname_idx = columns.index("fontname") if "fontname" in columns else -1
            elif lowered.startswith("style:") and fontname_idx != -1:
                columns = [part.strip() for part in line.split(":", 1)[1].split(",")]
                if len(columns) > fontname_idx and columns[fontname_idx]:
                    fonts.add(columns[fontname_idx])
        elif in_events:
            # Override tags only work inside {...}; a \fn in the plain text
            # is shown literally and requests no font.
            for block in _ASS_OVERRIDE_BLOCK.findall(line):
                for match in _ASS_FN_TAG.findall(block):
                    name = match.strip()
                    if name:
                        fonts.add(name)
    return fonts


def _clean_font_name(text):
    if not text:
        return None
    cleaned = text.replace("\x00", "").replace("\ufeff", "").strip()
    if not cleaned or len(cleaned) > 512:
        return None
    if "\n" in cleaned or "\r" in cleaned:
        return None
    return cleaned


def _name_strings(font, name_id):
    if not isinstance(name_id, int) or name_id <= 0 or name_id == 0xFFFF:
        return []
    if "name" not in font:
        return []
    found = []
    seen = set()
    for record in font["name"].names:
        if record.nameID != name_id:
            continue
        try:
            text = _clean_font_name(record.toUnicode())
        except Exception:
            continue
        if text and text not in seen:
            seen.add(text)
            found.append(text)
    return found


def _combine_font_names(names, families, subfamilies):
    for family in families:
        for subfamily in subfamilies:
            if family.casefold() == subfamily.casefold():
                continue
            names.add(f"{family} {subfamily}")


def _display_name_score(record):
    """Prefer the English full name, then typographic family, then family."""
    if record.nameID not in (1, 4, 16):
        return None
    score = {4: 300, 16: 200, 1: 100}[record.nameID]
    platform = getattr(record, "platformID", None)
    lang = getattr(record, "langID", None)
    if platform == 3 and lang == 0x409:
        score += 30
    elif platform == 3:
        score += 20
    elif platform == 1 and lang in (0, 0x409):
        score += 10
    return score


def _face_match_names(font):
    """Names one face can be requested by, plus the best log name and its score.

    Matching uses the family, subfamily, full name, PostScript name, and
    typographic family/subfamily in every language, plus family + subfamily
    and each variable-font named instance.
    """
    by_id = {name_id: _name_strings(font, name_id) for name_id in _FONT_NAME_IDS}
    names = set()
    for values in by_id.values():
        names.update(values)

    legacy_family = by_id[1]
    legacy_sub = by_id[2]
    typo_family = by_id[16]
    typo_sub = by_id[17]
    _combine_font_names(names, legacy_family, legacy_sub)
    _combine_font_names(names, typo_family, typo_sub)
    _combine_font_names(names, legacy_family, typo_sub)
    _combine_font_names(names, typo_family, legacy_sub)

    families = []
    for family in legacy_family + typo_family:
        if family not in families:
            families.append(family)

    if "fvar" in font:
        for instance in font["fvar"].instances:
            styles = _name_strings(font, instance.subfamilyNameID)
            for style in styles:
                names.add(style)
                for family in families:
                    names.add(f"{family} {style}")
            ps_id = getattr(instance, "postscriptNameID", 0xFFFF)
            for ps_name in _name_strings(font, ps_id):
                names.add(ps_name)

    display = None
    best = -1
    if "name" in font:
        for record in font["name"].names:
            score = _display_name_score(record)
            if score is None or score <= best:
                continue
            try:
                text = _clean_font_name(record.toUnicode())
            except Exception:
                continue
            if text:
                best = score
                display = text
    return {name for name in names if name.strip()}, display, best


def _open_font_faces(path):
    """Return (closable, faces) for a single font or a collection.

    .ttc/.otc files start with 'ttcf' and hold more than one face. Reading
    only face 0 drops later faces that the subtitles actually use.
    """
    from fontTools.ttLib import TTCollection, TTFont

    with Path(path).open("rb") as handle:
        header = handle.read(4)
    if header == b"ttcf":
        collection = TTCollection(str(path), lazy=True)
        return collection, list(collection.fonts)
    font = TTFont(str(path), lazy=True)
    return font, [font]


def _short_error(exc):
    text = str(exc).strip().splitlines()
    message = text[0] if text else exc.__class__.__name__
    if len(message) > 200:
        return message[:197] + "..."
    return message


def _collect_font_names(path):
    """Read every face. Raise if the file yields no names at all.

    Returns (names, display name or None, partial error or None).
    """
    opener, faces = _open_font_faces(path)
    try:
        if not faces:
            raise RuntimeError("no faces in font file")
        names = set()
        failures = []
        display = None
        best = -1
        for index, face in enumerate(faces):
            try:
                face_names, face_display, face_score = _face_match_names(face)
            except Exception as exc:
                failures.append(f"face {index}: {_short_error(exc)}")
                continue
            names.update(face_names)
            if face_display and face_score > best:
                best = face_score
                display = face_display
        if not names:
            detail = "; ".join(failures) if failures else "no readable font names"
            raise RuntimeError(detail)
        partial = "; ".join(failures) if failures else None
        return names, display, partial
    finally:
        close = getattr(opener, "close", None)
        if close is not None:
            close()


def _file_sha256(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


class _FontInfo:
    def __init__(self, file_name, attachment_id, order):
        self.file_name = file_name
        self.attachment_id = attachment_id
        self.order = order
        self.names = set()
        self.display = None
        self.content_hash = None
        self.problem = None
        self.partial_error = None


class _FontPlan:
    def __init__(self, decisions, warnings, unmatched):
        self.decisions = decisions
        self.warnings = warnings
        self.unmatched = unmatched

    @property
    def keep_count(self):
        return sum(1 for _order, action, _reason in self.decisions if action == "keep")

    @property
    def remove_count(self):
        return sum(1 for _order, action, _reason in self.decisions if action == "remove")


def _unique_requested(requested):
    seen = set()
    ordered = []
    for raw in requested:
        text = raw.strip()
        if not text or text in seen:
            continue
        seen.add(text)
        ordered.append(text)
    ordered.sort(key=lambda item: (normalize_font_key(item), item.casefold(), item))
    return ordered


def _match_labels(keys, requested_by_key):
    labels = []
    seen = set()
    for key in sorted(keys & requested_by_key.keys()):
        for label in requested_by_key[key]:
            if label not in seen:
                seen.add(label)
                labels.append(label)
    return labels


def _display_font_name(name):
    """Drop one leading ASS vertical-text marker for the match reason."""
    text = name.strip()
    if text.startswith("@") or text.startswith("\uff20"):
        return text[1:].strip()
    return text


def _format_match_reason(labels):
    shown_labels = []
    seen = set()
    for label in labels:
        display = _display_font_name(label)
        if display and display not in seen:
            seen.add(display)
            shown_labels.append(display)
    shown = ", ".join(f'"{label}"' for label in shown_labels[:4])
    extra = len(shown_labels) - 4
    if extra > 0:
        shown += f" and {extra} more"
    noun = "font" if len(shown_labels) == 1 else "fonts"
    return f"matches requested {noun} {shown}"


def _decide_fonts(fonts, requested, keep_unused=False, unused_reason="not used by any subtitle"):
    """Choose keep or remove for each font.

    A font is kept when any face matches a requested name, when its file name
    matches, or when its contents could not be read. Byte-identical fonts are
    collapsed to the earliest attachment. Files whose names differ only by
    case but whose bytes differ are both kept and reported.

    Each decision is (order, action, reason).
    """
    unique_requested = _unique_requested(requested)
    requested_by_key = {}
    for label in unique_requested:
        key = normalize_font_key(label)
        if not key:
            continue
        requested_by_key.setdefault(key, [])
        if label not in requested_by_key[key]:
            requested_by_key[key].append(label)

    font_keys = {}
    for font in fonts:
        keys = set()
        candidates = set(font.names)
        # The file name is only a hint after the font itself was readable.
        if not font.problem:
            stem = Path(font.file_name).stem
            if stem:
                candidates.add(stem)
        for name in candidates:
            key = normalize_font_key(name)
            if key:
                keys.add(key)
        font_keys[font.order] = keys

    actions = {}
    warnings = []
    for font in fonts:
        labels = _match_labels(font_keys[font.order], requested_by_key)
        # An unreadable file is kept even when its name looks like a match.
        if font.problem:
            actions[font.order] = (
                "keep",
                f"WARNING: could not read font ({font.problem}); keeping it",
            )
        elif labels:
            actions[font.order] = ("keep", _format_match_reason(labels))
            if font.partial_error:
                warnings.append(
                    f'"{font.file_name}" matched a subtitle font, but face '
                    f"reading was incomplete ({font.partial_error})"
                )
        elif font.partial_error:
            actions[font.order] = (
                "keep",
                "WARNING: could not read every face "
                f"({font.partial_error}); keeping it",
            )
        elif keep_unused:
            actions[font.order] = ("keep", unused_reason)
        else:
            actions[font.order] = ("remove", unused_reason)

    by_filename = {}
    for font in fonts:
        by_filename.setdefault(font.file_name.casefold(), []).append(font)
    for group in by_filename.values():
        if len(group) < 2:
            continue
        hashes = {font.content_hash for font in group if font.content_hash}
        if len(hashes) > 1:
            quoted = " and ".join(f'"{font.file_name}"' for font in group)
            warnings.append(
                f"{quoted} differ only by case but their contents differ; "
                "not treating them as duplicates"
            )

    by_hash = {}
    for font in fonts:
        action, _reason = actions[font.order]
        if action == "keep" and font.content_hash:
            by_hash.setdefault(font.content_hash, []).append(font)
    for group in by_hash.values():
        if len(group) < 2:
            continue
        group.sort(key=lambda font: font.order)
        primary = group[0]
        for duplicate in group[1:]:
            actions[duplicate.order] = (
                "remove",
                f'duplicate of "{primary.file_name}" (identical content)',
            )

    covered = set()
    for font in fonts:
        covered.update(font_keys[font.order] & requested_by_key.keys())
    unmatched = [
        label
        for label in unique_requested
        if normalize_font_key(label) and normalize_font_key(label) not in covered
    ]
    decisions = [
        (font.order, actions[font.order][0], actions[font.order][1]) for font in fonts
    ]
    return _FontPlan(decisions, warnings, unmatched)


def _font_log_name(font):
    """Encode-log name: full name, not the attachment filename."""
    if font.display:
        return font.display
    if font.names:
        return sorted(font.names, key=str.casefold)[0]
    return f"(unreadable: {font.file_name or 'font'})"


def _extract_attachment(source_file, attachment_id, dest):
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.unlink(missing_ok=True)
    result = _run_mkv_tool(
        ["mkvextract", "attachments", str(source_file), f"{attachment_id}:{dest}"]
    )
    if _mkv_tool_failed(result) or not dest.is_file():
        raise RuntimeError(_mkv_tool_error(result, "mkvextract failed"))


def _extract_fonts(source_file, attachments, work):
    """Extract font attachments. Returns attachment ID -> file, or -> error text.

    One mkvextract call handles all of them. If that call fails (including
    hitting an OS command-line length limit on files with many fonts), each
    attachment is retried on its own, so one bad attachment only affects
    itself.
    """
    dests = {int(item["id"]): work / f"att_{int(item['id'])}" for item in attachments}
    if not dests:
        return {}
    work.mkdir(parents=True, exist_ok=True)
    try:
        result = _run_mkv_tool(
            ["mkvextract", "attachments", str(source_file)]
            + [f"{attachment_id}:{dest}" for attachment_id, dest in dests.items()]
        )
    except OSError:
        result = None
    if (
        result is not None
        and not _mkv_tool_failed(result)
        and all(dest.is_file() for dest in dests.values())
    ):
        return dict(dests)
    extracted = {}
    for attachment_id, dest in dests.items():
        try:
            _extract_attachment(source_file, attachment_id, dest)
            extracted[attachment_id] = dest
        except RuntimeError as exc:
            extracted[attachment_id] = _short_error(exc)
    return extracted


def _inspect_attached_font(info, dest):
    try:
        info.content_hash = _file_sha256(dest)
    except OSError as exc:
        info.problem = _short_error(exc)
        return info
    try:
        names, display, partial = _collect_font_names(dest)
    except Exception as exc:
        info.problem = _short_error(exc)
        return info
    info.names = names
    info.display = display
    info.partial_error = partial
    return info


def _ass_tracks(info):
    tracks = []
    for track in info.get("tracks") or []:
        if track.get("type") != "subtitles":
            continue
        props = track.get("properties") or {}
        blob = f"{props.get('codec_id') or ''} {track.get('codec') or ''}"
        if "S_TEXT/ASS" in blob or "S_TEXT/SSA" in blob or "SubStationAlpha" in blob:
            tracks.append(track)
    return tracks


def _track_label(track):
    props = track.get("properties") or {}
    label = f"Track {track.get('id')}"
    name = props.get("track_name") or ""
    if name:
        label += f" – {name}"
    return label + f" [{props.get('language') or 'und'}]"


def _ensure_work_dir(work_dir):
    path = Path(work_dir)
    path.mkdir(parents=True, exist_ok=True)
    return path


def collect_referenced_fonts(source_file, info, work_dir=None):
    """ASS/SSA font names.

    Returns (spellings, error or None, has_ass_tracks). On error the spelling
    list is empty and the caller keeps every font.
    """
    ass_tracks = _ass_tracks(info)
    if not ass_tracks:
        return [], None, False
    base_dir = _ensure_work_dir(work_dir) if work_dir else None
    with tempfile.TemporaryDirectory(prefix="subtitle_ass_", dir=base_dir) as tmp:
        temp_dir = Path(tmp)
        extract = ["mkvextract", "tracks", str(source_file)]
        ass_files = []
        for track in ass_tracks:
            out_ass = temp_dir / f"track_{track['id']}.ass"
            extract.append(f"{track['id']}:{out_ass}")
            ass_files.append(out_ass)
        print(f"    - Font cleaner: reading {len(ass_tracks)} ASS/SSA track(s)...")
        result = _run_mkv_tool(extract)
        if _mkv_tool_failed(result) or any(not path.is_file() for path in ass_files):
            message = _mkv_tool_error(result, "could not extract subtitles")
            print(f"      Warning: {message}")
            return [], message, True
        requested = []
        for track, ass_file in zip(ass_tracks, ass_files):
            try:
                found = read_ass_font_names(ass_file)
            except OSError as exc:
                message = _short_error(exc)
                print(f"      Warning: {message}")
                return [], message, True
            print(f"      - {_track_label(track)}: {len(found)} font(s) referenced")
            requested.extend(sorted(found))
    shown = _unique_requested(requested)
    print(f"    - Fonts referenced by subtitles: {'; '.join(shown) if shown else '(none)'}")
    return requested, None, True


def _missing_font_names(labels):
    missing = {}
    for label in labels:
        _remember_font_name(missing, label)
    return missing


def fonts_to_keep(source_file, work_dir=None):
    """Attachment IDs to keep, or None when every attachment should be copied.

    A font stays when any face matches a subtitle name, when its filename
    matches, or when the file cannot be read. Names match with case, spaces,
    hyphens, and underscores ignored, and one leading @ removed. Every face
    in a collection is read, including variable-font instances. Byte-identical
    copies are kept once. Other attachments are always kept.

    Kept attachments are selected by ID straight from the source file via
    mkvmerge --attachments, so their names, MIME types, descriptions, and UIDs
    stay intact. None means the caller copies every source attachment
    unchanged (when there are no font attachments, or fonttools is missing).
    An empty list means all attachments are unused fonts and should be dropped.

    Prints FONT_CLEAN lines for the encode log: kept and dropped use the font's
    full name, missing uses the name written in the subtitles.
    """
    info = mkvmerge_identify(source_file)
    attachments = info.get("attachments") or []
    font_atts = [item for item in attachments if is_font_attachment(item)]
    font_ids = {id(item) for item in font_atts}
    other_atts = [item for item in attachments if id(item) not in font_ids]
    if not font_atts:
        print("    - Font cleaner: no font attachments.")
        requested, subtitle_error, _has_ass = collect_referenced_fonts(
            source_file, info, work_dir,
        )
        if subtitle_error:
            print(f"    - Font cleaner: subtitles could not be read ({subtitle_error}).")
            log_font_clean({}, {}, {})
        else:
            log_font_clean({}, {}, _missing_font_names(_unique_requested(requested)))
        return None
    if not fonttools_available():
        print(
            "    - Font cleanup could not be completed because fonttools is missing. "
            "Keeping every font attachment."
        )
        print("      Arch: sudo pacman -S python-fonttools    Else: pip install fonttools")
        print("    - FONT_CLEAN skipped: fonttools missing")
        return None

    base_dir = _ensure_work_dir(work_dir) if work_dir else None
    with tempfile.TemporaryDirectory(prefix="subtitle_fonts_", dir=base_dir) as tmp:
        temp_dir = Path(tmp)
        requested, subtitle_error, has_ass = collect_referenced_fonts(
            source_file, info, temp_dir,
        )
        keep_unused = subtitle_error is not None
        if subtitle_error:
            unused_reason = (
                f"WARNING: subtitles could not be read ({subtitle_error}); keeping it"
            )
            print(
                f"    - Font cleaner: subtitles could not be read ({subtitle_error}); "
                "keeping every font."
            )
        elif not has_ass:
            unused_reason = "not used by any subtitle"
            print("    - Font cleaner: no ASS/SSA tracks; font attachments are unused.")
        elif not requested:
            unused_reason = "not used by any subtitle"
            print("    - Font cleaner: subtitles name no fonts; font attachments are unused.")
        else:
            unused_reason = "not used by any subtitle"

        print(f"    - Font cleaner: checking {len(font_atts)} font attachment(s)...")
        fonts = []
        extracted = _extract_fonts(source_file, font_atts, temp_dir)
        for order, att in enumerate(font_atts):
            att_id = int(att["id"])
            file_name = str(att.get("file_name") or f"attachment {att_id}")
            font = _FontInfo(file_name, att_id, order)
            dest = extracted[att_id]
            if isinstance(dest, str):
                font.problem = dest
                fonts.append(font)
                continue
            fonts.append(_inspect_attached_font(font, dest))

    plan = _decide_fonts(
        fonts,
        [] if subtitle_error else requested,
        keep_unused=keep_unused,
        unused_reason=unused_reason,
    )
    by_order = {font.order: font for font in fonts}

    kept_ids = [
        by_order[order].attachment_id
        for order, action, _reason in plan.decisions
        if action == "keep"
    ] + [int(att["id"]) for att in other_atts]

    if other_atts:
        print(f"    - Font cleaner: keeping {len(other_atts)} non-font attachment(s).")
    kept_names = {}
    dropped_names = {}
    for order, action, reason in plan.decisions:
        font = by_order[order]
        logged = _font_log_name(font)
        if action == "keep" and reason.startswith("WARNING"):
            tag = "[KEEP]"
        elif action == "keep":
            tag = "[MATCH]"
        else:
            tag = "[SKIP]"
        print(f"      {tag:7} {logged} (file '{font.file_name}') {reason}")
        if action == "keep":
            _remember_font_name(kept_names, logged)
        else:
            _remember_font_name(dropped_names, logged)
    for warning in plan.warnings:
        print(f"      Warning: {warning}")

    print(
        f"    - Font cleaner: keeping {plan.keep_count} font(s), "
        f"dropping {plan.remove_count}."
    )
    log_font_clean(kept_names, dropped_names, _missing_font_names(plan.unmatched))
    return kept_ids


# --- CROPDETECT LOGIC FROM cropdetect/cropdetect.py ---

# Normalized 0..1 limit (24/255 = FFmpeg's default) scales automatically to
# 8-bit (24), 10-bit (96), and 12-bit (385) sources. Passing integer 24 breaks
# 10-bit limited-range video where black bars sit at Y=64.
# reset=1 recalculates per frame; skip=0 avoids skipping the first 2 frames.
_CROPDETECT_LIMIT = 24.0 / 255.0
_CROPDETECT_FILTER = f"cropdetect=limit={_CROPDETECT_LIMIT:.7f}:round=2:reset=1:skip=0"

# Full-frame YAVG on 8-bit full-range gray (0=black, 255=white).
# Below this, cropdetect sees dark picture as bars (false tight crop).
_CROPDETECT_LUMA_MIN = 16.0
# Bar-strip YAVG must beat the majority-letterbox baseline by this much (0–255)
# to count as real picture. A flake leaves bar YAVG almost unchanged.
_CROPDETECT_BAR_DELTA = 12.0
# Opening logos and scrolling end credits. Not used for artistic inserts in the body.
_CROPDETECT_EDGE_FRAC = 0.05
# A different AR must last at least this long in the body before it can veto the
# majority crop. Dirt/flakes are 1–2 frames; a Fallout flashback is seconds.
_CROPDETECT_MIN_INSERT = 6.0

# Auto mode uses keyframe-only scanning (-skip_frame nokey) for files up to this
# size when the codec is inter-frame; larger files (e.g. 50+ GB UHD remuxes over
# HDD/NAS) fall back to fast keyframe-seeking so they don't read tens of GBs.
_CROPDETECT_AUTO_KEYFRAME_MAX_BYTES = 20 * 1024 * 1024 * 1024  # 20 GiB
_CROPDETECT_INTRA_ONLY_CODECS = frozenset({
    "prores", "dnxhd", "mjpeg", "ffv1", "rawvideo", "utvideo",
    "huffyuv", "ffvhuff", "magicyuv", "cfhd", "v210", "v410",
})
_CROPDETECT_TARGET_AUTO_SEEKS = 360
_CROPDETECT_MAX_KEYFRAME_SPAN = 12.0
_CROPDETECT_MAX_BAR_LUMA_SAMPLES = 24

_CROPDETECT_XY_TOL = 8
_CROPDETECT_SIZE_TOL = 16
_CROPDETECT_AR_TOLERANCE = 0.03

_CROPDETECT_LINE_RE = re.compile(r"\bt:([0-9.-]+).*?\bcrop=(-?\d+):(-?\d+):(\d+):(\d+)")
_CROPDETECT_EDGES_RE = re.compile(r"\bx1:(\d+) x2:(\d+) y1:(\d+) y2:(\d+)")
_CROPDETECT_YAVG_RE = re.compile(r"lavfi\.signalstats\.YAVG=([0-9.]+)")

KNOWN_ASPECT_RATIOS = (
    {"name": "HDTV (16:9)", "ratio": 16 / 9},
    {"name": "Widescreen (Scope)", "ratio": 2.39},
    {"name": "Widescreen (CinemaScope)", "ratio": 2.35},
    {"name": "Widescreen (Flat)", "ratio": 1.85},
    {"name": "IMAX Digital (1.90:1)", "ratio": 1.90},
    {"name": "Fullscreen (4:3)", "ratio": 4 / 3},
    {"name": "IMAX 70mm (1.43:1)", "ratio": 1.43},
)


def _parse_crop_string_cropdetect(crop_str):
    try:
        _, values = crop_str.split("=")
        w, h, x, y = map(int, values.split(":"))
        return {"w": w, "h": h, "x": x, "y": y}
    except (ValueError, IndexError, AttributeError):
        return None


def _crop_to_string_cropdetect(rect):
    return f"crop={rect['w']}:{rect['h']}:{rect['x']}:{rect['y']}"


def _available_cpus_cropdetect():
    try:
        return len(os.sched_getaffinity(0))
    except (AttributeError, OSError):
        return os.cpu_count() or 2


def _crops_similar_cropdetect(a, b, xy_tol=_CROPDETECT_XY_TOL, size_tol=_CROPDETECT_SIZE_TOL):
    return (
        abs(a["x"] - b["x"]) <= xy_tol
        and abs(a["y"] - b["y"]) <= xy_tol
        and abs(a["w"] - b["w"]) <= size_tol
        and abs(a["h"] - b["h"]) <= size_tol
    )


def _crop_contained_in_cropdetect(inner, outer, margin=0):
    """True if inner's picture lies fully inside outer (with optional px margin)."""
    return (
        inner["x"] >= outer["x"] - margin
        and inner["y"] >= outer["y"] - margin
        and inner["x"] + inner["w"] <= outer["x"] + outer["w"] + margin
        and inner["y"] + inner["h"] <= outer["y"] + outer["h"] + margin
    )


def _median_cropdetect(values):
    vals = sorted(v for v in values if v is not None and math.isfinite(v))
    if not vals:
        return None
    mid = len(vals) // 2
    if len(vals) % 2:
        return vals[mid]
    return 0.5 * (vals[mid - 1] + vals[mid])


def _pick_evenly_cropdetect(items, max_count):
    if len(items) <= max_count:
        return list(items)
    if max_count <= 1:
        return [items[len(items) // 2]]
    step = (len(items) - 1) / (max_count - 1)
    return [items[round(i * step)] for i in range(max_count)]


def _expanding_bar_regions_cropdetect(majority, candidate, video_w, video_h, min_side=2):
    """Intersect the candidate picture with the four discarded margins."""
    x, y = candidate["x"], candidate["y"]
    right = min(video_w, x + candidate["w"])
    bottom = min(video_h, y + candidate["h"])
    mx, my = majority["x"], majority["y"]
    mr, mb = mx + majority["w"], my + majority["h"]
    strips = [
        (x, y, right, min(my, bottom)),
        (x, max(mb, y), right, bottom),
        (x, max(y, my), min(mx, right), min(bottom, mb)),
        (max(mr, x), max(y, my), right, min(bottom, mb)),
    ]
    return [(x2 - x1, y2 - y1, x1, y1) for x1, y1, x2, y2 in strips
            if x2 - x1 >= min_side and y2 - y1 >= min_side]


def _is_major_crop_cropdetect(crop_str, video_w, video_h, min_crop_size):
    parsed = _parse_crop_string_cropdetect(crop_str)
    if not parsed:
        return False
    top = parsed["y"]
    bottom = video_h - (parsed["y"] + parsed["h"])
    left = parsed["x"]
    right = video_w - (parsed["x"] + parsed["w"])
    return max(top, bottom, left, right) >= min_crop_size


def _is_full_frame_cropdetect(crop_str, video_w, video_h):
    parsed = _parse_crop_string_cropdetect(crop_str)
    return bool(parsed and parsed["w"] == video_w and parsed["h"] == video_h)


def _is_edge_timestamp_cropdetect(ts, duration, edge_frac):
    if duration <= 0 or edge_frac <= 0:
        return False
    edge = duration * edge_frac
    return ts < edge or ts > duration - edge


def _sample_times_cropdetect(duration, interval):
    if duration <= 0:
        return [0.0]
    end = max(0.0, duration - 0.20)
    times = []
    t = 0.0
    while t <= end + 1e-9:
        times.append(round(t, 3))
        t += interval
    return times


def _parse_crop_and_luma_cropdetect(stderr_text, base_ts=0.0):
    """Pair each cropdetect line with the matching signalstats YAVG line."""
    samples = []
    pending_crop = None
    pending_ts = None
    for line in stderr_text.splitlines():
        m_crop = _CROPDETECT_LINE_RE.search(line)
        if m_crop:
            if pending_crop is not None:
                samples.append({"ts": pending_ts, "crop": pending_crop, "luma": None})
            raw_t = float(m_crop.group(1))
            w, h, x, y = map(int, m_crop.groups()[1:])
            # Even round=2 can shrink a picture starting on an odd row.
            # Keep raw edges until the final outward alignment.
            edges = _CROPDETECT_EDGES_RE.search(line)
            if edges:
                x, right, y, bottom = map(int, edges.groups())
                w, h = right - x + 1, bottom - y + 1
            pending_ts = max(0.0, base_ts + raw_t)
            # On solid black frames FFmpeg emits inverted bounds.
            pending_crop = f"crop={w}:{h}:{x}:{y}" if w > 0 and h > 0 else ""
            continue
        if pending_crop is not None:
            m_yavg = _CROPDETECT_YAVG_RE.search(line)
            if m_yavg:
                try:
                    luma = float(m_yavg.group(1))
                except ValueError:
                    luma = None
                samples.append({"ts": pending_ts, "crop": pending_crop, "luma": luma})
                pending_crop = None
                pending_ts = None
    if pending_crop is not None:
        samples.append({"ts": pending_ts, "crop": pending_crop, "luma": None})
    return samples


def _build_sample_vf_cropdetect():
    # cropdetect runs at full native resolution; signalstats runs on a tiny
    # 8-bit full-range gray copy (0=black, 255=white) for speed and bit-depth
    # independence across 8/10/12-bit SDR & HDR sources.
    return (
        f"{_CROPDETECT_FILTER},"
        "scale=w='min(iw,160)':h=-2:flags=fast_bilinear,"
        "format=gray,signalstats,metadata=mode=print:key=lavfi.signalstats.YAVG"
    )


def _run_analysis_command_cropdetect(args, timeout, stop_event=None):
    """Drain both pipes while allowing the pool to cancel an active seek."""
    if stop_event is not None and stop_event.is_set():
        raise RuntimeError("Analysis cancelled")
    with subprocess.Popen(
        args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", errors="replace",
    ) as proc:
        deadline = time.monotonic() + timeout
        try:
            while True:
                if stop_event is not None and stop_event.is_set():
                    raise RuntimeError("Analysis cancelled")
                remaining = deadline - time.monotonic()
                try:
                    stdout, stderr = proc.communicate(
                        timeout=min(remaining, 0.2) if stop_event is not None else remaining
                    )
                    break
                except subprocess.TimeoutExpired as exc:
                    if time.monotonic() >= deadline:
                        detail = (exc.stderr or b"")[-500:].decode("utf-8", "replace")
                        raise RuntimeError(f"{args[0]} timed out after {timeout}s: {detail}") from exc
        except BaseException:
            proc.kill()
            proc.communicate()
            raise
        if proc.returncode:
            raise RuntimeError(f"{args[0]} exited {proc.returncode}: {stderr.strip()[-500:]}")
        return subprocess.CompletedProcess(args, proc.returncode, stdout, stderr)


def _run_tasks_cropdetect(worker, tasks, num_workers, label, allow_partial=False):
    """Retry once, keeping failed measurements distinct from dark frames."""
    stop_event = threading.Event()

    def attempt(task):
        if stop_event.is_set():
            return None
        result = worker(task, stop_event)
        if result["error"] and not stop_event.is_set():
            result = worker(task, stop_event)
        return result

    workers = min(num_workers, len(tasks))
    print(f"{label}: {len(tasks)} task(s) across {workers} worker(s)...")
    results = []
    pool = _ThreadPoolExecutor_cropdetect(max_workers=workers)
    try:
        futures = [pool.submit(attempt, task) for task in tasks]
        for future in as_completed(futures):
            result = future.result()
            results.append(result)
            if sys.stdout.isatty():
                end = "\n" if len(results) == len(tasks) else ""
                print(f"\r{label}: {len(results)}/{len(tasks)}", end=end, flush=True)
            if result["error"] and not allow_partial:
                raise RuntimeError(f"{label} at {result['ts']:.3f}s: {result['error']}")
    finally:
        stop_event.set()
        pool.shutdown(wait=True, cancel_futures=True)

    failed = [r for r in results if r["error"]]
    if failed:
        first = failed[0]
        message = f"{label}: {len(failed)} failed, at {first['ts']:.3f}s: {first['error']}"
        if len(failed) == len(results):
            raise RuntimeError(message)
        print(f"Warning: {message}", file=sys.stderr)
    return sorted(results, key=lambda r: r["ts"])


def _read_crop_samples_cropdetect(args, start, timeout, stop_event):
    result = _run_analysis_command_cropdetect(args, timeout, stop_event)
    samples = _parse_crop_and_luma_cropdetect(result.stderr, base_ts=start)
    if not samples and (not result.stderr.strip() or "Output file is empty" in result.stderr
                        or re.search(r"frame=\s*0\s+fps=.*Lsize=", result.stderr)):
        # A keyframe window can straddle a GOP. A seek can land beyond video EOF.
        return []
    if not samples or any(s["luma"] is None for s in samples):
        raise RuntimeError(f"Missing FFmpeg crop or luma output: {result.stderr.strip()[-500:]}")
    return samples


def _scan_keyframe_chunk_cropdetect(task_args, stop_event):
    start, length, input_file, video_stream_idx = task_args
    args = [
        "ffmpeg", "-hide_banner", "-nostdin",
        "-threads", "1", "-filter_threads", "1", "-skip_frame", "nokey",
        "-ss", f"{start:.3f}", "-t", f"{length:.3f}", "-i", input_file,
        "-map", f"0:{video_stream_idx}", "-an", "-sn", "-dn",
        "-vf", _build_sample_vf_cropdetect(), "-f", "null", "-",
    ]
    try:
        samples = _read_crop_samples_cropdetect(args, start, 300, stop_event)
        samples = [s for s in samples if start <= s["ts"] <= start + length + 0.5]
        return {"ts": start, "samples": samples, "error": None}
    except (OSError, RuntimeError) as exc:
        return {"ts": start, "samples": [], "error": str(exc)}


def _run_keyframe_scan_cropdetect(input_file, duration, video_stream_idx, num_workers):
    chunks = max(1, min(num_workers * 2, int(duration // 15)))
    length = duration / chunks
    tasks = [(round(i * length, 3), round(length, 3), input_file, video_stream_idx)
             for i in range(chunks)]
    results = _run_tasks_cropdetect(_scan_keyframe_chunk_cropdetect, tasks, num_workers, "Keyframe scan")
    if any(not chunk["samples"] for chunk in results):
        print("Empty keyframe window. Rechecking the entire video with accurate seeks.")
        return []
    return _unique_samples_cropdetect([s for chunk in results for s in chunk["samples"]])


def _analyze_seek_sample_cropdetect(task_args, stop_event):
    seek_time, input_file, video_stream_idx = task_args[:3]
    accurate = len(task_args) > 3 and task_args[3]
    args = [
        "ffmpeg", "-hide_banner", "-nostdin",
        "-threads", "1", "-filter_threads", "1",
        *([] if accurate else ["-noaccurate_seek"]),
        "-ss", f"{seek_time:.3f}", "-i", input_file,
        "-map", f"0:{video_stream_idx}", "-frames:v", "1", "-an", "-sn", "-dn",
        "-vf", "trim=end_frame=1," + _build_sample_vf_cropdetect(), "-f", "null", "-",
    ]
    try:
        samples = _read_crop_samples_cropdetect(args, seek_time, 60, stop_event)
        if not samples:
            return {"ts": seek_time, "empty": True, "error": None}
        return {**samples[0], "error": None}
    except (OSError, RuntimeError) as exc:
        return {"ts": seek_time, "crop": None, "luma": None, "error": str(exc)}


def _run_seek_samples_cropdetect(input_file, times, video_stream_idx, num_workers, label, accurate=False):
    tasks = [(t, input_file, video_stream_idx, accurate) for t in times]
    results = _run_tasks_cropdetect(_analyze_seek_sample_cropdetect, tasks, num_workers, label)
    samples = [r for r in results if not r.get("empty")]
    if len(samples) < len(results):
        print(f"{label}: skipped {len(results) - len(samples)} empty video seek(s).")
    return samples


def _unique_samples_cropdetect(samples):
    # Fast seeks can all land on the same preceding keyframe.
    return sorted({round(s["ts"], 3): s for s in samples}.values(), key=lambda s: s["ts"])


def _attach_sample_durations_cropdetect(samples, duration):
    ordered = _unique_samples_cropdetect(samples)
    for i, sample in enumerate(ordered):
        end = ordered[i + 1]["ts"] if i + 1 < len(ordered) else duration
        sample["dt"] = min(_CROPDETECT_MAX_KEYFRAME_SPAN, max(0.0, end - sample["ts"]))
    return ordered


def _analyze_bar_luma_cropdetect(task_args, stop_event):
    """Accurately seek once and measure each delta strip on that same frame."""
    seek_time, input_file, video_stream_idx, crops = task_args
    labels = "".join(f"[s{i}]" for i in range(len(crops)))
    parts = [f"[0:{video_stream_idx}]trim=end_frame=1,split={len(crops)}{labels}"]
    maps = []
    for i, (w, h, x, y) in enumerate(crops):
        parts.append(
            f"[s{i}]crop={w}:{h}:{x}:{y}:exact=1,"
            "scale=w='min(iw,160)':h='min(ih,160)':flags=fast_bilinear,"
            f"format=gray,signalstats,metadata@bar{i}=mode=print:key=lavfi.signalstats.YAVG[o{i}]"
        )
        maps.extend(["-map", f"[o{i}]"])
    args = [
        "ffmpeg", "-hide_banner", "-nostdin",
        "-threads", "1", "-filter_complex_threads", "1",
        "-ss", f"{seek_time:.6f}", "-i", input_file,
        "-filter_complex", ";".join(parts), *maps,
        "-frames:v", "1", "-an", "-sn", "-dn", "-f", "null", "-",
    ]
    try:
        result = _run_analysis_command_cropdetect(args, 60, stop_event)
        values = {
            crops[int(i)]: float(value) for i, value in re.findall(
                r"metadata@bar(\d+).*?lavfi\.signalstats\.YAVG=([0-9.]+)", result.stderr
            )
        }
        if len(values) != len(crops):
            raise RuntimeError(f"Incomplete bar luma output: {result.stderr.strip()[-500:]}")
        return {"ts": seek_time, "bar_luma": values, "error": None}
    except (OSError, RuntimeError) as exc:
        return {"ts": seek_time, "bar_luma": None, "error": str(exc)}


def _run_bar_luma_cropdetect(input_file, video_stream_idx, times, crops, num_workers, label):
    tasks = [(t, input_file, video_stream_idx, crops) for t in times]
    return _run_tasks_cropdetect(_analyze_bar_luma_cropdetect, tasks, num_workers, label, allow_partial=True)


def _aspect_label_cropdetect(rect, sar):
    ratio = rect["w"] * sar / rect["h"]
    closest = min(KNOWN_ASPECT_RATIOS, key=lambda ar: abs(ratio - ar["ratio"]))
    if abs(ratio / closest["ratio"] - 1) < _CROPDETECT_AR_TOLERANCE:
        return closest["name"]
    return None


def _calculate_bounding_box_cropdetect(rects):
    """Union of crop rectangles. Outer box never cuts into any member."""
    min_x = min_y = float("inf")
    max_x = max_y = float("-inf")
    valid = 0
    for rect in rects:
        if not rect:
            continue
        min_x = min(min_x, rect["x"])
        min_y = min(min_y, rect["y"])
        max_x = max(max_x, rect["x"] + rect["w"])
        max_y = max(max_y, rect["y"] + rect["h"])
        valid += 1
    if valid == 0:
        return None
    return f"crop={max_x - min_x}:{max_y - min_y}:{min_x}:{min_y}"


def _cluster_samples_cropdetect(samples, first_center=None):
    """Group similar crops by position and size so 2.39 and 4:3 stay apart.

    Uses the cluster's modal `center` as its representative crop rather than the
    max outlier across the tolerance bucket. Sustained variants are unioned later.
    """
    remaining = list(samples)
    clusters = []
    while remaining:
        counts = _Counter_cropdetect(s["crop"] for s in remaining)
        center_str = first_center or counts.most_common(1)[0][0]
        first_center = None
        center = _parse_crop_string_cropdetect(center_str)
        members = []
        rest = []
        for sample in remaining:
            parsed = _parse_crop_string_cropdetect(sample["crop"])
            if center and parsed and _crops_similar_cropdetect(parsed, center):
                members.append(sample)
            else:
                rest.append(sample)
        remaining = rest
        members.sort(key=lambda s: s["ts"])
        timestamps = [s["ts"] for s in members]
        clusters.append({
            "center": center_str,
            "members": members,
            "timestamps": timestamps,
            "count": len(members),
        })
    clusters.sort(key=lambda c: c["count"], reverse=True)
    return clusters


def _classify_clusters_cropdetect(clusters, duration, edge_frac, min_insert, majority_crop):
    """Keep sustained body clusters and send isolated expansions for verification."""
    total = sum(c["count"] for c in clusters)
    body, edge_only, noise = [], [], []
    maj = _parse_crop_string_cropdetect(majority_crop)
    for cluster in clusters:
        members = [s for s in cluster["members"]
                   if not _is_edge_timestamp_cropdetect(s["ts"], duration, edge_frac)]
        cluster["body_members"] = members
        cluster["body_timestamps"] = [s["ts"] for s in members]
        cluster["percentage"] = cluster["count"] * 100 / total
        cluster["body_duration"] = sum(s["dt"] for s in members)
        if not members:
            edge_only.append(cluster)
            continue
        cand = _parse_crop_string_cropdetect(cluster["center"])
        expanding = not _crop_contained_in_cropdetect(cand, maj, margin=0)
        if cluster["body_duration"] >= min_insert - 1e-6 or (expanding and len(members) == 1):
            body.append(cluster)
        else:
            noise.append(cluster)
    return body, edge_only, noise


def _insert_boundary_times_cropdetect(clusters, samples, maj, min_insert, duration, edge_frac):
    """Test whether a short expansion began between the preceding keyframes."""
    previous = {b["ts"]: a["ts"] for a, b in zip(samples, samples[1:])}
    times = set()
    for cluster in clusters:
        missing = min_insert - cluster["body_duration"]
        if missing <= 1e-6 or _crop_contained_in_cropdetect(_parse_crop_string_cropdetect(cluster["center"]), maj, margin=0):
            continue
        # A cluster may contain several runs or fluctuate between similar crops.
        stamps = set(cluster["body_timestamps"])
        for start in stamps:
            prev = previous.get(start, -1.0)
            if prev in stamps:
                continue
            t = round(start - missing, 3)
            if (prev < t < start and t >= 0 and not _is_edge_timestamp_cropdetect(t, duration, edge_frac)):
                times.add(t)
    return sorted(times)


def _verify_expanding_clusters_cropdetect(
    body, noise, majority_crop, input_file, video_stream_idx, video_w, video_h,
    duration, num_workers, bar_delta, min_insert, debug=False,
):
    """Compare expansions with the same pixels on bright majority frames."""
    majority = next((c for c in body if c["center"] == majority_crop), None)
    if not majority:
        return []
    maj = _parse_crop_string_cropdetect(majority_crop)

    def check_bars(members, bars, label, base_times, baselines):
        missing = [bar for bar in bars if bar not in baselines]
        if missing:
            hits = _run_bar_luma_cropdetect(input_file, video_stream_idx, base_times, missing,
                                num_workers, "Bar luma (baseline)")
            valid = [h["bar_luma"] for h in hits if h["bar_luma"] is not None]
            for bar in missing:
                baselines[bar] = (_median_cropdetect([v[bar] for v in valid])
                                  if len(valid) >= min(2, len(hits)) else None)
        if any(baselines[bar] is None for bar in bars):
            return None, None

        checks = _pick_evenly_cropdetect(members, _CROPDETECT_MAX_BAR_LUMA_SAMPLES)
        spans = {s["ts"]: s["dt"] for s in checks}
        single_hit_probe = len(checks) == 1
        if single_hit_probe:
            # A seek may land anywhere inside the insert. Check both sides.
            t0 = checks[0]["ts"]
            for offset in (-0.45, 0.45):
                t = round(t0 + offset * min_insert, 3)
                if 0 <= t < duration - 0.2:
                    spans[t] = 0.0

        hits = _run_bar_luma_cropdetect(input_file, video_stream_idx, sorted(spans), bars,
                            num_workers, f"Bar luma ({label})")
        valid = [h for h in hits if h["bar_luma"] is not None]
        picture = [h for h in valid if any(
            h["bar_luma"][bar] >= baselines[bar] + bar_delta for bar in bars
        )]
        bar_median = _median_cropdetect([max(h["bar_luma"].values()) for h in valid])
        # An isolated hit has no independent evidence for its estimated GOP duration.
        passing_seconds = 0.0 if single_hit_probe else sum(spans[h["ts"]] for h in picture)
        enough = len(picture) >= max(2, math.ceil(len(valid) / 2))
        if debug:
            print(f"    - {label}: {len(picture)}/{len(valid)} picture hits, "
                  f"{passing_seconds:.2f}s passing, baseline {[baselines[b] for b in bars]}")
        if enough or passing_seconds >= min_insert - 1e-6:
            return True, bar_median
        if len(valid) < 2 or len(valid) < len(hits):
            return None, bar_median
        return False, bar_median

    def center_times(cluster):
        return _pick_evenly_cropdetect([s["ts"] for s in cluster["body_members"]
                            if s["crop"] == cluster["center"]], 8)

    base_times = center_times(majority)
    baselines = {}
    kept = [majority]
    for cluster in body:
        if cluster is majority:
            continue
        cand = _parse_crop_string_cropdetect(cluster["center"])
        bars = _expanding_bar_regions_cropdetect(maj, cand, video_w, video_h)
        if not bars:
            kept.append(cluster)
            continue
        confirmed, cluster["bar_luma_median"] = check_bars(
            cluster["body_members"], bars, cluster["center"], base_times, baselines
        )
        if confirmed is None:
            print("Warning: Inconclusive bar luma, retaining expansion.")
        if confirmed is False:
            cluster["ignore_reason"] = "bar_luma"
            noise.append(cluster)
        else:
            kept.append(cluster)

    def confirm_single(sample, bar, cluster):
        # Compare just this side against the cluster's own modal picture.
        times = center_times(cluster)
        if not times:
            return False
        confirmed, _ = check_bars([sample], [bar], sample["crop"], times, {})
        return confirmed

    for cluster in kept:
        cluster["bounds"] = _cluster_bounds_cropdetect(cluster, min_insert, confirm_single)
    return kept


def _cluster_bounds_cropdetect(cluster, min_insert, confirm_single):
    """Pool support independently for each edge, even when exact crops vary."""
    def edges(rect):
        x, y = rect["x"], rect["y"]
        return x, y, x + rect["w"], y + rect["h"]

    left, top, right, bottom = edges(_parse_crop_string_cropdetect(cluster["center"]))
    hits = [{}, {}, {}, {}]
    for sample in cluster["body_members"]:
        x, y, r, b = edges(_parse_crop_string_cropdetect(sample["crop"]))
        for side, delta in enumerate((left - x, top - y, r - right, b - bottom)):
            if delta > 0:
                hits[side][sample["ts"]] = (delta, sample)

    w, h = right - left, bottom - top
    expansion = [0, 0, 0, 0]
    for side, samples in enumerate(hits):
        if len(samples) >= 2:
            if sum(s["dt"] for _, s in samples.values()) >= min_insert - 1e-6:
                expansion[side] = max(delta for delta, _ in samples.values())
        elif samples:
            delta, sample = next(iter(samples.values()))
            strips = ((delta, h, left - delta, top), (w, delta, left, top - delta),
                      (delta, h, right, top), (w, delta, left, bottom))
            if confirm_single(sample, strips[side], cluster):
                expansion[side] = delta
    dl, dt, dr, db = expansion
    return {"x": left - dl, "y": top - dt, "w": w + dl + dr, "h": h + dt + db}


def _recommend_from_clusters_cropdetect(body_clusters, video_w, video_h, min_crop, sar):
    rects = [cluster["bounds"] for cluster in body_clusters]
    box = _parse_crop_string_cropdetect(_calculate_bounding_box_cropdetect(rects))
    if not box:
        return None, None, "none"
    # Align edges independently. Rounding just the size can clip the far edge.
    x, y = box["x"] & ~1, box["y"] & ~1
    right = (box["x"] + box["w"] + 1) & ~1
    bottom = (box["y"] + box["h"] + 1) & ~1
    if right > video_w or bottom > video_h:
        # An odd-sized source touching the far edge has no safe mod2 crop.
        return None, None, "none"
    aligned = {"x": x, "y": y, "w": right - x, "h": bottom - y}
    recommended = _crop_to_string_cropdetect(aligned)
    label = _aspect_label_cropdetect(aligned, sar)
    if _is_full_frame_cropdetect(recommended, video_w, video_h):
        kind = "full"
    elif not _is_major_crop_cropdetect(recommended, video_w, video_h, min_crop):
        kind = "tiny"
    else:
        kind = "single" if len(body_clusters) == 1 else "mixed"
    return recommended, label, kind


def _resolve_scan_mode_cropdetect(scan_mode, interval, duration, codec_name, file_size):
    """Choose between fast keyframe scanning and fast keyframe seeking."""
    if interval is not None:
        return "seek", float(interval), "explicit --interval"
    if scan_mode == "keyframes":
        return "keyframes", None, "explicit --scan keyframes"
    if scan_mode == "seek":
        eff = round(max(2.0, min(10.0, duration / _CROPDETECT_TARGET_AUTO_SEEKS)), 2)
        return "seek", eff, "explicit --scan seek"

    # Auto mode
    if codec_name and codec_name.lower() in _CROPDETECT_INTRA_ONLY_CODECS:
        eff = round(max(2.0, min(10.0, duration / _CROPDETECT_TARGET_AUTO_SEEKS)), 2)
        return "seek", eff, f"intra-only codec ({codec_name})"
    if file_size > _CROPDETECT_AUTO_KEYFRAME_MAX_BYTES:
        eff = round(max(2.0, min(10.0, duration / _CROPDETECT_TARGET_AUTO_SEEKS)), 2)
        size_gb = file_size / (1024 ** 3)
        return "seek", eff, f"large file ({size_gb:.1f} GiB > 20 GiB)"
    return "keyframes", None, "auto (keyframe scan)"


def _collect_samples_cropdetect(input_file, duration, video_stream_idx, num_workers, scan_mode,
                    effective_interval, min_insert, verify):
    accurate = duration <= 15
    if scan_mode == "keyframes":
        samples = _run_keyframe_scan_cropdetect(input_file, duration, video_stream_idx, num_workers)
        if len(samples) >= 5 and not accurate:
            return _attach_sample_durations_cropdetect(samples, duration)
        print("Using accurate interior seeks for short or sparse video.")
        effective_interval = max(2.0, min(10.0, duration / _CROPDETECT_TARGET_AUTO_SEEKS))
        accurate = True

    step = effective_interval
    if accurate:
        step = min(step, min_insert / 2, duration / 4)
    times = _sample_times_cropdetect(duration, step)
    samples = _unique_samples_cropdetect(_run_seek_samples_cropdetect(
        input_file, times, video_stream_idx, num_workers, "Seek grid", accurate=accurate
    ))
    if not samples:
        raise RuntimeError("No video frames decoded on the seek grid")
    if not accurate and (verify or len(samples) == 1):
        # Fill actual gaps, including repeated seeks to a single long-GOP frame.
        gap_times = []
        stamps = [s["ts"] for s in samples] + [duration]
        spacing = min_insert / 2
        for start, end in zip(stamps, stamps[1:]):
            t = start + spacing
            while t < min(end - 0.001, duration - 0.2):
                gap_times.append(round(t, 3))
                t += spacing
        if gap_times:
            samples.extend(_run_seek_samples_cropdetect(
                input_file, gap_times, video_stream_idx, num_workers, "Accurate gap fill", accurate=True
            ))
    samples = _attach_sample_durations_cropdetect(samples, duration)
    if verify:
        # A short last gap before a keyframe can undercount an insert. Check
        # whether a run could have started one minimum duration before its end.
        boundary_times = []
        first = 0
        for i, sample in enumerate(samples):
            if i + 1 < len(samples) and samples[i + 1]["crop"] == sample["crop"]:
                continue
            t = sample["ts"] + sample["dt"] - min_insert
            if (sample["crop"] and first > 0 and i > first
                    and samples[first - 1]["ts"] + 0.001 < t < samples[first]["ts"] - 0.001):
                boundary_times.append(round(t, 3))
            first = i + 1
        if boundary_times:
            samples.extend(_run_seek_samples_cropdetect(
                input_file, boundary_times, video_stream_idx, num_workers,
                "Accurate insert boundaries", accurate=True,
            ))
            samples = _attach_sample_durations_cropdetect(samples, duration)
    return samples


def _analyze_video_cropdetect(
    input_file, duration, width, height, video_stream_idx, num_workers,
    significant_crop_threshold, min_crop, scan_mode, effective_interval,
    edge_frac, luma_min, min_insert, bar_delta, verify, debug=False, sar=1.0,
):
    if duration < 15:
        edge_frac = 0.0
    usable_body_duration = duration * (1 - 2 * edge_frac)
    min_insert = min(min_insert, max(1.0, usable_body_duration * 0.5))
    print(f"Edge ignore: first/last {edge_frac * 100:.1f}%, minimum insert: {min_insert:g}s")
    samples = _collect_samples_cropdetect(input_file, duration, video_stream_idx, num_workers,
                              scan_mode, effective_interval, min_insert, verify)
    bright_body = [s for s in samples if s["crop"] and s["luma"] >= luma_min
                   and not _is_edge_timestamp_cropdetect(s["ts"], duration, edge_frac)]
    if not bright_body:
        if all(s["luma"] < luma_min for s in samples):
            print("All samples too dark to determine a safe crop.")
        else:
            print("No usable bright samples in the body. Skipping crop.")
        return None

    majority_crop = _cluster_samples_cropdetect(bright_body)[0]["center"]
    maj = _parse_crop_string_cropdetect(majority_crop)

    def group_samples(samples):
        bright = [s for s in samples if s["crop"] and s["luma"] >= luma_min]
        dark_expansions = [
            s for s in samples if s["crop"] and s["luma"] < luma_min
            and not _crop_contained_in_cropdetect(_parse_crop_string_cropdetect(s["crop"]), maj, margin=0)
        ]
        clusters = _cluster_samples_cropdetect(bright + dark_expansions, first_center=majority_crop)
        body, edge_only, noise = _classify_clusters_cropdetect(
            clusters, duration, edge_frac, min_insert, majority_crop
        )
        return clusters, body, edge_only, noise

    clusters, body, edge_only, noise = group_samples(samples)
    if scan_mode == "keyframes" and verify:
        times = _insert_boundary_times_cropdetect(body + noise, samples, maj, min_insert, duration, edge_frac)
        if times:
            probes = _run_seek_samples_cropdetect(input_file, times, video_stream_idx, num_workers,
                                      "Accurate insert boundaries", accurate=True)
            samples = _attach_sample_durations_cropdetect(samples + probes, duration)
            clusters, body, edge_only, noise = group_samples(samples)
    if debug:
        bright_count = sum(1 for s in samples if s["crop"] and s["luma"] >= luma_min)
        dark_count = sum(c["count"] for c in clusters) - bright_count
        print(f"{len(samples)} distinct samples, {bright_count} bright, "
              f"{dark_count} dark expansions, majority {majority_crop}")
        for cluster in clusters[:15]:
            print(f"  - {cluster['center']}  n={cluster['count']}")
    body = _verify_expanding_clusters_cropdetect(
        body, noise, majority_crop, input_file, video_stream_idx, width, height,
        duration, num_workers, bar_delta, min_insert, debug=debug,
    )
    recommended, ar_label, kind = _recommend_from_clusters_cropdetect(
        body, width, height, min_crop, sar
    )
    # Reporting thresholds must never change the geometry calculated above.
    reported = [c for c in body if c["center"] == majority_crop
                or c["percentage"] >= significant_crop_threshold
                or not _crop_contained_in_cropdetect(c["bounds"], maj, margin=0)]
    if kind == "mixed" and len(reported) == 1:
        kind = "single"
    if kind in ("single", "mixed"):
        if debug and ar_label:
            print(f"    - Autocrop display aspect ratio near '{ar_label}' ({kind})")
        return recommended
    if kind == "full":
        print("    - No black bars detected." if len(reported) == 1 else
              "    - Mixed aspect ratios need the full frame.")
    elif kind == "tiny":
        print(f"    - Autocrop below minimum of {min_crop}px.")
    else:
        print("    - No safe autocrop in the body of the video.")
    return None


def _video_duration_cropdetect(stream, container):
    """Prefer video timing, including Matroska's HH:MM:SS.fraction tag."""
    def seconds(value):
        try:
            value = float(value)
        except (TypeError, ValueError, OverflowError):
            return None
        return value if math.isfinite(value) and value > 0 else None

    limit = seconds(container.get("duration"))
    duration = seconds(stream.get("duration"))
    if duration is None:
        tag = str(stream.get("tags", {}).get("DURATION", ""))
        match = re.fullmatch(r"(\d+):([0-5]\d):([0-5]\d(?:\.\d+)?)", tag.strip())
        if match:
            hours, minutes, secs = map(float, match.groups())
            duration = seconds(hours * 3600 + minutes * 60 + secs)
    if duration is None and limit is None:
        raise ValueError("Invalid or missing video and container duration")
    return min(duration, limit) if duration and limit else duration or limit


def _probe_video_cropdetect(input_file):
    result = _run_analysis_command_cropdetect([
        "ffprobe", "-v", "error", "-select_streams", "V",
        "-show_entries", "format=duration:stream=index,codec_name,width,height,pix_fmt,"
        "duration,sample_aspect_ratio:stream_tags=DURATION:stream_disposition=attached_pic:"
        "stream_side_data=rotation",
        "-of", "json", input_file,
    ], 30)
    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid ffprobe JSON: {exc}. {result.stderr.strip()[-500:]}") from exc
    streams = [s for s in data.get("streams", [])
               if not s.get("disposition", {}).get("attached_pic")]
    if not streams:
        raise ValueError("No video stream other than cover art")
    stream = streams[0]
    duration = _video_duration_cropdetect(stream, data.get("format", {}))
    width, height = int(stream.get("width") or 0), int(stream.get("height") or 0)
    if min(width, height) <= 0 or stream.get("index") is None:
        raise ValueError("Missing video dimensions or stream index")
    try:
        num, den = map(int, (stream.get("sample_aspect_ratio") or "").split(":"))
        sar = num / den if min(num, den) > 0 else 1.0
    except ValueError:
        sar = 1.0
    rotation = next((float(d["rotation"]) for d in stream.get("side_data_list", [])
                     if "rotation" in d), 0.0)
    if abs(rotation) % 180 == 90:
        width, height, sar = height, width, 1 / sar
    return (duration, width, height, int(stream["index"]), stream.get("codec_name", ""),
            stream.get("pix_fmt", "unknown"), os.path.getsize(input_file), sar, rotation)


def detect_autocrop_filter(
    input_file, significant_crop_threshold=5.0, min_crop=10, debug=False,
    reserved_threads=AV1AN_RESERVED_THREADS,
):
    try:
        input_file = os.path.abspath(input_file)
        for tool in ("ffmpeg", "ffprobe"):
            if not shutil.which(tool):
                raise RuntimeError(f"{tool} not found in PATH")
        duration, width, height, index, codec, _, size, sar, rotation = _probe_video_cropdetect(input_file)
        if rotation:
            print(f"    - Warning: Skipping autocrop for {rotation:g}° rotation. "
                  "FFmpeg and VapourSynth may use different orientations.")
            return None
        mode, interval, reason = _resolve_scan_mode_cropdetect("auto", None, duration, codec, size)
        workers = max(1, (_available_cpus_cropdetect() - max(0, reserved_threads)) // 2)
        print(f"    - Autocrop scan: {mode} ({reason}), {workers} worker(s)")
        return _analyze_video_cropdetect(
            input_file, duration, width, height, index, workers,
            significant_crop_threshold, min_crop, mode, interval, _CROPDETECT_EDGE_FRAC,
            _CROPDETECT_LUMA_MIN, _CROPDETECT_MIN_INSERT, _CROPDETECT_BAR_DELTA,
            verify=True, debug=debug, sar=sar,
        )
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        print(f"    - Warning: Autocrop analysis failed: {exc}. Skipping crop.")
        return None


def _validated_prep_crop_cropdetect(prep_file, crop_filter):
    """FFMS2 decodes the intermediate, whose geometry can differ from the source."""
    try:
        crop = _parse_crop_string_cropdetect(crop_filter)
        if not crop or any(v < 0 or v % 2 for v in crop.values()) or min(crop["w"], crop["h"]) <= 0:
            raise ValueError(f"Invalid 4:2:0 crop {crop_filter}")
        _, width, height, _, _, _, _, _, rotation = _probe_video_cropdetect(os.path.abspath(prep_file))
        if rotation:
            raise ValueError(f"Intermediate has {rotation:g}° rotation")
        if crop["x"] + crop["w"] > width or crop["y"] + crop["h"] > height:
            raise ValueError(f"{crop_filter} exceeds intermediate dimensions {width}x{height}")
        return crop["w"], crop["h"], crop["x"], crop["y"]
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        print(f"    - Warning: Skipping unsafe autocrop: {exc}")
        return None


def convert_video(
    file_path,
    is_vfr,
    target_cfr_fps,
    track,
    autocrop_filter=None,
    preset_override=None,
    crf_override=None,
    grain=None,
    tune_override=None,
    lp_override=None,
    workers_override=None,
    reserved_threads=AV1AN_RESERVED_THREADS,
    svt_caps=None,
):
    print("  --- Starting Video Processing ---")
    vpy_file = Path(f"{file_path.stem}.vpy")
    encoded_video_file = Path(f"temp-{file_path.stem}.mkv")

    prep_file, temp_files = prepare_av1an_input(file_path, is_vfr, target_cfr_fps, track)
    temp_files.append(Path(f"{prep_file}.ffindex"))
    temp_files.append(Path(f"{prep_file}.lwi"))
    temp_files.append(vpy_file)
    temp_files.append(encoded_video_file)

    print("    - Indexing intermediate file with ffmsindex for VapourSynth...")
    run_cmd(["ffmsindex", "-f", str(prep_file)])

    prep_full_path = str(Path(prep_file).resolve())
    matrix_in = vs_matrix_in(track)
    vpy_lines = [
        "import vapoursynth as vs",
        "core = vs.core",
        "core.num_threads = 4",
        f"clip = core.ffms2.Source(source=r'''{prep_full_path}''')",
    ]
    if autocrop_filter:
        crop = _validated_prep_crop_cropdetect(prep_file, autocrop_filter)
        if crop:
            cw, ch, cx, cy = crop
            vpy_lines.append(
                f"clip = core.std.CropAbs(clip, width={cw}, height={ch}, left={cx}, top={cy})"
            )
            print(f"    - Applying autocrop in VapourSynth: CropAbs(width={cw}, height={ch}, left={cx}, top={cy})")
    vpy_lines.extend([
        f'clip = core.resize.Point(clip, format=vs.YUV420P10, matrix_in_s="{matrix_in}", dither_type="error_diffusion") # type: ignore',
        "clip.set_output()",
    ])
    with vpy_file.open("w", encoding="utf-8") as f:
        f.write("\n".join(vpy_lines) + "\n")

    resolved_grain, use_fgs_seed, grain_warnings = resolve_svt_grain(grain, svt_caps=svt_caps)
    params = svt_params_for_track(
        track,
        preset_override=preset_override,
        crf_override=crf_override,
        grain=grain,
        tune_override=tune_override,
        lp_override=lp_override,
        svt_caps=svt_caps,
    )
    av1an_video_params_str = av1an_svt_param_string(params)
    lp = params["lp"]
    plan = av1an_worker_plan(
        lp=lp,
        workers_override=workers_override,
        reserved_threads=reserved_threads,
    )
    workers = plan["workers"]
    total_cores = plan["total"]
    allowed_cores = plan["allowed"]
    thread_affinity = plan["thread_affinity"]
    worker_logic = plan["logic"]
    tune = params["tune"]
    print(f"    - Path: {path_label(track)}")
    print(
        f"    - Using {workers} workers for av1an "
        f"(Total CPUs: {total_cores}, allowed: {allowed_cores}, --lp {lp}, "
        f"--set-thread-affinity {thread_affinity}, default: {worker_logic})."
    )
    print(
        f"    - preset: {params['preset']}  crf: {params['crf']}  "
        f"tune: {tune} ({TUNE_NAMES.get(tune, '?')})  "
        f"film-grain: {svt_grain_label(resolved_grain, use_fgs_seed)}  "
        f"matrix_in: {matrix_in}"
    )
    for warn in grain_warnings:
        print(f"    - WARNING: {warn}")
    print(f"    - Using SVT-AV1 parameters: {av1an_video_params_str}")

    if file_is_usable(encoded_video_file):
        print(f"    - Reusing existing av1an output (resume): {encoded_video_file}")
        print("  --- Finished Video Processing ---")
        return encoded_video_file, temp_files

    print("    - Starting AV1 encode with av1an (this will take a long time)...")
    av1an_enc_args = [
        "av1an", "-i", str(vpy_file), "-o", str(encoded_video_file), "-n",
        "-e", "svt-av1", "--resume", "--sc-pix-format", "yuv420p", "-c", "mkvmerge",
        "--set-thread-affinity", str(thread_affinity), "--pix-format", "yuv420p10le", "--force", "--no-defaults",
        "-w", str(workers),
        "-v", av1an_video_params_str,
    ]
    run_cmd(av1an_enc_args)
    if not file_is_usable(encoded_video_file):
        raise RuntimeError(f"av1an finished but output is missing or empty: {encoded_video_file}")
    print("  --- Finished Video Processing ---")
    return encoded_video_file, temp_files


def is_ffmpeg_decodable(file_path):
    try:
        subprocess.run([
            "ffmpeg", "-v", "error", "-i", str(file_path),
            "-map", "0:v:0", "-t", "1", "-f", "null", "-",
        ], check=True)
        return True
    except subprocess.CalledProcessError:
        return False


def list_source_mkvs(current_dir):
    return sorted(
        f for f in current_dir.glob("*.mkv")
        if not (
            f.name.endswith(CFR_SUFFIX)
            or f.name.endswith(CFR_FULL_SUFFIX)
            or f.name.endswith(PREP_SUFFIX)
            or f.name.endswith(".x264.mkv")
            or f.name.endswith(".hevc.mkv")
            or f.name.endswith(".ut.mkv")
            or f.name.endswith(".cfr_temp.mkv")
            or f.name.endswith("_xav.mkv")
            or f.name.startswith("temp-")
            or f.name.startswith("output-")
        )
    )


def video_temp_files(current_dir, file_path, extra):
    files = [
        current_dir / f"{file_path.stem}{CFR_SUFFIX}",
        current_dir / f"{file_path.stem}{CFR_FULL_SUFFIX}",
        current_dir / f"{file_path.stem}{PREP_SUFFIX}",
        current_dir / f"{file_path.stem}.vpy",
        current_dir / f"{file_path.stem}.prep.mkv.ffindex",
        current_dir / f"{file_path.stem}.prep.mkv.lwi",
        current_dir / f"{file_path.stem}.ut.mkv",
        current_dir / f"{file_path.stem}.ut.mkv.lwi",
        current_dir / f"{file_path.stem}.ut.mkv.ffindex",
        current_dir / f"{file_path.stem}.cfr_temp.mkv",
        current_dir / f"temp-{file_path.stem}.mkv",
        current_dir / f"output-{file_path.name}",
        current_dir / f"{file_path.name}.ffindex",
    ]
    for path in current_dir.glob(f"{file_path.stem}*_scd.txt"):
        if path not in files:
            files.append(path)
    for path in extra:
        if path and path not in files:
            files.append(path)
    return files


def main(
    no_downmix=False,
    downmix_mode=DEFAULT_DOWNMIX_MODE,
    autocrop=False,
    preset=None,
    crf=None,
    grain=None,
    tune=None,
    norm_i=None,
    norm_tp=None,
    no_norm=False,
    verify=True,
    no_font_clean=False,
    check_only=False,
    lp=None,
    workers=None,
    reserved_threads=AV1AN_RESERVED_THREADS,
    audio_drc="off",
    audio_restore=(),
):
    if check_only:
        svt_caps = _probe_svt_grain_capabilities()
        p_grain, p_fgs_seed, grain_warnings = resolve_svt_grain(grain, svt_caps=svt_caps)
        if p_grain == 0:
            grain_str = ", film-grain off"
        elif p_fgs_seed:
            grain_str = f", --film-grain {p_grain}, --fgs-seed {DEFAULT_FGS_SEED}"
        else:
            grain_str = f", --film-grain {p_grain}"
        base_plan = av1an_worker_plan(
            lp=svt_lp({"Height": str(HEIGHT_4K)}, lp),
            workers_override=workers,
            reserved_threads=reserved_threads,
        )
        print(
            f"av1an (SVT-AV1) CPU plan: {base_plan['total']} logical CPUs "
            f"({base_plan['allowed']} allowed, last {base_plan['total'] - base_plan['allowed']} reserved)"
        )
        for label, sample_track in (
            (f"<={HEIGHT_4K}p SDR:", {"Height": str(HEIGHT_4K)}),
            (f">{HEIGHT_4K}p / HDR:", {"Height": str(HEIGHT_4K * 2)}),
        ):
            p_preset = svt_preset(sample_track, preset)
            p_crf = int(crf) if crf is not None else DEFAULT_CRF
            p_tune = int(tune) if tune is not None else DEFAULT_TUNE
            p_lp = svt_lp(sample_track, lp)
            w_plan = av1an_worker_plan(
                lp=p_lp,
                workers_override=workers,
                reserved_threads=reserved_threads,
            )
            print(
                f"  {label:13} --preset {p_preset}, --crf {p_crf}, --tune {p_tune}, --lp {p_lp}, "
                f"-w {w_plan['workers']}, --set-thread-affinity {w_plan['thread_affinity']}{grain_str}"
            )
        for warn in grain_warnings:
            print(f"WARNING: {warn}")
        check_tools(report_only=True, svt_caps=svt_caps, audio_drc=audio_drc, audio_restore=audio_restore)
        return
    has_soxr, svt_caps = check_tools(audio_drc=audio_drc, audio_restore=audio_restore)
    _, _, startup_grain_warnings = resolve_svt_grain(grain, svt_caps=svt_caps)
    for warn in startup_grain_warnings:
        print(f"WARNING: {warn}")
    effective_norm_tp = DEFAULT_NORM_TP if norm_tp is None else norm_tp
    effective_downmix_mode = downmix_mode or DEFAULT_DOWNMIX_MODE
    current_dir = Path(".")
    if not list_source_mkvs(current_dir):
        print("No MKV files found to process. Exiting.")
        return
    DIR_COMPLETED.mkdir(exist_ok=True, parents=True)
    DIR_ORIGINAL.mkdir(exist_ok=True, parents=True)
    DIR_CONV_LOGS.mkdir(exist_ok=True, parents=True)
    DIR_FAILED.mkdir(exist_ok=True, parents=True)
    failed_this_run = set()
    batch_results = []

    while True:
        files_to_process = [
            f for f in list_source_mkvs(current_dir)
            if f.resolve() not in failed_this_run
        ]
        if not files_to_process:
            print("No more .mkv files found to process in the current directory. The script will now exit.")
            break
        file_path = files_to_process[0]
        if not is_ffmpeg_decodable(file_path):
            print(f"ERROR: ffmpeg cannot decode video in '{file_path.name}'. Skipping this file.", file=sys.stderr)
            shutil.move(str(file_path), DIR_ORIGINAL / file_path.name)
            batch_results.append((file_path.name, "SKIPPED (ffmpeg cannot decode video)"))
            continue

        print("-" * shutil.get_terminal_size(fallback=(80, 24)).columns)
        log_file_path = DIR_CONV_LOGS / f"{file_path.stem}.log"
        original_stdout_console = sys.stdout
        original_stderr_console = sys.stderr
        print(f"Processing: {file_path.name}", file=original_stdout_console)
        print(f"Logging output to: {log_file_path}", file=original_stdout_console)
        log_file_handle = None
        processing_error_occurred = False
        date_for_runtime_calc = datetime.now()
        extra_temps = []
        audio_temp_dir = None
        audio_status = None
        try:
            log_file_handle = open(log_file_path, "w", encoding="utf-8", buffering=1)
            sys.stdout = Tee(log_file_handle, original_stdout_console)
            sys.stderr = Tee(log_file_handle, original_stderr_console)
            file_no_downmix, no_downmix_reason = resolve_file_no_downmix(file_path, no_downmix)
            file_downmix_mode = None if file_no_downmix else effective_downmix_mode
            # Explicit --norm-i wins; otherwise the default follows this file's effective
            # downmix mode (None for --no-downmix or a *nodownmix.mkv tag -> -23 LUFS).
            file_norm_i = norm_i if norm_i is not None else default_norm_i(file_downmix_mode)
            print(f"STARTING LOG FOR: {file_path.name}")
            print(f"Processing started at: {date_for_runtime_calc}")
            print(f"Full input file path: {file_path.resolve()}")
            print(f"No-downmix: {no_downmix_reason}")
            if file_downmix_mode:
                print(f"Downmix mode: {file_downmix_mode} (applies to all audio tracks with >2 channels)")
            if no_norm:
                print("Normalization: DISABLED (--no-norm)")
            else:
                if norm_i is not None:
                    norm_source = "--norm-i"
                elif file_downmix_mode is not None:
                    norm_source = f"default for {file_downmix_mode} downmix"
                else:
                    norm_source = "default without downmix"
                print(
                    f"Normalization target: {file_norm_i} LUFS ({norm_source})  |  "
                    f"True-peak ceiling: {effective_norm_tp} dBTP  |  "
                    "Linear gain (target auto-lowered if peaks require)"
                )
            print("Post-encode verification: " + ("enabled" if verify else "DISABLED (--no-verify)"))
            print(
                f"Audio resampler: {'soxr (high-precision)' if has_soxr else 'swr (default)'} "
                "(non-48 kHz sources only)"
            )
            print("----")

            print(f"Analyzing file: {os.path.relpath(file_path)}")
            media_info = mediainfo_json(file_path)
            track = video_track(media_info)
            audio_meta, sub_meta = collect_track_meta(file_path)
            is_vfr, target_cfr_fps = detect_vfr(media_info)

            autocrop_filter = None
            if autocrop:
                print("--- Running autocrop detection ---")
                autocrop_filter = detect_autocrop_filter(
                    str(file_path.resolve()), reserved_threads=reserved_threads
                )
                if autocrop_filter:
                    print(f"    - Autocrop filter detected: {autocrop_filter}")

            encoded_video_file, extra_temps = convert_video(
                file_path,
                is_vfr,
                target_cfr_fps,
                track,
                autocrop_filter=autocrop_filter,
                preset_override=preset,
                crf_override=crf,
                grain=grain,
                tune_override=tune,
                lp_override=lp,
                workers_override=workers,
                reserved_threads=reserved_threads,
                svt_caps=svt_caps,
            )

            muxed = Path(f"output-{file_path.name}")
            extra_temps.append(muxed)
            audio_plan = None
            if file_is_usable(muxed) and audio_drc == "off" and not audio_restore:
                print(f"    - Reusing remuxed output (resume): {muxed}")
                audio_status = "resumed remux (Opus measurements not repeated)"
            else:
                audio_temp_dir = tempfile.mkdtemp(prefix="audio_tmp_")
                print(f"Audio temporary directory created at: {audio_temp_dir}")
                audio_plan = process_audio_tracks(
                    file_path,
                    audio_temp_dir,
                    downmix_mode=file_downmix_mode,
                    norm_i=file_norm_i,
                    norm_tp=effective_norm_tp,
                    no_norm=no_norm,
                    has_soxr=has_soxr,
                    verify=verify,
                    audio_drc=audio_drc,
                    audio_restore=audio_restore,
                )
                audio_status = audio_verification_status(audio_plan, verify)
                mux_final(
                    muxed, encoded_video_file, file_path, audio_plan,
                    clean_fonts=not no_font_clean,
                    work_dir=audio_temp_dir,
                )

            strip_titles(muxed)
            restore_track_meta(muxed, audio_meta, sub_meta)
            if verify:
                mux_warnings = verify_final_mkv(file_path, muxed, audio_plan, file_downmix_mode)
                if mux_warnings:
                    audio_status += f", {len(mux_warnings)} final MKV WARNING(S) — see log"

            print("Moving files to final destinations...")
            shutil.move(str(file_path), DIR_ORIGINAL / file_path.name)
            shutil.move(str(muxed), DIR_COMPLETED / file_path.name)

            print("Cleaning up temporary files (after successful processing)...")
            for temp_vid_file in video_temp_files(current_dir, file_path, extra_temps):
                if temp_vid_file.exists() and temp_vid_file.resolve() != (DIR_COMPLETED / file_path.name).resolve():
                    print(f"    Deleting: {temp_vid_file}")
                    temp_vid_file.unlink(missing_ok=True)

        except Exception as e:
            print(f"ERROR: An error occurred while processing '{file_path.name}': {e}", file=sys.stderr)
            original_stderr_console.write(
                f"ERROR during processing of '{file_path.name}': {e}\nSee log '{log_file_path}' for details.\n"
            )
            processing_error_occurred = True
        finally:
            if audio_temp_dir and Path(audio_temp_dir).exists():
                shutil.rmtree(audio_temp_dir, ignore_errors=True)
            runtime = datetime.now() - date_for_runtime_calc
            runtime_str = str(runtime).split(".")[0]
            print(f"FINISHED LOG FOR: {file_path.name}")
            print(f"\nTotal runtime for this file: {runtime_str}")
            try:
                sys.stdout.flush()
                sys.stderr.flush()
            except Exception:
                pass
            if sys.stdout != original_stdout_console:
                sys.stdout = original_stdout_console
            if sys.stderr != original_stderr_console:
                sys.stderr = original_stderr_console
            if log_file_handle:
                log_file_handle.close()

            if processing_error_occurred:
                failed_this_run.add(file_path.resolve())
                if file_path.exists():
                    failed_dest = DIR_FAILED / file_path.name
                    shutil.move(str(file_path), failed_dest)
                    original_stderr_console.write(
                        f"Moved to {failed_dest}. Intermediates were kept so a retry can resume.\n"
                    )
                original_stderr_console.write(f"File: {file_path.name}\n")
                original_stderr_console.write(f"Log: {log_file_path}\n")
                original_stderr_console.write(f"Runtime: {runtime_str}\n")
                batch_results.append((file_path.name, f"FAILED (see {log_file_path})"))
            else:
                original_stdout_console.write(f"File: {file_path.name}\n")
                original_stdout_console.write(f"Log: {log_file_path}\n")
                if audio_status:
                    original_stdout_console.write(f"Audio: {audio_status}\n")
                original_stdout_console.write(f"Runtime: {runtime_str}\n")
                batch_results.append((file_path.name, f"OK — audio: {audio_status or 'n/a'}"))

    print_batch_summary(batch_results)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description=(
            "Batch-process MKV files with av1an + SVT-AV1-Essential. "
            "Auto-detects SDR/HDR and 1080p/4K. Audio is two-pass EBU R128 pure-linear "
            "loudness-normalized Opus (optional stereo downmix, post-encode verification) "
            "or AAC/Opus remux; "
            "final mkvmerge is this script."
        )
    )
    downmix_group = parser.add_mutually_exclusive_group()
    downmix_group.add_argument(
        "--downmix",
        nargs="?",
        const=DEFAULT_DOWNMIX_MODE,
        default=None,
        choices=DOWNMIX_MODES,
        metavar="MODE",
        help=(
            "Stereo downmix profile for multi-channel (>2ch) tracks (including >2ch AAC/Opus): "
            "'nightmode' (default, Jellyfin NightmodeDialogue), "
            "'balanced' (+6 dB dialogue lift, fuller music/ambience), "
            "'standard' (neutral ITU-R BS.775 / RFC 7845), or "
            f"'lfe' (cinematic full-range fold-down that keeps the LFE: zero-phase {LFE_LOWPASS_HZ} Hz "
            "4th-order Butterworth LFE low-pass, LFE mixed at 0.8 / -1.9 dB). "
            "Downmixing is enabled by default unless --no-downmix or a *nodownmix.mkv tag is used."
        ),
    )
    downmix_group.add_argument(
        "--no-downmix",
        action="store_true",
        help=(
            "Preserve surround, remuxing Opus-incompatible layouts (keeps >2ch AAC/Opus by default, "
            f"defaults loudness target to {DEFAULT_NORM_I} LUFS unless --norm-i is set). "
            "Can also be enabled per file by ending the filename with 'nodownmix' before '.mkv' "
            "(e.g. Movie.2016.GROUP.nodownmix.mkv, case-insensitive; tag is kept on the output)."
        ),
    )
    parser.add_argument(
        "--autocrop",
        action="store_true",
        help="Automatically detect and crop black bars from video using cropdetect.",
    )
    parser.add_argument(
        "--preset",
        type=int,
        default=None,
        help=(
            f"Override SVT-AV1 preset. Default: {PRESET_1080} if height<={HEIGHT_4K} and SDR, "
            f"else {PRESET_4K}."
        ),
    )
    parser.add_argument(
        "--crf",
        type=int,
        default=None,
        help=f"Override SVT-AV1 CRF. Default: {DEFAULT_CRF} for all resolutions (SDR and HDR).",
    )
    parser.add_argument(
        "--grain",
        type=int,
        default=None,
        metavar="N",
        help=(
            "SVT-AV1-Essential --film-grain level (-1 to 50). "
            f"Default: {DEFAULT_GRAIN} (automatic non-denoising grain analysis, with --fgs-seed {DEFAULT_FGS_SEED}; "
            "requires SVT-AV1-Essential v4.3.1-Essential-fast / 2a341eb3+). "
            "Pass 0 to disable film grain synthesis, or 1-50 for a fixed grain level."
        ),
    )
    parser.add_argument(
        "--tune",
        type=int,
        choices=sorted(TUNE_NAMES),
        default=None,
        help=(
            "SVT-AV1-Essential --tune: optimize the encoding process for different desired outcomes "
            "[0 = VQ, 1 = PSNR, 2 = SSIM, 3 = IQ (Image Quality), 4 = MS_SSIM] "
            f"(default: {DEFAULT_TUNE} = {TUNE_NAMES[DEFAULT_TUNE]})."
        ),
    )
    parser.add_argument(
        "--lp",
        type=int,
        default=None,
        metavar="N",
        help=(
            "Override SVT-AV1-Essential --lp (LevelOfParallelism 0-6) per av1an worker. "
            f"Default: {DEFAULT_LP_1080} if height<={HEIGHT_4K}, else {DEFAULT_LP_4K}. "
            "Workers and --set-thread-affinity scale automatically with --lp. "
            "0 lets a single worker auto-size to the allowed CPUs."
        ),
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=None,
        metavar="N",
        help=(
            "Override av1an -w. Default scales with --lp after reserving the last "
            f"{AV1AN_RESERVED_THREADS} logical CPUs (allowed//2 for --lp 2 at <={HEIGHT_4K}p, "
            f"allowed//5 for --lp 4 at >{HEIGHT_4K}p → 15 and 6 on a 32-thread CPU)."
        ),
    )
    parser.add_argument(
        "--reserve-threads",
        type=int,
        default=AV1AN_RESERVED_THREADS,
        metavar="N",
        help=(
            "Logical CPUs left free for the OS / remote access "
            f"(default: {AV1AN_RESERVED_THREADS}; 32 threads → 30 allowed CPUs)."
        ),
    )
    parser.add_argument(
        "--audio-drc",
        choices=("off", *AUDIO_DRC_PRESETS),
        default="off",
        help="Compress dynamics and limit peaks at --norm-tp for mono/stereo output (default: off).",
    )
    parser.add_argument(
        "--audio-restore",
        type=parse_audio_restore,
        default=(),
        metavar="FILTERS",
        help="Comma-separated restoration filters in processing order: declick,declip,fft,nlmeans. "
             "Restoration or active DRC re-encodes otherwise untouched AAC/Opus tracks.",
    )
    parser.add_argument(
        "--norm-i",
        type=float,
        default=None,
        metavar="LUFS",
        help=(
            "Target integrated loudness in LUFS. Reached with one linear gain when the "
            "true-peak ceiling allows it, otherwise auto-lowered. "
            f"Default per file: {DEFAULT_NORM_I} with --no-downmix or a nodownmix tag (EBU R128), "
            f"{DEFAULT_NORM_I_BY_DOWNMIX['nightmode']} for nightmode/balanced downmix "
            f"(dialogue-forward TV/laptop), {DEFAULT_NORM_I_BY_DOWNMIX['standard']} for "
            "standard/lfe downmix (cinematic full-range stereo). An explicit value always wins."
        ),
    )
    parser.add_argument(
        "--norm-tp",
        type=float,
        default=DEFAULT_NORM_TP,
        metavar="dBTP",
        help=(
            f"True-peak ceiling in dBTP (default: {DEFAULT_NORM_TP}; leaves headroom "
            "for Opus coding overshoot, typically 0.1-0.7 dB)."
        ),
    )
    parser.add_argument(
        "--no-norm",
        action="store_true",
        help="Disable loudness normalization completely (single-pass audio encode).",
    )
    parser.add_argument(
        "--verify",
        dest="verify",
        action="store_true",
        default=True,
        help=(
            "Re-measure every encoded Opus track (EBU R128 loudness, true peak, LRA, duration) "
            "and warn about clipping risk, true-peak overshoot, loudness drift, "
            "silence/corruption or duration mismatches. Check final MKV streams and A/V starts (default: on)."
        ),
    )
    parser.add_argument(
        "--no-verify",
        dest="verify",
        action="store_false",
        help="Skip post-encode Opus measurements and final MKV stream checks.",
    )
    parser.add_argument(
        "--nofontsclean", "-nfc",
        action="store_true",
        help="Keep every font attachment. Default: drop fonts not used by remaining ASS/SSA tracks. A font that cannot be read is kept.",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Check required tools, SvtAv1EncApp capabilities, VapourSynth/ffms2, and fonttools, then exit. Does not encode.",
    )
    args = parser.parse_args()
    if not args.no_norm and args.norm_i is not None and not (
        math.isfinite(args.norm_i) and NORM_I_RANGE[0] <= args.norm_i <= NORM_I_RANGE[1]
    ):
        parser.error(f"--norm-i must be between {NORM_I_RANGE[0]} and {NORM_I_RANGE[1]} LUFS.")
    if not args.no_norm or args.audio_drc != "off":
        if not (math.isfinite(args.norm_tp) and NORM_TP_RANGE[0] <= args.norm_tp <= NORM_TP_RANGE[1]):
            parser.error(f"--norm-tp must be between {NORM_TP_RANGE[0]} and {NORM_TP_RANGE[1]} dBTP.")
    if args.grain is not None and not (-1 <= args.grain <= 50):
        parser.error("--grain must be between -1 and 50")
    main(
        no_downmix=args.no_downmix,
        downmix_mode=args.downmix or DEFAULT_DOWNMIX_MODE,
        autocrop=args.autocrop,
        preset=args.preset,
        crf=args.crf,
        grain=args.grain,
        tune=args.tune,
        norm_i=args.norm_i,
        norm_tp=args.norm_tp,
        no_norm=args.no_norm,
        audio_drc=args.audio_drc,
        audio_restore=args.audio_restore,
        verify=args.verify,
        no_font_clean=args.nofontsclean,
        check_only=args.check,
        lp=args.lp,
        workers=args.workers,
        reserved_threads=args.reserve_threads,
    )
