# `deinterlace.py` — Reference Guide

Standalone highest-quality deinterlacing and inverse telecine (IVTC) tool ([`tools/deinterlace.py`](../tools/deinterlace.py)) for batch-processing `.mkv` files before [`mdegrain.py`](../tools/mdegrain.py) or [`xav_automation.py`](../xav_automation.py).

Drop your `.mkv` files into a folder, `cd` into it, and run `deinterlace.py`. It processes one file at a time and organizes outputs into `completed/`, `original/`, `skipped/` (created only when a file is skipped), `failed/`, and `conv_logs/`.

---

## What `deinterlace.py` Does

Many DVD and TV sources flagged `Interlaced` by MediaInfo are **not** truly interlaced — NTSC film and animation DVDs are usually **23.976 fps progressive content stored with 3:2 hard or soft telecine**. Pure deinterlacing (even QTGMC) on telecined video throws away and re-interpolates half the vertical scanlines on every frame and introduces 3:2 judder. Conversely, truly interlaced sources (live TV, sports, concerts, 480i/576i/1080i video) have 50 or 59.94 unique temporal fields per second and need full motion-compensated deinterlacing.

`deinterlace.py` handles both at maximum quality in 16-bit precision:

1. **Automatic inspection (`--mode auto`, default):**
   Probes scan type, field order (`TFF` / `BFF`), MPEG-2 `repeat_pict` (RFF soft-telecine) flags, and multi-window field cadence across the video using `vivtc.VFM(micout=1)` + `PlaneStats`:
   - **NTSC 3:2 soft, hard, or mixed telecine** → **`ivtc`** (`29.97i` → true `23.976p` / `24000/1001` CFR).
   - **PAL 2:2 phase-shifted progressive ("Euro-pulldown")** or progressive-in-interlaced → **`fieldmatch`** (`25i` → `25p` CFR, no decimation).
   - **True interlaced (`480i` / `576i` / `1080i`)** → **`qtgmc`** (double-rate `59.94p` / `50p` CFR by default, or `29.97p` / `25p` with `--single-rate`).
   - **Already progressive** → moved untouched to `skipped/`.

2. **Untouched raw-field decoding & 16-bit promotion:**
   - Decodes raw fields with `bestsource` (`rff=True`, preferred for frame-accurate MPEG-2/DVD/interlaced streams and seamless mixed soft+hard telecine; `ffms2` is automatic fallback).
   - Promotes bit depth to **16-bit integer while keeping native chroma subsampling** (`4:2:0`, `4:2:2`, `4:4:4`, or `GRAY`) so interlaced chroma fields are **never** vertically resampled or blended before deinterlacing.

3. **Processing pipelines:**
   - **`ivtc`:** Lossless 16-bit field matching (`vivtc.VFM` with 8-bit analysis proxy + 16-bit `clip2` output) weaves the untouched original progressive scanlines on clean frames. Only on the rare frames `VFM` still flags `_Combed == 1` (orphan fields, cadence breaks, 60i fades/wipes) does a lazy `std.FrameEval` swap in a full 16-bit same-rate QTGMC frame aligned to the exact same field time. `vivtc.VDecimate(cycle=5)` then drops the exact duplicate frame to restore smooth `23.976` CFR.
   - **`fieldmatch`:** Same lossless `vivtc.VFM` + lazy 16-bit QTGMC fallback on `_Combed == 1`, without decimation.
   - **`qtgmc`:** Self-contained 16-bit QTGMC (no `havsfunc` / `vs-jetpack` / `vsakarin` dependency chain):
     - Shimmer-free temporal binomial search clip (`TR0=2`, `Rep0=4`) + `mvtools` motion analysis (`16/8` blocks for SD/HD, `32/16` for >1080p, `truemotion=0`).
     - Edge-directed spatial interpolation: `EEDI3+NNEDI3` (`eedi3m` guided by `znedi3` `sclip`, default in `very-slow` / `placebo`) or pure `NNEDI3` (`slower` / `slow` / `medium`).
     - Temporal stabilization pass 1 (`TR1=2`), 2-pass refined `SourceMatch=3` (restores true original field detail rather than relying on heavy artificial sharpening), `Lossless=2` (re-weaves original scanlines before final stabilization), temporal-spatial clamped resharpening (`SLMode=2`, gentle `Sharpness=0.2`), and final temporal pass (`TR2=2`/`3`) with `Rep2=4` motion-safe shimmer guard.

4. **Progressive `yuv420p10le` encode, remux, and verification:**
   - Only *after* the video is progressive, applies the optional `--deband`, then converts to `yuv420p10le` using error-diffusion dithering (`Spline36` if subsampling changed, lossless bit-depth dither if already 4:2:0).
   - Encodes visually transparent CFR intermediates matching [`mdegrain.py`](../tools/mdegrain.py):
     - ≤1080p SDR → `libx264` 10-bit CRF 0 `veryfast` `yuv420p10le` (falls back to `libx265` if `libx264` lacks 10-bit).
     - >1080p or HDR → `libx265` 10-bit CRF 0 `superfast` `yuv420p10le`.
   - Preserves anamorphic `SAR`/`DAR` in both bitstream VUI (`-vf setsar=...`) and Matroska container (`--display-dimensions`), plus full color / chroma siting / HDR10 static metadata, audio, subtitles, chapters, and attachments via `mkvmerge`.
   - Verifies frame count, duration, `ScanType=Progressive`, `yuv420p10le`, packet-CFR, tracks, and chapters before moving the result to `completed/` and source to `original/`.

