# `deint_degrain.py` — Reference Guide

Unified 16-bit VapourSynth prep tool ([`tools/deint_degrain.py`](../tools/deint_degrain.py)) that combines automatic deinterlacing / inverse telecine (IVTC) and resolution-adaptive MDegrain2 denoising in **one single 16-bit pass**, outputting progressive CFR `yuv420p10le` ready for [`xav_automation.py`](../xav_automation.py).

Drop your `.mkv` files into a folder, `cd` into it, and run `deint_degrain.py`. It processes one file at a time and organizes outputs into `completed/`, `original/`, `skipped/` (created only when a file is already progressive *and* `--no-degrain` is set without `--deband`), `failed/`, and `conv_logs/`.

---

## Why One Combined 16-Bit Pass?

Always deinterlace or IVTC **before** running MDegrain2 — never denoise interlaced or telecined fields as progressive frames:

1. **Before deinterlacing**, adjacent scanlines belong to two different points in time (combing). Temporal block matching (`mvtools`) misreads combing teeth as broken motion, smearing fields together and breaking both `vivtc.VFM` field matching and QTGMC's `SourceMatch`.
2. **Inside one 16-bit graph** (`deint_degrain.py`), MDegrain2 receives clean, comb-free progressive 16-bit frames directly from Stage 1:
   - On 3:2 telecined DVDs, IVTC removes the 20% duplicate frames *first*, so MDegrain2 does 20% less work on cleaner motion vectors.
   - Zero intermediate 10-bit dithering, zero extra multi-GB H.264/H.265 intermediate encode, and zero extra `mkvmerge` remux compared to running [`deinterlace.py`](../tools/deinterlace.py) followed by [`mdegrain.py`](../tools/mdegrain.py).
   - *(Tip: on truly interlaced sources processed by `qtgmc`, QTGMC's `TR2` already performs moderate temporal stabilization, so `--low` (`thsad=150`) is often plenty if you want lighter denoising on top of QTGMC.)*

---

## What `deint_degrain.py` Does

For each `*.mkv` in the current folder:

1. **Automatic source inspection (`--mode auto`, default):**
   Probes scan type, field order (`TFF` / `BFF`), MPEG-2 `repeat_pict` (RFF soft-telecine) flags, and multi-window field cadence using `vivtc.VFM(micout=1)` + `PlaneStats`:
   - **NTSC 3:2 soft, hard, or mixed telecine ("fake interlaced" DVDs)** → Stage 1 **`ivtc`** (`29.97i` → true `23.976p` / `24000/1001` CFR) → Stage 2 **16-bit MDegrain2**.
   - **PAL 2:2 phase-shifted progressive ("Euro-pulldown")** or progressive-in-interlaced → Stage 1 **`fieldmatch`** (`25i` → `25p` / `29.97i` → `29.97p` CFR) → Stage 2 **16-bit MDegrain2**.
   - **True interlaced (`480i` / `576i` / `1080i`)** → Stage 1 **`qtgmc`** (`59.94p` / `50p` double-rate CFR by default, or `29.97p` / `25p` with `--single-rate`) → Stage 2 **16-bit MDegrain2**.
   - **Already progressive** → skips Stage 1 cleanly (never falsely bobs `23.976p` / `24p` / `25p` / `30p` / `60p` sources, even with fine horizontal textures), runs `mdegrain.py`'s packet-CFR / `HandBrakeCLI` VFR guard if needed, then runs Stage 2 **16-bit MDegrain2**.

2. **Stage 1 — 16-bit Deinterlace / IVTC:**
   - Decodes untouched raw fields via `bestsource` (`rff=True`, preferred for frame-accurate MPEG-2/DVD/interlaced streams; `ffms2` fallback) and promotes bit depth to 16-bit while keeping native chroma subsampling so interlaced chroma fields are never vertically blended.
   - **`ivtc`:** Lossless 16-bit `vivtc.VFM` (8-bit analysis proxy + 16-bit `clip2` output) + lazy `std.FrameEval` 16-bit same-rate QTGMC fallback evaluated *only* on frames `VFM` still flags `_Combed == 1` + `vivtc.VDecimate(cycle=5)`.
   - **`fieldmatch`:** Same lossless `vivtc.VFM` + lazy 16-bit QTGMC fallback without decimation.
   - **`qtgmc`:** Self-contained 16-bit QTGMC (`--preset very-slow` default: `EEDI3+NNEDI3`, 2-pass refined `SourceMatch=3`, `Lossless=2`, `TR2=2`, temporal-spatial clamped resharpening at `Sharpness=0.2`).
   - Conforms the now-progressive 16-bit clip directly to `YUV420P16` with no intermediate dithering.

3. **Stage 2 — 16-bit MDegrain2 (in the same VapourSynth graph):**
   - Resolution-adaptive `mvtools` MDegrain2 (`pel=2, blksize=8/4` for SD ≤576p; `pel=2, blksize=16/8` for 720p/1080p; `pel=1, blksize=32/16` for >1080p; `rfilter=4`, `truemotion=0`, plus a 2-pass `zsmooth.RemoveGrain(mode=12)` search prefilter for `thsad >= 350` or >1080p).
   - Default `thsad=250` (`--low` 150, `--high` 350, `--thsad N`, or `--no-degrain` to skip Stage 2); chroma `thsadc` is always `thsad // 2`.

   - With `--bm3d`, two-stage CPU BM3D (float32) replaces MDegrain2.

4. **Single dither, transparent encode, remux, and verification:**
   - Optional `--deband` runs first, on the progressive frames only.
   - Performs one error-diffusion dither from 16-bit (or float32) to `yuv420p10le` and encodes one visually transparent CFR intermediate matching [`mdegrain.py`](../tools/mdegrain.py) and [`deinterlace.py`](../tools/deinterlace.py):
     - ≤1080p SDR → `libx264` 10-bit CRF 0 `veryfast` `yuv420p10le` (falls back to `libx265` if `libx264` lacks 10-bit).
     - >1080p or HDR → `libx265` 10-bit CRF 0 `superfast` `yuv420p10le`.
   - Preserves anamorphic `SAR`/`DAR` (`setsar` + `--display-dimensions`), color / chroma siting / HDR10 static metadata, audio, subtitles, chapters, and attachments via `mkvmerge`.
   - Verifies frame count, duration, `ScanType=Progressive`, `yuv420p10le`, packet-CFR, tracks (including legacy MKV BCP-47 `language_ietf` upgrades), and chapters before moving the result to `completed/` and source to `original/`.

---

## Arch Linux Installation Guide

`deint_degrain.py` uses the exact same packages and VapourSynth plugins as [`deinterlace.py`](readme_deinterlace.md) (no `havsfunc` / `vs-jetpack` / `vsakarin` dependency chain needed):

### 1. Core CLI tools & VapourSynth

```bash
sudo pacman -S ffmpeg mkvtoolnix-cli mediainfo vapoursynth
# Optional (used for progressive VFR -> CFR conversion; ffmpeg is automatic fallback):
sudo pacman -S handbrake-cli
```

### 2. VapourSynth plugins (`extra` + AUR via `paru`)

| Namespace | Package | Source | Purpose |
| :--- | :--- | :--- | :--- |
| `bs` | `vapoursynth-plugin-bestsource` | Arch `extra` | Preferred source reader (`rff=True` for MPEG-2/DVD); `ffms2` is fallback |
| `mv` | `vapoursynth-plugin-mvtools` *(or `-git`)* | Arch `extra` / AUR | MDegrain2 & QTGMC motion estimation / temporal stabilization |
| `zsmooth` | `vapoursynth-plugin-zsmooth-bin` | AUR | MDegrain2 search prefilter & QTGMC shimmer removal / repair |
| `znedi3` | `vapoursynth-plugin-znedi3-git` | AUR | NNEDI3 spatial interpolation for QTGMC (pulls `nnedi3_weights_bin`) |
| `eedi3m` | `vapoursynth-plugin-eedi3m-git` | AUR | EEDI3+NNEDI3 interpolation for `very-slow` and `placebo` presets |
| `vivtc` | `vapoursynth-plugin-vivtc-git` | AUR | `VFM` + `VDecimate` lossless IVTC and `--mode auto` cadence probing |
| `misc` | `vapoursynth-plugin-misc-git` | AUR | Optional (recommended): scene-change detection in QTGMC `TR0` |

```bash
paru -S vapoursynth-plugin-bestsource vapoursynth-plugin-mvtools \
        vapoursynth-plugin-zsmooth-bin vapoursynth-plugin-znedi3-git \
        vapoursynth-plugin-vivtc-git vapoursynth-plugin-misc-git

# GCC 16+ requires -include cfloat for eedi3m (upstream missing <cfloat> for FLT_MAX):
paru -G vapoursynth-plugin-eedi3m-git
cd vapoursynth-plugin-eedi3m-git
makepkg -si --cleanbuild "CXXFLAGS+= -include cfloat"
```

### 3. Enable `/usr/lib/vapoursynth` plugin loading

```bash
echo 'export VAPOURSYNTH_EXTRA_PLUGIN_PATH=/usr/lib/vapoursynth' | sudo tee /etc/profile.d/vapoursynth-plugins.sh
```

Log out and back in (or run `source /etc/profile.d/vapoursynth-plugins.sh` in your current shell).

### 4. Verify installation

```bash
deint_degrain.py --check
```

### 5. Optional: `vszip` for `--deband` / `--bm3d`

```bash
paru -S vapoursynth-plugin-vszip
deint_degrain.py --check --deband low
```

Only needed for those two flags. `vszip` is API 4 and loads on Arch's VapourSynth R81; `neo_f3kdb` (`--deband`) and `bm3dcpu` (`--bm3d`) are fallbacks for VapourSynth before R81. With `--bm3d` or `--no-degrain` plus `--mode off`, `mvtools` and `zsmooth` are not needed.

---

## Parameters & Options

### Stage 1 — Deinterlace / IVTC

| Flag | Values / Default | Description |
| :--- | :--- | :--- |
| `--mode` | `auto` *(default)*, `ivtc`, `fieldmatch`, `qtgmc`, `off` | Processing mode. `auto` probes RFF flags and field cadence to choose `ivtc`, `fieldmatch`, `qtgmc`, or progressive (skip Stage 1). |
| `--no-deinterlace` | *(flag)* | Shortcut for `--mode off` (skip Stage 1 completely; run progressive CFR guard + MDegrain2 only). |
| `--preset` | `very-slow` *(default)*, `placebo`, `slower`, `slow`, `medium` | QTGMC quality preset (also used for IVTC's lazy `_Combed == 1` fallback frames). |
| `--single-rate` | *(flag, off by default)* | For `qtgmc` mode: output same-rate (`29.97p` / `25p`, `FPSDivisor=2`) instead of double-rate bob (`59.94p` / `50p`). |
| `--field-order` | `auto` *(default)*, `tff`, `bff` | Override field dominance detection. |
| `--tff` / `--bff` | *(shortcut flags)* | Shorthand for `--field-order tff` or `--field-order bff`. |
| `--source` | `auto` *(default)*, `bestsource`, `ffms2` | Choose VapourSynth source reader (`auto` prefers `bestsource` with `rff=True`, falls back to `ffms2`). |
| `--cthresh N` | `9` *(default)* | `vivtc.VFM` combing sensitivity threshold (lower = more sensitive to faint combing). |
| `--mi N` | `80` *(default)* | `vivtc.VFM` minimum combed pixels in a 16×16 block to mark a frame `_Combed == 1`. |

### Stage 2 — 16-bit MDegrain2

Use at most one of `--low`, `--high`, `--thsad`, `--bm3d`/`--bm3d-sigma`, or `--no-degrain` (combining them prints a warning and exits without encoding):

| Flag | `thsad` / `thsadc` | Description |
| :--- | :---: | :--- |
| *(default)* | `250` / `125` | Balanced MDegrain2 denoising (matches `mdegrain.py` default). |
| `--low` | `150` / `75` | Lighter denoise; keeps more fine grain/detail (great on clean sources or on top of QTGMC). |
| `--high` | `350` / `175` | Stronger denoise (automatically enables 2-pass `RemoveGrain(mode=12)` search prefilter). |
| `--thsad N` | `N` / `N // 2` | Custom MDegrain2 luma strength (`0` behaves like `--no-degrain`). |
| `--no-degrain` | off | Skip Stage 2 (behaves like `deinterlace.py`; without `--deband`, already-progressive files move to `skipped/`). |
| `--bm3d` | off | CPU BM3D instead of MDegrain2 (much slower; needs `vszip`). |
| `--bm3d-sigma F` | `3` | BM3D luma sigma `0.5`–`25`, chroma half. Implies `--bm3d`. For HDR, try `1.5`–`2.0` if dark detail softens. |
| `--bm3d-radius N` | `1` | BM3D temporal radius `0`–`2` (`0` is spatial only). Needs `--bm3d` or `--bm3d-sigma`. |

### Stage 3 — Deband (optional)

| Flag | Values / Default | Description |
| :--- | :--- | :--- |
| `--deband` | `low`, `medium`, `high` (default off) | 16-bit/float deband after denoising, before the final dither. No grain added; honors TV/PC range; thresholds halved for HDR. Needs `vszip`. |

### General / Diagnostics

| Flag | Values / Default | Description |
| :--- | :--- | :--- |
| `--reserve-threads N` | `2` *(default)* | Logical CPUs at the high end left free (e.g. 32 threads → CPUs `0-29`). Matches `deinterlace.py`, `mdegrain.py`, and `xav_automation.py`. |
| `--probe [MKV ...]` | *(optional paths)* | Inspect one or more MKVs (or all `*.mkv` in the current folder if omitted) and print detected scan type, field order, RFF %, cadence metrics, and both planned Stage 1 & Stage 2 settings without encoding or moving files. |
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
# Check environment, CPU affinity plan, and VapourSynth plugins
deint_degrain.py --check

# Inspect files before encoding (safe dry-run, touches nothing)
deint_degrain.py --probe
deint_degrain.py --probe "/path/to/Dilbert S01E01 NTSC DVD REMUX DD 2.0-Spark.mkv"

# Process all MKVs in the current folder (auto IVTC/QTGMC + MDegrain2 thsad=250)
cd /path/to/season && deint_degrain.py

# Auto IVTC/QTGMC + lighter MDegrain2 (thsad=150; good for clean DVDs or true-interlaced QTGMC)
deint_degrain.py --low

# Auto IVTC/QTGMC + stronger MDegrain2 (thsad=350)
deint_degrain.py --high

# Force 23.976p IVTC + custom MDegrain2 strength
deint_degrain.py --mode ivtc --thsad 200

# Force maximum-quality double-rate QTGMC (59.94p / 50p) + light MDegrain2
deint_degrain.py --mode qtgmc --preset placebo --low

# Progressive-only MDegrain2 (skip Stage 1 deinterlace check)
deint_degrain.py --no-deinterlace --low

# Deinterlace / IVTC only (skip Stage 2 MDegrain2)
deint_degrain.py --no-degrain

# Lighter MDegrain2 + light deband
deint_degrain.py --low --deband low

# CPU BM3D (sigma 2) + medium deband
deint_degrain.py --bm3d-sigma 2 --deband medium
```

### Recommended Pipeline Order

```text
any source (interlaced, telecined, or progressive)  →  deint_degrain.py  →  [nodownmix-apply.py]  →  xav_automation.py  →  [av1grain.py]
```

If you only want one stage as a standalone tool, [`tools/deinterlace.py`](../tools/deinterlace.py) and [`tools/mdegrain.py`](../tools/mdegrain.py) remain available independently.
