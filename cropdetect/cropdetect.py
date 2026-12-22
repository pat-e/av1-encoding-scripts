#!/usr/bin/env python3

"""Recommend a safe FFmpeg crop, including short artistic aspect-ratio inserts.

Different "odd frames" problems are handled separately:

* Opening logos / end credits (first and last 5% by default) are ignored.
  Scrolling credits are a sea of black with a small text column, so cropdetect
  reports a much *tighter* window and would cut the movie. Logos are often a
  different AR. Neither should vote.
* Dirt / reel flakes: a bright speck in the letterbox makes cropdetect report a
  *larger* picture. A luma check on those bar strips still sees almost-black
  (one speck does not move YAVG), so the expansion is ignored. Brief hits are
  also ignored by --min-insert.
* Too-dark scenes: cropdetect treats dark picture as extra bars and reports a
  *tighter* crop. Frames with low full-frame YAVG (normalized to 8-bit 0–255)
  only vote if they expand beyond the bright majority. Detections strictly inside
  the majority crop also cannot falsely trigger mixed-AR warnings.
* Artistic AR changes (Fallout 4:3 flashback, IMAX, open matte): these last
  *seconds*, and the would-be bars are full of picture (bar YAVG jumps vs the
  majority letterbox). They are kept; the recommended crop is the outer box.
"""

import argparse
import json
import math
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed

COLOR_GREEN = "\033[92m"
COLOR_RED = "\033[91m"
COLOR_YELLOW = "\033[93m"
COLOR_RESET = "\033[0m"

# Normalized 0..1 limit (24/255 = FFmpeg's default) scales automatically to
# 8-bit (24), 10-bit (96), and 12-bit (385) sources. Passing integer 24 breaks
# 10-bit limited-range video where black bars sit at Y=64.
# reset=1 recalculates per frame; skip=0 avoids skipping the first 2 frames.
CROPDETECT_LIMIT = 24.0 / 255.0
CROPDETECT_FILTER = f"cropdetect=limit={CROPDETECT_LIMIT:.7f}:round=2:reset=1:skip=0"

# Full-frame YAVG on 8-bit full-range gray (0=black, 255=white).
# Below this, cropdetect sees dark picture as bars (false tight crop).
DEFAULT_LUMA_MIN = 16.0
# Bar-strip YAVG must beat the majority-letterbox baseline by this much (0–255)
# to count as real picture. A flake leaves bar YAVG almost unchanged.
DEFAULT_BAR_DELTA = 12.0
# Opening logos and scrolling end credits. Not used for artistic inserts in the body.
DEFAULT_EDGE_FRAC = 0.05
# A different AR must last at least this long in the body before it can veto the
# majority crop. Dirt/flakes are 1–2 frames; a Fallout flashback is seconds.
DEFAULT_MIN_INSERT = 6.0

# Auto mode uses keyframe-only scanning (-skip_frame nokey) for files up to this
# size when the codec is inter-frame; larger files (e.g. 50+ GB UHD remuxes over
# HDD/NAS) fall back to fast keyframe-seeking so they don't read tens of GBs.
AUTO_KEYFRAME_MAX_BYTES = 20 * 1024 * 1024 * 1024  # 20 GiB
INTRA_ONLY_CODECS = frozenset({
    "prores", "dnxhd", "mjpeg", "ffv1", "rawvideo", "utvideo",
    "huffyuv", "ffvhuff", "magicyuv", "cfhd", "v210", "v410",
})
TARGET_AUTO_SEEKS = 360
MAX_KEYFRAME_SPAN = 12.0
MAX_BAR_LUMA_SAMPLES = 24

XY_TOL = 8
SIZE_TOL = 16
AR_TOLERANCE = 0.03

CROP_LINE_RE = re.compile(r"\bt:([0-9.-]+).*?\bcrop=(-?\d+):(-?\d+):(\d+):(\d+)")
EDGES_RE = re.compile(r"\bx1:(\d+) x2:(\d+) y1:(\d+) y2:(\d+)")
YAVG_LINE_RE = re.compile(r"lavfi\.signalstats\.YAVG=([0-9.]+)")

KNOWN_ASPECT_RATIOS = (
    {"name": "HDTV (16:9)", "ratio": 16 / 9},
    {"name": "Widescreen (Scope)", "ratio": 2.39},
    {"name": "Widescreen (CinemaScope)", "ratio": 2.35},
    {"name": "Widescreen (Flat)", "ratio": 1.85},
    {"name": "IMAX Digital (1.90:1)", "ratio": 1.90},
    {"name": "Fullscreen (4:3)", "ratio": 4 / 3},
    {"name": "IMAX 70mm (1.43:1)", "ratio": 1.43},
)


def check_prerequisites():
    print("--- Prerequisite Check ---")
    all_found = True
    for tool in ["ffmpeg", "ffprobe"]:
        if not shutil.which(tool):
            print(f"Error: '{tool}' command not found. Is it installed and in your PATH?")
            all_found = False
    if not all_found:
        sys.exit(1)
    print("All required tools found.")