---

## Arch Linux Installation Guide

### 1. Core CLI tools & VapourSynth
Make sure the base packages from official Arch repos are installed:

```bash
sudo pacman -S ffmpeg mkvtoolnix-cli mediainfo vapoursynth
```

### 2. VapourSynth plugins (`extra` + AUR via `paru`)
`deinterlace.py` intentionally avoids `havsfunc` / `vs-jetpack` / `vsakarin` and only requires six clean plugins:

| Namespace | Package | Source | Purpose |
| :--- | :--- | :--- | :--- |
| `bs` | `vapoursynth-plugin-bestsource` | Arch `extra` | Preferred source reader (`rff=True` for MPEG-2/DVD); `ffms2` is fallback |
| `mv` | `vapoursynth-plugin-mvtools` *(or `-git`)* | Arch `extra` / AUR | QTGMC motion estimation & temporal stabilization |
| `zsmooth` | `vapoursynth-plugin-zsmooth-bin` | AUR | QTGMC shimmer removal & repair (shared with `mdegrain.py`) |
| `znedi3` | `vapoursynth-plugin-znedi3-git` | AUR | NNEDI3 spatial interpolation (pulls `vapoursynth-plugin-nnedi3_weights_bin`) |
| `eedi3m` | `vapoursynth-plugin-eedi3m-git` | AUR | EEDI3+NNEDI3 interpolation for `very-slow` and `placebo` presets |
| `vivtc` | `vapoursynth-plugin-vivtc-git` | AUR | `VFM` + `VDecimate` lossless IVTC and `--mode auto` cadence probing |
| `misc` | `vapoursynth-plugin-misc-git` | AUR | Optional (recommended): scene-change detection in QTGMC `TR0` (`TemporalSoften`) |

Install these six packages directly with `paru`:

```bash
paru -S vapoursynth-plugin-bestsource vapoursynth-plugin-mvtools \
        vapoursynth-plugin-zsmooth-bin vapoursynth-plugin-znedi3-git \
        vapoursynth-plugin-vivtc-git vapoursynth-plugin-misc-git
```

Then build and install `vapoursynth-plugin-eedi3m-git` with `-include cfloat` (required on **GCC 16+**, where upstream `EEDI3` fails with `'FLT_MAX' was not declared in this scope`):

```bash
paru -G vapoursynth-plugin-eedi3m-git
cd vapoursynth-plugin-eedi3m-git
makepkg -si --cleanbuild "CXXFLAGS+= -include cfloat"
```

