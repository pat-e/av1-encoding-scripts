# Crop detection for video encoding

`cropdetect.py` recommends a single FFmpeg crop for a video. It looks for changes in the active picture, including short IMAX, 4:3 and open-matte inserts. If the combined picture needs the full frame, the script recommends leaving it intact.

## Installation and usage

The standalone script uses Python 3 and the `ffmpeg` and `ffprobe` executables. On Arch Linux, install them with `sudo pacman -S --needed python ffmpeg`. No Python packages or GPU are required.

From this directory, run any of the following commands.

```bash
python3 cropdetect.py "Alien: Romulus.mkv"
python3 cropdetect.py --reserve-threads 2 --scan seek movie.mkv
python3 cropdetect.py --interval 5 --min-insert 4 --debug movie.mkv
python3 cropdetect.py -- -clip.mkv
```

For example, a 1920×1080 source with 140 black lines above and below the picture gives this recommendation.

```text
The detected crop has a display aspect ratio near 'Widescreen (Scope)'.
Recommended crop filter: -vf crop=1920:800:0:140
```

FFmpeg takes `width:height:left:top`. The script only reports a filter. Check the result before encoding, especially when the film changes shape between keyframes or during the opening or closing credits.

## How it works

1. **Select the movie.** One JSON probe reads duration and video metadata. The script uses the first video stream after skipping attached cover art, even when a later stream is marked as default. It prefers the video duration (including the Matroska `DURATION` tag) and uses the container duration as a fallback and upper bound. A quarter-turn rotation swaps the decoded dimensions and inverts the sample aspect ratio (SAR).
2. **Sample frames.** Auto mode scans keyframes in parallel chunks for inter-frame sources up to 20 GiB. It uses fast keyframe seeks for larger files and intra-only codecs. Repeated seeks to the same frame count once. Duration estimates use the spacing between actual timestamps, capped at 12 seconds per sample. Seek verification fills gaps with accurate seeks spaced at most half the minimum insert duration apart. Both scan modes use accurate seeks to check uncertain insert boundaries.
3. **Handle short clips.** Short clips (up to 15 seconds) and sparse keyframe scans use accurate interior seeks. Clips shorter than 15 seconds have no excluded opening or closing region. The effective minimum insert duration is capped at half the usable body duration, with a one-second floor on that cap.
4. **Find the majority picture.** FFmpeg uses `cropdetect=limit=0.0941176:round=2:reset=1:skip=0`. The normalized threshold scales with bit depth. A small full-range gray copy supplies 8-bit average luma (YAVG). Bright body samples establish the majority crop. Dark samples below `--luma-min` rejoin the analysis if their picture expands beyond that crop. This protects dark inserts while excluding false tight detections in shadows.
5. **Verify expansions.** Each changed side is checked only where the candidate adds picture. For example, a centered change from 640×268 to 640×288 adds two 10-line strips. Accurate seeks measure those same strips on the candidate and on majority frames. Each strip has a cached median baseline. A frame passes if any strip rises by at least `--bar-delta`. A single hit gets extra probes on either side. An expansion passes with at least half the valid checks (minimum two) or passing samples covering the minimum duration. Inconclusive measurements cannot vote to remove picture.
6. **Combine the picture areas.** Each kept cluster contributes its most common crop. For each side, the detector combines the duration of all variants that extend that edge. It keeps the outermost extent when at least two distinct body samples cover the effective minimum duration. A lone hit needs separate bar-luma confirmation. A sustained 1920×816 scene therefore survives even when grouped with 1920×800. The outer box covers all retained areas. Tiny crops, full-frame results and insufficient usable evidence produce no filter.

### Pixel alignment and aspect labels

The detector uses raw picture edges when available. It rounds the left and top edges down and the right and bottom edges up to even coordinates for 4:2:0. If that box cannot fit inside the source, the script skips the crop. A picture 806 lines high starting at row 138 stays 806 lines high. Starting instead at row 137 requires 808 lines at row 136 to include the whole picture.

Known ratios are **labels only**. The script compares the display ratio `width × SAR / height` with the following ratios using a 3% relative tolerance. It never grows a rectangle to match a nominal aspect ratio or adds black lines for that purpose.

| Label | Ratio |
| --- | --- |
| HDTV | 16:9 |
| Widescreen (Scope) | 2.39 |
| Widescreen (CinemaScope) | 2.35 |
| Widescreen (Flat) | 1.85 |
| IMAX Digital | 1.90 |
| Fullscreen | 4:3 |
| IMAX 70mm | 1.43 |

## Options

| Option | Default | Effect |
| --- | --- | --- |
| `-n`, `--num_workers` | Automatic | Explicit positive number of parallel FFmpeg workers. Overrides automatic sizing. |
| `--reserve-threads` | 0 | Subtract this many logical CPUs before halving the available count. At least one worker runs. CPU affinity from `taskset` is respected. |
| `--scan` | `auto` | Choose `auto`, `keyframes` or `seek`. |
| `--interval` | Automatic | Set the initial seek grid interval in seconds and select seek mode. |
| `--min-insert` | 6 | Minimum duration in seconds for a sustained alternate picture. |
| `--edge` | 0.05 | Fraction excluded at each end for logos and credits. Must be at least zero and below 0.5. |
| `-sct`, `--significant_crop_threshold` | 5 | Percentage for the Primary label in mixed-ratio reports. Tighter crops below this threshold do not trigger a mixed-ratio warning. The threshold does not affect the crop. |
| `-mc`, `--min_crop` | 10 | Minimum pixels to remove on at least one side. |
| `--luma-min` | 16 | Minimum full-frame YAVG for establishing the majority picture. |
| `--bar-delta` | 12 | Required increase in strip YAVG over the majority baseline. |
| `--no-verify` | Off | Skip optional seek gap filling and boundary checks. Single-frame fallback and bar verification remain enabled. |
| `--debug` | Off | Show sample counts, cluster centers and bar measurements. |

On a 32-thread system, the standalone default is 16 workers. Reserving two threads gives 15. Each FFmpeg analysis process limits decoder and filter threading.

## Failure handling

A completed analysis exits with status 0, including when all samples are too dark or no black bars are detected. These outcomes have separate messages. A missing executable exits with status 1. Invalid arguments, a failed metadata probe, or failed analysis exit with status 2. Ctrl+C stops active FFmpeg jobs, cancels queued work and exits with status 130.

The probe timeout is 30 seconds. A keyframe chunk has 300 seconds and an individual seek or bar check has 60 seconds. Failed FFmpeg jobs are retried once. A failed scan, missing required coverage or a complete failure of a bar measurement group stops the recommendation and reports the error. A successful but empty keyframe window triggers accurate resampling. Empty seeks can occur when audio outlasts video. They are skipped, and the analysis fails if the entire seek grid yields no frames. Partial bar failures leave uncertain expansions intact.

## Encoder integration

[`svt_opus_encoder.py`](../svt_opus_encoder.py) and [`aom_opus_encoder.py`](../aom_opus_encoder.py) each embed a standalone copy behind `--autocrop`. Their worker calculations honor the encoder's `--reserve-threads`. They warn and continue without cropping on analysis errors, rotated sources or unsafe intermediate geometry. The crop is checked against the prepared video before emitting VapourSynth `CropAbs`.

[`xav_automation.py`](../xav_automation.py) uses xav's native autocrop. [`cropdetect_old.py`](cropdetect_old.py) is kept for reference.