def format_timestamp(seconds):
    seconds = max(0, int(seconds))
    hours, rem = divmod(seconds, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def parse_crop_string(crop_str):
    try:
        _, values = crop_str.split("=")
        w, h, x, y = map(int, values.split(":"))
        return {"w": w, "h": h, "x": x, "y": y}
    except (ValueError, IndexError, AttributeError):
        return None


def crop_to_string(rect):
    return f"crop={rect['w']}:{rect['h']}:{rect['x']}:{rect['y']}"


def available_cpus():
    try:
        return len(os.sched_getaffinity(0))
    except (AttributeError, OSError):
        return os.cpu_count() or 2


def crops_similar(a, b, xy_tol=XY_TOL, size_tol=SIZE_TOL):
    return (
        abs(a["x"] - b["x"]) <= xy_tol
        and abs(a["y"] - b["y"]) <= xy_tol
        and abs(a["w"] - b["w"]) <= size_tol
        and abs(a["h"] - b["h"]) <= size_tol
    )


def crop_contained_in(inner, outer, margin=0):
    """True if inner's picture lies fully inside outer (with optional px margin)."""
    return (
        inner["x"] >= outer["x"] - margin
        and inner["y"] >= outer["y"] - margin
        and inner["x"] + inner["w"] <= outer["x"] + outer["w"] + margin
        and inner["y"] + inner["h"] <= outer["y"] + outer["h"] + margin
    )


def median(values):
    vals = sorted(v for v in values if v is not None and math.isfinite(v))
    if not vals:
        return None
    mid = len(vals) // 2
    if len(vals) % 2:
        return vals[mid]
    return 0.5 * (vals[mid - 1] + vals[mid])


def pick_evenly(items, max_count):
    if len(items) <= max_count:
        return list(items)
    if max_count <= 1:
        return [items[len(items) // 2]]
    step = (len(items) - 1) / (max_count - 1)
    return [items[round(i * step)] for i in range(max_count)]


def expanding_bar_regions(majority, candidate, video_w, video_h, min_side=2):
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


def is_major_crop(crop_str, video_w, video_h, min_crop_size):
    parsed = parse_crop_string(crop_str)
    if not parsed:
        return False
    top = parsed["y"]
    bottom = video_h - (parsed["y"] + parsed["h"])
    left = parsed["x"]
    right = video_w - (parsed["x"] + parsed["w"])
    return max(top, bottom, left, right) >= min_crop_size


def is_full_frame(crop_str, video_w, video_h):
    parsed = parse_crop_string(crop_str)
    return bool(parsed and parsed["w"] == video_w and parsed["h"] == video_h)


def is_edge_timestamp(ts, duration, edge_frac):
    if duration <= 0 or edge_frac <= 0:
        return False
    edge = duration * edge_frac
    return ts < edge or ts > duration - edge


def sample_times(duration, interval):
    if duration <= 0:
        return [0.0]
    end = max(0.0, duration - 0.20)
    times = []
    t = 0.0
    while t <= end + 1e-9:
        times.append(round(t, 3))
        t += interval
    return times


def parse_crop_and_luma_stderr(stderr_text, base_ts=0.0):
    """Pair each cropdetect line with the matching signalstats YAVG line."""
    samples = []
    pending_crop = None
    pending_ts = None
    for line in stderr_text.splitlines():
        m_crop = CROP_LINE_RE.search(line)
        if m_crop:
            if pending_crop is not None:
                samples.append({"ts": pending_ts, "crop": pending_crop, "luma": None})
            raw_t = float(m_crop.group(1))
            w, h, x, y = map(int, m_crop.groups()[1:])
            # Even round=2 can shrink a picture starting on an odd row.
            # Keep raw edges until the final outward alignment.
            edges = EDGES_RE.search(line)
            if edges:
                x, right, y, bottom = map(int, edges.groups())
                w, h = right - x + 1, bottom - y + 1
            pending_ts = max(0.0, base_ts + raw_t)
            # On solid black frames FFmpeg emits inverted bounds.
            pending_crop = f"crop={w}:{h}:{x}:{y}" if w > 0 and h > 0 else ""
            continue
        if pending_crop is not None:
            m_yavg = YAVG_LINE_RE.search(line)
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


def build_sample_vf():
    # cropdetect runs at full native resolution; signalstats runs on a tiny
    # 8-bit full-range gray copy (0=black, 255=white) for speed and bit-depth
    # independence across 8/10/12-bit SDR & HDR sources.
    return (
        f"{CROPDETECT_FILTER},"
        "scale=w='min(iw,160)':h=-2:flags=fast_bilinear,"
        "format=gray,signalstats,metadata=mode=print:key=lavfi.signalstats.YAVG"
    )


def run_analysis_command(args, timeout, stop_event=None):
    """Drain both pipes while allowing the pool to cancel an active seek."""
    if stop_event is not None and stop_event.is_set():
        raise RuntimeError("Analysis cancelled")
    with subprocess.Popen(
        args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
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


def run_tasks(worker, tasks, num_workers, label, allow_partial=False):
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
    pool = ThreadPoolExecutor(max_workers=workers)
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


def read_crop_samples(args, start, timeout, stop_event):
    result = run_analysis_command(args, timeout, stop_event)
    samples = parse_crop_and_luma_stderr(result.stderr, base_ts=start)
    if not samples and (not result.stderr.strip() or "Output file is empty" in result.stderr
                        or re.search(r"frame=\s*0\s+fps=.*Lsize=", result.stderr)):
        # A keyframe window can straddle a GOP. A seek can land beyond video EOF.
        return []
    if not samples or any(s["luma"] is None for s in samples):
        raise RuntimeError(f"Missing FFmpeg crop or luma output: {result.stderr.strip()[-500:]}")
    return samples


def scan_keyframe_chunk(task_args, stop_event):
    start, length, input_file, video_stream_idx = task_args
    args = [
        "ffmpeg", "-hide_banner", "-nostdin",
        "-threads", "1", "-filter_threads", "1", "-skip_frame", "nokey",
        "-ss", f"{start:.3f}", "-t", f"{length:.3f}", "-i", input_file,
        "-map", f"0:{video_stream_idx}", "-an", "-sn", "-dn",
        "-vf", build_sample_vf(), "-f", "null", "-",
    ]
    try:
        samples = read_crop_samples(args, start, 300, stop_event)
        samples = [s for s in samples if start <= s["ts"] <= start + length + 0.5]
        return {"ts": start, "samples": samples, "error": None}
    except (OSError, RuntimeError) as exc:
        return {"ts": start, "samples": [], "error": str(exc)}


def run_keyframe_scan(input_file, duration, video_stream_idx, num_workers):
    chunks = max(1, min(num_workers * 2, int(duration // 15)))
    length = duration / chunks
    tasks = [(round(i * length, 3), round(length, 3), input_file, video_stream_idx)
             for i in range(chunks)]
    results = run_tasks(scan_keyframe_chunk, tasks, num_workers, "Keyframe scan")
    if any(not chunk["samples"] for chunk in results):
        print("Empty keyframe window. Rechecking the entire video with accurate seeks.")
        return []
    return unique_samples([s for chunk in results for s in chunk["samples"]])


def analyze_seek_sample(task_args, stop_event):
    seek_time, input_file, video_stream_idx = task_args[:3]
    accurate = len(task_args) > 3 and task_args[3]
    args = [
        "ffmpeg", "-hide_banner", "-nostdin",
        "-threads", "1", "-filter_threads", "1",
        *([] if accurate else ["-noaccurate_seek"]),
        "-ss", f"{seek_time:.3f}", "-i", input_file,
        "-map", f"0:{video_stream_idx}", "-frames:v", "1", "-an", "-sn", "-dn",
        "-vf", "trim=end_frame=1," + build_sample_vf(), "-f", "null", "-",
    ]
    try:
        samples = read_crop_samples(args, seek_time, 60, stop_event)
        if not samples:
            return {"ts": seek_time, "empty": True, "error": None}
        return {**samples[0], "error": None}
    except (OSError, RuntimeError) as exc:
        return {"ts": seek_time, "crop": None, "luma": None, "error": str(exc)}


def run_seek_samples(input_file, times, video_stream_idx, num_workers, label, accurate=False):
    tasks = [(t, input_file, video_stream_idx, accurate) for t in times]
    results = run_tasks(analyze_seek_sample, tasks, num_workers, label)
    samples = [r for r in results if not r.get("empty")]
    if len(samples) < len(results):
        print(f"{label}: skipped {len(results) - len(samples)} empty video seek(s).")
    return samples


def unique_samples(samples):
    # Fast seeks can all land on the same preceding keyframe.
    return sorted({round(s["ts"], 3): s for s in samples}.values(), key=lambda s: s["ts"])


def attach_sample_durations(samples, duration):
    ordered = unique_samples(samples)
    for i, sample in enumerate(ordered):
        end = ordered[i + 1]["ts"] if i + 1 < len(ordered) else duration
        sample["dt"] = min(MAX_KEYFRAME_SPAN, max(0.0, end - sample["ts"]))
    return ordered


def analyze_bar_luma(task_args, stop_event):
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
        result = run_analysis_command(args, 60, stop_event)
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


def run_bar_luma(input_file, video_stream_idx, times, crops, num_workers, label):
    tasks = [(t, input_file, video_stream_idx, crops) for t in times]
    return run_tasks(analyze_bar_luma, tasks, num_workers, label, allow_partial=True)


def aspect_label(rect, sar):
    ratio = rect["w"] * sar / rect["h"]
    closest = min(KNOWN_ASPECT_RATIOS, key=lambda ar: abs(ratio - ar["ratio"]))
    if abs(ratio / closest["ratio"] - 1) < AR_TOLERANCE:
        return closest["name"]
    return None


def calculate_bounding_box(rects):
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


def cluster_samples(samples, first_center=None):
    """Group similar crops by position and size so 2.39 and 4:3 stay apart.

    Uses the cluster's modal `center` as its representative crop rather than the
    max outlier across the tolerance bucket. Sustained variants are unioned later.
    """
    remaining = list(samples)
    clusters = []
    while remaining:
        counts = Counter(s["crop"] for s in remaining)
        center_str = first_center or counts.most_common(1)[0][0]
        first_center = None
        center = parse_crop_string(center_str)
        members = []
        rest = []
        for sample in remaining:
            parsed = parse_crop_string(sample["crop"])
            if center and parsed and crops_similar(parsed, center):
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


def classify_clusters(clusters, duration, edge_frac, min_insert, majority_crop):
    """Keep sustained body clusters and send isolated expansions for verification."""
    total = sum(c["count"] for c in clusters)
    body, edge_only, noise = [], [], []
    maj = parse_crop_string(majority_crop)
    for cluster in clusters:
        members = [s for s in cluster["members"]
                   if not is_edge_timestamp(s["ts"], duration, edge_frac)]
        cluster["body_members"] = members
        cluster["body_timestamps"] = [s["ts"] for s in members]
        cluster["percentage"] = cluster["count"] * 100 / total
        cluster["body_duration"] = sum(s["dt"] for s in members)
        if not members:
            edge_only.append(cluster)
            continue
        cand = parse_crop_string(cluster["center"])
        expanding = not crop_contained_in(cand, maj, margin=0)
        if cluster["body_duration"] >= min_insert - 1e-6 or (expanding and len(members) == 1):
            body.append(cluster)
        else:
            noise.append(cluster)
    return body, edge_only, noise


def insert_boundary_times(clusters, samples, maj, min_insert, duration, edge_frac):
    """Test whether a short expansion began between the preceding keyframes."""
    previous = {b["ts"]: a["ts"] for a, b in zip(samples, samples[1:])}
    times = set()
    for cluster in clusters:
        missing = min_insert - cluster["body_duration"]
        if missing <= 1e-6 or crop_contained_in(parse_crop_string(cluster["center"]), maj, margin=0):
            continue
        # A cluster may contain several runs or fluctuate between similar crops.
        stamps = set(cluster["body_timestamps"])
        for start in stamps:
            prev = previous.get(start, -1.0)
            if prev in stamps:
                continue
            t = round(start - missing, 3)
            if (prev < t < start and t >= 0 and not is_edge_timestamp(t, duration, edge_frac)):
                times.add(t)
    return sorted(times)


def verify_expanding_clusters(
    body, noise, majority_crop, input_file, video_stream_idx, video_w, video_h,
    duration, num_workers, bar_delta, min_insert, debug=False,
):
    """Compare expansions with the same pixels on bright majority frames."""
    majority = next((c for c in body if c["center"] == majority_crop), None)
    if not majority:
        return []
    maj = parse_crop_string(majority_crop)

    def check_bars(members, bars, label, base_times, baselines):
        missing = [bar for bar in bars if bar not in baselines]
        if missing:
            hits = run_bar_luma(input_file, video_stream_idx, base_times, missing,
                                num_workers, "Bar luma (baseline)")
            valid = [h["bar_luma"] for h in hits if h["bar_luma"] is not None]
            for bar in missing:
                baselines[bar] = (median([v[bar] for v in valid])
                                  if len(valid) >= min(2, len(hits)) else None)
        if any(baselines[bar] is None for bar in bars):
            return None, None

        checks = pick_evenly(members, MAX_BAR_LUMA_SAMPLES)
        spans = {s["ts"]: s["dt"] for s in checks}
        single_hit_probe = len(checks) == 1
        if single_hit_probe:
            # A seek may land anywhere inside the insert. Check both sides.
            t0 = checks[0]["ts"]
            for offset in (-0.45, 0.45):
                t = round(t0 + offset * min_insert, 3)
                if 0 <= t < duration - 0.2:
                    spans[t] = 0.0

        hits = run_bar_luma(input_file, video_stream_idx, sorted(spans), bars,
                            num_workers, f"Bar luma ({label})")
        valid = [h for h in hits if h["bar_luma"] is not None]
        picture = [h for h in valid if any(
            h["bar_luma"][bar] >= baselines[bar] + bar_delta for bar in bars
        )]
        bar_median = median([max(h["bar_luma"].values()) for h in valid])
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
        return pick_evenly([s["ts"] for s in cluster["body_members"]
                            if s["crop"] == cluster["center"]], 8)

    base_times = center_times(majority)
    baselines = {}
    kept = [majority]
    for cluster in body:
        if cluster is majority:
            continue
        cand = parse_crop_string(cluster["center"])
        bars = expanding_bar_regions(maj, cand, video_w, video_h)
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
        cluster["bounds"] = cluster_bounds(cluster, min_insert, confirm_single)
    return kept


def cluster_bounds(cluster, min_insert, confirm_single):
    """Pool support independently for each edge, even when exact crops vary."""
    def edges(rect):
        x, y = rect["x"], rect["y"]
        return x, y, x + rect["w"], y + rect["h"]

    left, top, right, bottom = edges(parse_crop_string(cluster["center"]))
    hits = [{}, {}, {}, {}]
    for sample in cluster["body_members"]:
        x, y, r, b = edges(parse_crop_string(sample["crop"]))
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


def recommend_from_clusters(body_clusters, video_w, video_h, min_crop, sar):
    rects = [cluster["bounds"] for cluster in body_clusters]
    box = parse_crop_string(calculate_bounding_box(rects))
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
    recommended = crop_to_string(aligned)
    label = aspect_label(aligned, sar)
    if is_full_frame(recommended, video_w, video_h):
        kind = "full"
    elif not is_major_crop(recommended, video_w, video_h, min_crop):
        kind = "tiny"
    else:
        kind = "single" if len(body_clusters) == 1 else "mixed"
    return recommended, label, kind


def print_cluster_lines(clusters, significant, note_mixed=False):
    for cluster in clusters:
        label = f"'{cluster['ar_label']}'" if cluster["ar_label"] else "Custom AR"
        ts = cluster["timestamps"]
        span = f"{format_timestamp(ts[0])}–{format_timestamp(ts[-1])}" if ts else "?"
        body_n = len(cluster.get("body_timestamps") or [])
        if note_mixed:
            tag = "Primary" if cluster in significant else "Minority / artistic AR"
        else:
            tag = "body"
        print(
            f"  - {label} ({cluster['center']}) in {cluster['percentage']:.1f}% of samples, "
            f"{span} ({body_n} body hits, {tag})"
        )


def resolve_scan_mode(scan_mode, interval, duration, codec_name, file_size):
    """Choose between fast keyframe scanning and fast keyframe seeking."""
    if interval is not None:
        return "seek", float(interval), "explicit --interval"
    if scan_mode == "keyframes":
        return "keyframes", None, "explicit --scan keyframes"
    if scan_mode == "seek":
        eff = round(max(2.0, min(10.0, duration / TARGET_AUTO_SEEKS)), 2)
        return "seek", eff, "explicit --scan seek"

    # Auto mode
    if codec_name and codec_name.lower() in INTRA_ONLY_CODECS:
        eff = round(max(2.0, min(10.0, duration / TARGET_AUTO_SEEKS)), 2)
        return "seek", eff, f"intra-only codec ({codec_name})"
    if file_size > AUTO_KEYFRAME_MAX_BYTES:
        eff = round(max(2.0, min(10.0, duration / TARGET_AUTO_SEEKS)), 2)
        size_gb = file_size / (1024 ** 3)
        return "seek", eff, f"large file ({size_gb:.1f} GiB > 20 GiB)"
    return "keyframes", None, "auto (keyframe scan)"


def collect_samples(input_file, duration, video_stream_idx, num_workers, scan_mode,
                    effective_interval, min_insert, verify):
    accurate = duration <= 15
    if scan_mode == "keyframes":
        samples = run_keyframe_scan(input_file, duration, video_stream_idx, num_workers)
        if len(samples) >= 5 and not accurate:
            return attach_sample_durations(samples, duration)
        print("Using accurate interior seeks for short or sparse video.")
        effective_interval = max(2.0, min(10.0, duration / TARGET_AUTO_SEEKS))
        accurate = True

    step = effective_interval
    if accurate:
        step = min(step, min_insert / 2, duration / 4)
    times = sample_times(duration, step)
    samples = unique_samples(run_seek_samples(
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
            samples.extend(run_seek_samples(
                input_file, gap_times, video_stream_idx, num_workers, "Accurate gap fill", accurate=True
            ))
    samples = attach_sample_durations(samples, duration)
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
            samples.extend(run_seek_samples(
                input_file, boundary_times, video_stream_idx, num_workers,
                "Accurate insert boundaries", accurate=True,
            ))
            samples = attach_sample_durations(samples, duration)
    return samples


def analyze_video(
    input_file, duration, width, height, video_stream_idx, num_workers,
    significant_crop_threshold, min_crop, scan_mode, effective_interval,
    edge_frac, luma_min, min_insert, bar_delta, verify, debug=False, sar=1.0,
):
    if duration < 15:
        edge_frac = 0.0
    usable_body_duration = duration * (1 - 2 * edge_frac)
    min_insert = min(min_insert, max(1.0, usable_body_duration * 0.5))
    print(f"Edge ignore: first/last {edge_frac * 100:.1f}%, minimum insert: {min_insert:g}s")
    samples = collect_samples(input_file, duration, video_stream_idx, num_workers,
                              scan_mode, effective_interval, min_insert, verify)
    bright_body = [s for s in samples if s["crop"] and s["luma"] >= luma_min
                   and not is_edge_timestamp(s["ts"], duration, edge_frac)]
    if not bright_body:
        if all(s["luma"] < luma_min for s in samples):
            print("All samples too dark to determine a safe crop.")
        else:
            print("No usable bright samples in the body. Skipping crop.")
        return None

    majority_crop = cluster_samples(bright_body)[0]["center"]
    maj = parse_crop_string(majority_crop)

    def group_samples(samples):
        bright = [s for s in samples if s["crop"] and s["luma"] >= luma_min]
        dark_expansions = [
            s for s in samples if s["crop"] and s["luma"] < luma_min
            and not crop_contained_in(parse_crop_string(s["crop"]), maj, margin=0)
        ]
        clusters = cluster_samples(bright + dark_expansions, first_center=majority_crop)
        body, edge_only, noise = classify_clusters(
            clusters, duration, edge_frac, min_insert, majority_crop
        )
        return clusters, body, edge_only, noise

    clusters, body, edge_only, noise = group_samples(samples)
    if scan_mode == "keyframes" and verify:
        times = insert_boundary_times(body + noise, samples, maj, min_insert, duration, edge_frac)
        if times:
            probes = run_seek_samples(input_file, times, video_stream_idx, num_workers,
                                      "Accurate insert boundaries", accurate=True)
            samples = attach_sample_durations(samples + probes, duration)
            clusters, body, edge_only, noise = group_samples(samples)
    if debug:
        bright_count = sum(1 for s in samples if s["crop"] and s["luma"] >= luma_min)
        dark_count = sum(c["count"] for c in clusters) - bright_count
        print(f"{len(samples)} distinct samples, {bright_count} bright, "
              f"{dark_count} dark expansions, majority {majority_crop}")
        for cluster in clusters[:15]:
            print(f"  - {cluster['center']}  n={cluster['count']}")
    body = verify_expanding_clusters(
        body, noise, majority_crop, input_file, video_stream_idx, width, height,
        duration, num_workers, bar_delta, min_insert, debug=debug,
    )
    recommended, ar_label, kind = recommend_from_clusters(
        body, width, height, min_crop, sar
    )
    # Reporting thresholds must never change the geometry calculated above.
    reported = [c for c in body if c["center"] == majority_crop
                or c["percentage"] >= significant_crop_threshold
                or not crop_contained_in(c["bounds"], maj, margin=0)]
    if kind == "mixed" and len(reported) == 1:
        kind = "single"
    for cluster in clusters:
        cluster["ar_label"] = aspect_label(parse_crop_string(cluster["center"]), sar)
    significant = [c for c in reported if c["percentage"] >= significant_crop_threshold]

    print("\n--- Determining Final Crop Recommendation ---")

    if edge_only:
        print("Ignored opening logos / end credits (first/last edge of the file):")
        for cluster in edge_only[:10]:
            label = f"'{cluster['ar_label']}'" if cluster["ar_label"] else "Custom AR"
            ts = cluster["timestamps"]
            span = f"{format_timestamp(ts[0])}–{format_timestamp(ts[-1])}" if ts else "?"
            print(f"  - {label} ({cluster['center']}) only at {span}")
        if len(edge_only) > 10:
            print(f"  - ... and {len(edge_only) - 10} more edge cluster(s)")
        print(
            "  (Scrolling credits are mostly black with a small text column; "
            "using them would crop too tightly. Logos are often a different AR.)"
        )

    noise_short = [c for c in noise if c.get("ignore_reason") != "bar_luma"]
    noise_flake = [c for c in noise if c.get("ignore_reason") == "bar_luma"]
    if noise_short:
        print(
            f"Ignored brief detections (under --min-insert {min_insert}s; "
            f"will not block a majority crop):"
        )
        for cluster in noise_short[:10]:
            label = f"'{cluster['ar_label']}'" if cluster["ar_label"] else "Custom AR"
            ts = cluster.get("body_timestamps") or cluster["timestamps"]
            span = f"{format_timestamp(ts[0])}–{format_timestamp(ts[-1])}" if ts else "?"
            n = len(cluster.get("body_timestamps") or [])
            print(f"  - {label} ({cluster['center']}) at {span} ({n} body hits)")
        if len(noise_short) > 10:
            print(f"  - ... and {len(noise_short) - 10} more brief cluster(s)")
    if noise_flake:
        print(
            "Ignored letterbox flakes (cropdetect grew the frame, but bar-strip luma "
            "did not rise vs the majority crop — a speck, not picture):"
        )
        for cluster in noise_flake:
            label = f"'{cluster['ar_label']}'" if cluster["ar_label"] else "Custom AR"
            ts = cluster.get("body_timestamps") or cluster["timestamps"]
            span = f"{format_timestamp(ts[0])}–{format_timestamp(ts[-1])}" if ts else "?"
            yavg = cluster.get("bar_luma_median")
            ytxt = f"{yavg:.1f}" if yavg is not None else "?"
            print(f"  - {label} ({cluster['center']}) at {span} (bar YAVG {ytxt})")

    if kind == "none":
        print(f"{COLOR_RED}No safe crop clusters in the body of the video.{COLOR_RESET}")
        print("Recommendation: Do not crop.")
        return

    if kind == "full":
        if len(reported) == 1:
            print(f"{COLOR_GREEN}No black bars detected. No crop is needed.{COLOR_RESET}")
            return
        print(f"{COLOR_YELLOW}Mixed aspect ratios in the body of the video.{COLOR_RESET}")
        print(
            "The outer box around every in-body ratio is the full frame, "
            "so a single crop would cut an artistic insert (4:3 flashback, IMAX, open matte)."
        )
        print("\n--- Detected Aspect Ratios (body) ---")
        print_cluster_lines(reported, significant, note_mixed=True)
        print(f"\n{COLOR_GREEN}The safe crop matches the source resolution. No crop is needed.{COLOR_RESET}")
        return

    if kind == "tiny":
        print(
            f"{COLOR_GREEN}Detected crop is under the minimum ({min_crop}px per side). "
            f"No crop is needed.{COLOR_RESET}"
        )
        return

    if kind == "single":
        print("A single dominant aspect ratio was found in the body of the video.")
        if ar_label:
            print(f"The detected crop has a display aspect ratio near '{ar_label}'.")
        print(f"\n{COLOR_GREEN}Recommended crop filter: -vf {recommended}{COLOR_RESET}")
        return

    print(f"{COLOR_YELLOW}Mixed aspect ratios detected in the body of the video.{COLOR_RESET}")
    print(
        "This includes short artistic inserts (4:3 flashbacks, IMAX, open matte), "
        "not just the majority ratio."
    )
    print("Recommending a bounding-box crop that contains every in-body scene.")
    print("\n--- Detected Aspect Ratios (body) ---")
    print_cluster_lines(reported, significant, note_mixed=True)
    print(f"\n{COLOR_GREEN}Analysis complete.{COLOR_RESET}")
    if ar_label:
        print(f"The calculated master crop has a display aspect ratio near '{ar_label}'.")
    print(f"{COLOR_GREEN}Recommended safe crop filter: -vf {recommended}{COLOR_RESET}")
    print(
        f"{COLOR_YELLOW}A tight crop to the majority ratio would cut the minority scenes.{COLOR_RESET}"
    )


def video_duration(stream, container):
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


def probe_video(input_file):
    result = run_analysis_command([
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
    duration = video_duration(stream, data.get("format", {}))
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


def main():
    parser = argparse.ArgumentParser(
        description=(
            "Analyze a video for black bars and recommend a crop.\n"
            "Ignores opening logos and scrolling end credits (edge of the file).\n"
            "Checks dark frames that expand the bright majority crop.\n"
            "Ignores letterbox flakes: cropdetect may grow the frame, but bar-strip luma does not.\n"
            "Keeps artistic AR changes that last several seconds (4:3 flashbacks, "
            "IMAX, open matte) and uses the outer bounding box so those scenes are not cut."
        ),
        formatter_class=argparse.RawTextHelpFormatter,
    )
    parser.add_argument("input", help="Input video file")
    parser.add_argument(
        "-n", "--num_workers",
        type=int,
        help="Worker threads. Default: half of available CPUs after reservations.",
    )
    parser.add_argument(
        "--reserve-threads", type=int, default=0,
        help="Subtract reserved CPUs before halving the default worker count.",
    )
    parser.add_argument(
        "--scan",
        choices=("auto", "keyframes", "seek"),
        default="auto",
        help=(
            "Sampling strategy (default: auto). "
            "'keyframes' scans every keyframe in parallel chunks (fast & thorough); "
            "'seek' uses fast keyframe-seeking at --interval; "
            "'auto' uses keyframes for files <= 20 GiB and seek for larger or intra-only files."
        ),
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=None,
        help="Seconds between seek samples. Setting this switches to seek mode.",
    )
    parser.add_argument(
        "-sct", "--significant_crop_threshold",
        type=float,
        default=5.0,
        help="Percentage for Primary labels and reporting tighter crops (default: 5.0). Report only.",
    )
    parser.add_argument(
        "--min-insert",
        type=float,
        default=DEFAULT_MIN_INSERT,
        metavar="SECONDS",
        help=(
            f"Seconds a different AR must occupy in the body before it vetoes the "
            f"majority crop (default: {DEFAULT_MIN_INSERT}). Dirt/flakes are 1–2 frames; "
            f"a 4:3 flashback is several seconds."
        ),
    )
    parser.add_argument(
        "-mc", "--min_crop",
        type=int,
        default=10,
        help="Do not recommend a crop unless at least one side is this many pixels (default: 10).",
    )
    parser.add_argument(
        "--edge",
        type=float,
        default=DEFAULT_EDGE_FRAC,
        metavar="FRAC",
        help=(
            f"Ignore clusters that exist only in the first/last this fraction of the file "
            f"(default: {DEFAULT_EDGE_FRAC} = opening logos and scrolling credits)."
        ),
    )
    parser.add_argument(
        "--luma-min",
        type=float,
        default=DEFAULT_LUMA_MIN,
        help=(
            f"Test only expansions below normalized 8-bit full-frame YAVG (default: {DEFAULT_LUMA_MIN}). "
            f"Too-dark scenes make cropdetect report extra bars."
        ),
    )
    parser.add_argument(
        "--bar-delta",
        type=float,
        default=DEFAULT_BAR_DELTA,
        help=(
            f"Bar-strip YAVG (0–255) must exceed the majority-letterbox baseline by this much "
            f"to count as picture (default: {DEFAULT_BAR_DELTA}). Flakes stay near baseline."
        ),
    )
    parser.add_argument(
        "--no-verify",
        action="store_true",
        help="Skip seek gap filling and accurate insert boundary checks.",
    )
    parser.add_argument("--debug", action="store_true", help="Verbose cluster/sample logging.")
    argv = sys.argv[1:]
    # A bare -clip.mkv would otherwise be interpreted as a group of options.
    for i, arg in enumerate(argv):
        if arg == "--":
            break
        if arg.startswith("-") and os.path.isfile(arg) and "." in arg:
            argv[i] = os.path.abspath(arg)
            break
    args = parser.parse_args(argv)
    input_file = os.path.abspath(args.input)

    for name, value in (("--interval", args.interval), ("--min-insert", args.min_insert)):
        if value is not None and (not math.isfinite(value) or value <= 0):
            parser.error(f"{name} must be finite and positive")
        if value is not None and round(value, 3) == 0:
            parser.error(f"{name} is below millisecond seek precision")
    if args.num_workers is not None and args.num_workers <= 0:
        parser.error("-n must be positive")
    if not 0 <= args.edge < 0.5:
        parser.error("--edge must be in [0, 0.5)")
    if not 0 <= args.significant_crop_threshold <= 100:
        parser.error("-sct must be in [0, 100]")
    for name, value in (("--luma-min", args.luma_min), ("--bar-delta", args.bar_delta),
                        ("--min_crop", args.min_crop), ("--reserve-threads", args.reserve_threads)):
        if value < 0 or (isinstance(value, float) and not math.isfinite(value)):
            parser.error(f"{name} must be finite and nonnegative")
    if args.num_workers is None:
        args.num_workers = max(1, (available_cpus() - args.reserve_threads) // 2)
    if not os.path.isfile(input_file):
        parser.error(f"Input file does not exist: {input_file}")

    check_prerequisites()
    print("--- Probing video file for metadata ---")
    duration, width, height, stream_idx, codec_name, pix_fmt, file_size, sar, rotation = probe_video(input_file)
    print(f"Detected duration: {duration:.1f}s ({format_timestamp(duration)})")
    print(f"Detected resolution: {width}x{height} ({codec_name}, {pix_fmt}, stream #{stream_idx})")
    print(f"Sample aspect ratio: {sar:g}, rotation: {rotation:g} degrees")

    scan_mode, effective_interval, scan_reason = resolve_scan_mode(
        args.scan, args.interval, duration, codec_name, file_size
    )

    print("\n--- Video Analysis Parameters ---")
    print(f"Input File: {os.path.basename(input_file)}")
    print(f"Duration: {duration:.1f}s")
    print(f"Resolution: {width}x{height} ({pix_fmt})")
    print(f"Number of Workers: {args.num_workers}")
    if scan_mode == "keyframes":
        print(f"Scan mode: keyframes ({scan_reason})")
    else:
        print(f"Scan mode: seek every {effective_interval}s ({scan_reason})")
        print(f"Gap-fill verify: {'off' if args.no_verify else 'on'}")
    print(f"Full-frame luma min: {args.luma_min} (0–255 gray; darker = check expansions only)")
    print(f"Bar-luma delta: {args.bar_delta} above majority letterbox (flake vs real insert)")
    print(f"Significance label threshold: {args.significant_crop_threshold}% (report only)")
    print(f"Minimum Crop Size: {args.min_crop}px")

    analyze_video(
        input_file,
        duration,
        width,
        height,
        stream_idx,
        args.num_workers,
        args.significant_crop_threshold,
        args.min_crop,
        scan_mode,
        effective_interval,
        args.edge,
        args.luma_min,
        args.min_insert,
        args.bar_delta,
        verify=not args.no_verify,
        debug=args.debug,
        sar=sar,
    )


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nInterrupted.", file=sys.stderr)
        sys.exit(130)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        print(f"Error: Analysis failed: {exc}", file=sys.stderr)
        sys.exit(2)