*(If you already attempted `paru -S vapoursynth-plugin-eedi3m-git` and it failed, you can build directly in paru's cache instead:)*

```bash
cd ~/.cache/paru/clone/vapoursynth-plugin-eedi3m-git
makepkg -si --cleanbuild "CXXFLAGS+= -include cfloat"
```

### 3. Enable `/usr/lib/vapoursynth` plugin loading
AUR plugins (`znedi3`, `eedi3m`, `vivtc`) and `ffms2` install `.so` libraries into `/usr/lib/vapoursynth`, which VapourSynth does not scan by default unless `VAPOURSYNTH_EXTRA_PLUGIN_PATH` is exported:

```bash
echo 'export VAPOURSYNTH_EXTRA_PLUGIN_PATH=/usr/lib/vapoursynth' | sudo tee /etc/profile.d/vapoursynth-plugins.sh
```

Log out and back in (or run `source /etc/profile.d/vapoursynth-plugins.sh` in your current shell).

### 4. Optional: `vszip` for `--deband`

```bash
paru -S vapoursynth-plugin-vszip
deinterlace.py --check --deband low
```

Only needed for `--deband`. `vszip` is API 4 and loads on Arch's VapourSynth R81; `neo_f3kdb` is the fallback for VapourSynth before R81.

### 5. Verify installation

```bash
deinterlace.py --check
```

You should see `OK` for `ffmpeg`, `ffprobe`, `mkvmerge`, `mediainfo`, `vapoursynth`, `bs`, `mv`, `zsmooth`, `znedi3`, `eedi3m`, `vivtc`, `misc`, `/etc/profile.d/vapoursynth-plugins.sh`, `VAPOURSYNTH_EXTRA_PLUGIN_PATH`, and `libx264 yuv420p10le`.

---

## Parameters & Options

| Flag | Values / Default | Description |
| :--- | :--- | :--- |
| `--mode` | `auto` *(default)*, `ivtc`, `fieldmatch`, `qtgmc` | Processing mode. `auto` probes RFF flags and field cadence to pick `ivtc`, `fieldmatch`, `qtgmc`, or `skip`. |
| `--preset` | `very-slow` *(default)*, `placebo`, `slower`, `slow`, `medium` | QTGMC quality preset (also used for IVTC's lazy `_Combed == 1` fallback frames). |
| `--single-rate` | *(flag, off by default)* | For `qtgmc` mode: output same-rate (`29.97p` / `25p`, `FPSDivisor=2`) instead of double-rate bob (`59.94p` / `50p`). |
| `--field-order` | `auto` *(default)*, `tff`, `bff` | Override field dominance detection. |
| `--tff` / `--bff` | *(shortcut flags)* | Shorthand for `--field-order tff` (Top Field First) or `--field-order bff` (Bottom Field First). |
| `--source` | `auto` *(default)*, `bestsource`, `ffms2` | Choose VapourSynth source reader (`auto` prefers `bestsource` with `rff=True`, falls back to `ffms2`). |
| `--cthresh N` | `9` *(default)* | `vivtc.VFM` combing sensitivity threshold (lower = more sensitive to faint combing). |
| `--mi N` | `80` *(default)* | `vivtc.VFM` minimum combed pixels in a 16×16 block to mark a frame `_Combed == 1`. |
| `--deband` | `low`, `medium`, `high` *(default off)* | Grain-free deband on the progressive result, before the final dither. Honors TV/PC range; thresholds halved for HDR (PQ/HLG). Needs `vszip`. Not applied to skipped (already progressive) files. |
| `--reserve-threads N` | `2` *(default)* | Logical CPUs at the high end left free (e.g. 32 threads → CPUs `0-29`). Matches `mdegrain.py` and `xav_automation.py`. |
| `--probe [MKV ...]` | *(optional paths)* | Inspect one or more MKVs (or all `*.mkv` in the current folder if omitted) and print detected scan type, field order, RFF %, cadence metrics, and recommended mode without encoding or moving files. |
| `--check` | *(flag)* | Show CPU affinity plan and check all required programs, plugins, and `/etc/profile.d` setup, then exit. |

### QTGMC Preset Comparison

| Preset | EDI Interpolator | `SourceMatch` | `Lossless` | `TR2` | `Sharpness` | Notes |
| :--- | :--- | :---: | :---: | :---: | :---: | :--- |
| `very-slow` *(default)* | `EEDI3+NNEDI3` (`nsize=16x6, nns=64, qual=2`) | 3 (2-pass refined) | 2 | 2 | `0.2` | Best overall quality & diagonal edge fidelity (especially animation & DVDs). |
| `placebo` | `EEDI3(hp)+NNEDI3` (`nsize=48x6, nns=128, qual=2`) | 3 (2-pass refined) | 2 | 3 | `0.2` | Maximum quality, noticeably slower. |
| `slower` | `NNEDI3` (`nsize=16x6, nns=64, qual=2`) | 3 (2-pass refined) | 2 | 2 | `0.2` | High quality without needing `eedi3m`. |
| `slow` | `NNEDI3` (`nsize=16x6, nns=64, qual=1`) | 1 (basic) | 0 | 1 | `0.2` | Faster with single-pass source match. |
| `medium` | `NNEDI3` (`nsize=16x6, nns=32, qual=1`) | 0 | 0 | 1 | `1.0` | Fast baseline. |

---

## Usage Examples

```bash
# Check environment and plugins
deinterlace.py --check

# Inspect files before encoding (safe dry-run, touches nothing)
deinterlace.py --probe
deinterlace.py --probe "/path/to/Dilbert S01E01 NTSC DVD REMUX DD 2.0-Spark.mkv"

# Process all MKVs in the current folder (auto IVTC vs QTGMC, preset: very-slow)
cd /path/to/season && deinterlace.py

# Force lossless IVTC (29.97i -> 23.976p) with QTGMC[very-slow] fallback on combed frames
deinterlace.py --mode ivtc

# Force maximum-quality double-rate QTGMC (59.94p / 50p) on truly interlaced video
deinterlace.py --mode qtgmc --preset placebo

# Force single-rate QTGMC (29.97p / 25p)
deinterlace.py --mode qtgmc --single-rate

# Override field order manually if a source has wrong/missing container flags
deinterlace.py --bff

# Light deband on the progressive result
deinterlace.py --deband low
```

### Recommended Pipeline Order

```text
interlaced/telecined source  →  deinterlace.py  →  [mdegrain.py]  →  [nodownmix-apply.py]  →  xav_automation.py  →  [av1grain.py]
```

Always run `deinterlace.py` **before** `mdegrain.py` — never run a progressive temporal denoiser on interlaced or telecined fields. If `mdegrain.py` runs next, pass `--deband` there instead, so the denoiser sees the untouched source. If you want both deinterlacing/IVTC and MDegrain2 in **one single 16-bit pass** (avoiding an extra intermediate encode and dither), use [`tools/deint_degrain.py`](../tools/deint_degrain.py) ([guide](readme_deint_degrain.md)) instead.
