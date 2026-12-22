# Tools

Five standalone helpers. `deint_degrain.py`, `deinterlace.py`, `mdegrain.py`, and `av1grain.py` use the same folder workflow as the encoders: `cd` into a directory of `.mkv` files and run the script (one file at a time; results land in `completed/`, untouched inputs in `original/`, failures in `failed/`, and one log per file in `conv_logs/`). `nodownmix-apply.py` renames `.mkv` files in place with no external dependencies.

| Script | When to run it |
| :--- | :--- |
| [`deint_degrain.py`](deint_degrain.py) | **Before** `xav_automation.py` when you want **both** automatic deinterlacing / IVTC and MDegrain2 denoising in **one single 16-bit pass** (no intermediate encode or double dither; also handles already-progressive and VFR sources). Full guide: [`docs/readme_deint_degrain.md`](../docs/readme_deint_degrain.md). |
| [`deinterlace.py`](deinterlace.py) | **Before** `mdegrain.py` / `xav_automation.py` when you only want standalone deinterlacing / IVTC on interlaced or telecined sources (DVDs, HDTV/Blu-ray 480i/576i/1080i). Auto-detects 3:2 telecine (lossless IVTC) vs true interlacing (16-bit QTGMC). Full guide: [`docs/readme_deinterlace.md`](../docs/readme_deinterlace.md). |
| [`nodownmix-apply.py`](nodownmix-apply.py) | **Before** encoding to tag files with `.nodownmix.mkv` (per-file `--no-downmix`), or **after** with `--remove` to strip the tag. |
| [`mdegrain.py`](mdegrain.py) | **Before** [`xav_automation.py`](../xav_automation.py) on already-progressive sources (standalone 16-bit MDegrain2 + VFR→CFR). |
| [`av1grain.py`](av1grain.py) | **After** an AV1 encode. Add film grain to finished AV1 MKVs (`--preset Modern35-3` by default, or `--iso` / `--preset`). The video frames are not re-encoded. |

All five start with `#!/usr/bin/env python3`. Copy them (or a symlink) onto your `PATH`, the same way as [`cropdetect.py`](../cropdetect/cropdetect.py). `--help` prints the full text and exits. `deint_degrain.py`, `deinterlace.py`, `mdegrain.py`, and `av1grain.py` also support `--check` to report missing tools without touching any MKV.

## Deband and BM3D (optional)

Both are off by default. Existing setups without `vszip` keep working unless you pass one of these flags.

| Flag | Scripts | Description |
| :--- | :--- | :--- |
| `--deband {low,medium,high}` | `deint_degrain.py`, `deinterlace.py`, `mdegrain.py` | 16-bit/float deband after deinterlacing and denoising, before the final dither. No grain is added, so the CRF 0 intermediate stays clean for later `av1grain.py`. Honors TV/PC range; thresholds are halved for HDR (PQ/HLG). |
| `--bm3d` | `deint_degrain.py`, `mdegrain.py` | CPU BM3D (basic + final) instead of MDegrain2. Much slower, especially above 1080p. |
| `--bm3d-sigma F` | same | Luma sigma `0.5`–`25`, default `3`; chroma is half. Implies `--bm3d`. For HDR, try `1.5`–`2.0` if dark detail softens. |
| `--bm3d-radius N` | same | Temporal radius `0`–`2`, default `1` (`0` is spatial only). Needs `--bm3d` or `--bm3d-sigma`. |

`--bm3d` / `--bm3d-sigma` cannot be combined with `--low`, `--high`, `--thsad`, or `--no-degrain`. BM3D with `vszip` deband stays in float up to the single error-diffusion dither.

Plugin: `vszip` (24.0.0 or later), API 4, so it loads on Arch's VapourSynth R81:

```bash
paru -S vapoursynth-plugin-vszip
```

On VapourSynth before R81, `neo_f3kdb` (`--deband`) and `bm3dcpu` (`--bm3d`) work as fallbacks. `--check` lists `vszip` as optional; add the flag (`mdegrain.py --check --deband low`) to check it is usable.

## `deint_degrain.py`

Unified 16-bit VapourSynth prep for every MKV in the current folder: automatic deinterlacing / IVTC (Stage 1) followed directly by resolution-adaptive MDegrain2 denoising (Stage 2) inside **one single 16-bit VapourSynth graph**, outputting progressive CFR `yuv420p10le` ready for `xav_automation.py`. See [`docs/readme_deint_degrain.md`](../docs/readme_deint_degrain.md) for the full Arch Linux installation guide, pipeline details, and complete flag reference.

- **Always runs in the optimal order:** deinterlace / IVTC first (on untouched raw fields in native chroma subsampling), then 16-bit MDegrain2 on clean progressive frames — eliminating the intermediate 10-bit dither, extra H.264/H.265 encode, and extra remux of running `deinterlace.py` + `mdegrain.py` separately.
- **Handles every source in `--mode auto` (default):** NTSC 3:2 telecine (`ivtc` → `23.976p`), PAL 2:2 phase-shifted / progressive-in-interlaced (`fieldmatch` → `25p`/`30p`), true interlaced (`qtgmc` `very-slow` → `59.94p`/`50p` or `--single-rate`), and already-progressive sources (skips Stage 1, runs `mdegrain.py`'s packet-CFR / `HandBrakeCLI` VFR guard if needed, then MDegrain2).
- **Same Arch plugins as `deinterlace.py`** (`bestsource`/`ffms2`, `mvtools`, `zsmooth`, `znedi3`, `eedi3m`, `vivtc`, optional `misc`, plus optional `HandBrakeCLI` for progressive VFR→CFR). `--bm3d` / `--deband` add [`vszip`](#deband-and-bm3d-optional).

### Usage

```bash
deint_degrain.py --check
deint_degrain.py --probe                       # Show planned Stage 1 + Stage 2 for all MKVs
deint_degrain.py --probe "episode.mkv"         # Inspect one file without encoding
deint_degrain.py                               # Auto IVTC/QTGMC (very-slow) + MDegrain2 (thsad 250)
deint_degrain.py --low                         # Auto IVTC/QTGMC + lighter MDegrain2 (thsad 150)
deint_degrain.py --high                        # Auto IVTC/QTGMC + stronger MDegrain2 (thsad 350)
deint_degrain.py --mode ivtc --thsad 200       # Force 23.976p IVTC + custom MDegrain2
deint_degrain.py --mode qtgmc --preset placebo --low
deint_degrain.py --no-deinterlace --low        # Progressive-only MDegrain2
deint_degrain.py --no-degrain                  # Deinterlace/IVTC only
deint_degrain.py --low --deband low            # Lighter MDegrain2 + light deband
deint_degrain.py --bm3d-sigma 2 --deband medium  # CPU BM3D + medium deband
```

## `deinterlace.py`

Highest-quality deinterlacing and inverse telecine (IVTC) for every MKV in the current folder, outputting progressive CFR `yuv420p10le` ready for `mdegrain.py` or `xav_automation.py`. See [`docs/readme_deinterlace.md`](../docs/readme_deinterlace.md) for the full Arch Linux installation guide (including the GCC 16+ `eedi3m` build fix), pipeline details, and complete flag reference.

For each `*.mkv`:

1. Inspect scan type, field order (TFF/BFF), MPEG-2 RFF soft-telecine flags, and multi-window field cadence (or follow an explicit `--mode`). Already-progressive files in `--mode auto` are moved to `skipped/` untouched.
2. Decode raw untouched fields via `bestsource` (`rff=True`, preferred for frame-accurate MPEG-2/DVD/interlaced streams; `ffms2` fallback) and promote bit depth to 16-bit while keeping native chroma subsampling so interlaced chroma fields are never blended before deinterlacing.
3. Run the selected 16-bit VapourSynth pipeline:
   - **`ivtc`** (auto-picked for NTSC 3:2 soft/hard/mixed telecine): Lossless 16-bit field matching (`vivtc.VFM`) recovers original untouched progressive scanlines on clean frames, with a lazy 16-bit same-rate QTGMC fallback evaluated *only* on frames `VFM` still flags `_Combed == 1` (orphan fields, cadence breaks, 60i fades), followed by `vivtc.VDecimate` → true `23.976` (`24000/1001`) CFR progressive.
   - **`fieldmatch`** (auto-picked for PAL 2:2 phase-shifted progressive): Lossless `vivtc.VFM` + lazy 16-bit QTGMC fallback with no decimation (`25p`).
   - **`qtgmc`** (auto-picked for truly interlaced 480i/576i/1080i): Self-contained 16-bit QTGMC (`--preset very-slow` default: `EEDI3+NNEDI3`, 2-pass refined `SourceMatch=3`, `Lossless=2` scanline preservation, `TR2=2`, temporal-spatial clamped resharpening at `Sharpness=0.2`). Outputs double-rate progressive (`59.94p` / `50p`) by default, or single-rate (`29.97p` / `25p`) with `--single-rate`.
4. Convert the now-progressive 16-bit clip (after the optional [`--deband`](#deband-and-bm3d-optional)) to `yuv420p10le` (error-diffusion dither) and encode visually transparent CFR intermediates matching `mdegrain.py` (`libx264` 10-bit CRF 0 `veryfast` for ≤1080p SDR, `libx265` 10-bit CRF 0 `superfast` for >1080p or HDR) with exact SAR/DAR (`setsar` + `--display-dimensions`) and color/HDR10 metadata preserved.
5. Remux with `mkvmerge` and verify frame count, duration, `ScanType=Progressive`, `yuv420p10le`, packet-CFR, tracks, and chapters.

### Presets (`--preset`)

| Preset | EDI | SourceMatch | Lossless | TR2 | Notes |
| :--- | :--- | :---: | :---: | :---: | :--- |
| `very-slow` *(default)* | `EEDI3+NNEDI3` (`nns=64, qual=2`) | 3 (2-pass) | 2 | 2 | Best overall quality (especially diagonal lines & animation). |
| `placebo` | `EEDI3(hp)+NNEDI3` (`nns=128, qual=2`) | 3 (2-pass) | 2 | 3 | Maximum quality, slowest. |
| `slower` | `NNEDI3` (`nns=64, qual=2`) | 3 (2-pass) | 2 | 2 | Faster; does not require `eedi3m`. |
| `slow` | `NNEDI3` (`nns=64, qual=1`) | 1 | 0 | 1 | Good quality, faster. |
| `medium` | `NNEDI3` (`nns=32, qual=1`) | 0 | 0 | 1 | Fast baseline. |

### Prerequisites

Required on `PATH`: `ffmpeg`, `ffprobe`, `mkvmerge`, `mediainfo`.

Python package `vapoursynth`, plus plugins (no `havsfunc` / `vs-jetpack` / `vsakarin` dependency chain needed):

| Namespace | Arch / AUR package | Repo | Role |
| :--- | :--- | :--- | :--- |
| `bs` | `vapoursynth-plugin-bestsource` | `extra` | Preferred source reader (`rff=True` for MPEG-2/DVD); `ffms2` is fallback |
| `mv` | `vapoursynth-plugin-mvtools` | `extra` | QTGMC motion estimation & temporal stabilization |
| `zsmooth` | `vapoursynth-plugin-zsmooth-bin` | AUR | QTGMC shimmer removal & repair (shared with `mdegrain.py`) |
| `znedi3` | `vapoursynth-plugin-znedi3-git` | AUR | NNEDI3 spatial interpolation (pulls `nnedi3_weights_bin`) |
| `eedi3m` | `vapoursynth-plugin-eedi3m-git` | AUR | EEDI3+NNEDI3 for `very-slow` / `placebo` presets |
| `vivtc` | `vapoursynth-plugin-vivtc-git` | AUR | `VFM` + `VDecimate` lossless IVTC & auto cadence detection |
| `misc` | `vapoursynth-plugin-misc-git` | AUR | Optional (recommended): scene-change detection in QTGMC `TR0` |

Install on bare Arch Linux:

```bash
paru -S vapoursynth-plugin-bestsource vapoursynth-plugin-mvtools \
        vapoursynth-plugin-zsmooth-bin vapoursynth-plugin-znedi3-git \
        vapoursynth-plugin-vivtc-git vapoursynth-plugin-misc-git

# GCC 16+ requires -include cfloat for eedi3m (upstream missing <cfloat> for FLT_MAX):
paru -G vapoursynth-plugin-eedi3m-git
cd vapoursynth-plugin-eedi3m-git && makepkg -si --cleanbuild "CXXFLAGS+= -include cfloat"
```

Ensure `/etc/profile.d/vapoursynth-plugins.sh` exports `VAPOURSYNTH_EXTRA_PLUGIN_PATH=/usr/lib/vapoursynth` (the same setup line used for `mdegrain.py`; `--check` verifies this).

### Usage

```bash
deinterlace.py --check
deinterlace.py --probe                         # Analyze all MKVs in folder without encoding
deinterlace.py --probe "episode.mkv"           # Analyze one file and show recommended mode
deinterlace.py                                 # Auto-detect IVTC vs QTGMC (preset: very-slow)
deinterlace.py --mode ivtc                     # Force 29.97i -> 23.976p lossless IVTC
deinterlace.py --mode qtgmc --preset placebo   # Force maximum-quality 59.94p / 50p QTGMC
deinterlace.py --mode qtgmc --single-rate      # Force 29.97p / 25p QTGMC
deinterlace.py --tff / --bff                   # Override field order
deinterlace.py --deband low                    # Light deband on the progressive result
```

Skipped (already progressive) files are not debanded; use `deint_degrain.py --no-degrain --deband` for those. If `mdegrain.py` runs next, deband there instead.

## `mdegrain.py`

Denoise every MKV in the current folder with 16-bit MDegrain2 (mvtools) and error-diffusion dither to CFR `yuv420p10le`, which is what `xav_automation.py` and `xav` encode. Put `completed/` on the xav queue afterwards.

For each `*.mkv`:

1. If packets are not CFR, or MediaInfo says VFR, convert to CFR with `HandBrakeCLI --cfr --rate` (`ffmpeg -fps_mode cfr` is the fallback), matching `xav_automation.py`. True CFR files skip this step and read the source directly.
2. Promote to 16-bit 4:2:0 (`Spline36` for RGB/GRAY/4:2:2/4:4:4; lossless bit-shift for 8/10/12-bit 4:2:0), run resolution-adaptive MDegrain2 (`pel=2, blksize=8/4` for SD ≤576p; `pel=2, blksize=16/8` for 720p/1080p; `pel=1, blksize=32/16` for >1080p; `rfilter=4`, `truemotion=0`, plus a 2-pass `RemoveGrain(mode=12)` search prefilter for `thsad >= 350` or >1080p), then error-diffusion dither to `yuv420p10le`. `--bm3d` replaces MDegrain2 and `--deband` runs after the denoise, both before that dither ([optional flags](#deband-and-bm3d-optional)). Output is always 10-bit `yuv420p10le` (never 12-bit/16-bit/4:2:2/4:4:4/RGB). Default luma strength is `thsad` 250 (`--low` is 150, `--high` is 350, or `--thsad N`); chroma strength `thsadc` is half of `thsad`.
3. Encode to visually transparent `yuv420p10le` (normal GOP, no `-tune fastdecode` bloat). See the table below.
4. mkvmerge: the new video first, then audio, subtitles, chapters, and attachments from the source.
5. Check frame count, duration, pixel format, CFR, tracks, and chapters.

| Source | Encode |
| :--- | :--- |
| ≤1080p SDR (any input depth / chroma / RGB) | libx264 10-bit CRF 0 `veryfast` `yuv420p10le` |
| Above 1080p, or HDR (PQ, HLG, Dolby Vision) | libx265 10-bit CRF 0 `superfast` `yuv420p10le` |

Both 10-bit libx264 CRF 0 (QP 12) and libx265 CRF 0 are visually transparent near-lossless (~57–61 dB PSNR) rather than bit-exact, avoiding 2.5–3.5× lossless filesize bloat while staying clean for `xav`. A 10-bit BT.709 source at 1080p stays on the fast x264 10-bit path. If this ffmpeg's libx264 has no `yuv420p10le`, ≤1080p SDR falls back to libx265 CRF 0. `--check` says which one you have.

HDR10 static metadata (primaries, PQ/HLG transfer, chroma siting, mastering display, MaxCLL, MaxFALL) is copied onto the new video, including into the encoder VUI, so a later xav video-only remux still carries it. Dolby Vision RPU and HDR10+ dynamic metadata are not kept. The log says so when the source has them.

### CPU

Same reservation as `xav_automation.py`. The script counts logical CPUs and leaves the last `--reserve-threads` free (default 2). A 32-thread CPU runs on CPUs 0–29. The mask is set on this process, so the VapourSynth threads stay inside it. ffmpeg, HandBrake, and mkvmerge inherit the mask. On Windows 11 and Windows Server 2022 the mask covers one processor group (at most 64 logical CPUs). Further CPUs stay free. `--reserve-threads 0` uses every pinnable CPU. If the reserve is larger than the CPU count, the script uses all of them.

### Prerequisites

Required on `PATH`: `ffmpeg`, `ffprobe`, `mkvmerge`, `mediainfo`.

`HandBrakeCLI` is optional. Without it, VFR and a failed CFR probe use the ffmpeg fallback.

Python package `vapoursynth`, plus three plugins:

| Namespace the script calls | Package |
| :--- | :--- |
| `ffms2` | `ffms2` |
| `mv` | `vapoursynth-plugin-mvtools` |
| `zsmooth` | `vapoursynth-plugin-zsmooth-bin` |

`--deband` and `--bm3d` also need [`vszip`](#deband-and-bm3d-optional). With `--bm3d`, `mvtools` and `zsmooth` are not needed.

On Arch, `ffms2` and `vapoursynth-plugin-mvtools` are repo packages. `vapoursynth-plugin-zsmooth-bin` is AUR. `ffms2` is installed under `/usr/lib/vapoursynth`, which VapourSynth does not scan unless this is set:

```bash
echo 'export VAPOURSYNTH_EXTRA_PLUGIN_PATH=/usr/lib/vapoursynth' | sudo tee /etc/profile.d/vapoursynth-plugins.sh
```

Log out and back in, or reboot, so new sessions inherit it. If the file is already there but this terminal does not have the variable, `source /etc/profile.d/vapoursynth-plugins.sh`. `--check` tells these cases apart from a package that is actually missing. mvtools and zsmooth load from the Python plugin directory without that variable.

### Usage

```bash
mdegrain.py --check
mdegrain.py
mdegrain.py --low
mdegrain.py --high
mdegrain.py --thsad 200
mdegrain.py --deband low                     # default denoise + light deband
mdegrain.py --bm3d-sigma 2 --deband medium   # CPU BM3D + medium deband
mdegrain.py --reserve-threads 4
```

`--reserve-threads` defaults to 2. `--thsad` guide: 150 is light (`--low`, keeps more grain and detail), 250 is the default, 350 is strong (`--high`), and custom values use `--thsad`. Chroma strength (`thsadc`) is automatically half of `thsad`. Use only one of `--low`, `--high`, and `--thsad`. Combining them prints a warning and exits. No file is encoded or moved.

## `av1grain.py`

Add AV1 film grain synthesis to every MKV in the current folder with [grav1synth](https://github.com/rust-av/grav1synth). Grain is only signalled in the AV1 headers. The decoder or player draws it. Video frames, audio, subtitles, attachments (fonts, cover art), chapters, and names stay as they were. Only AV1 MKVs are processed: non-AV1 files are moved to `skipped/` (which is only created when a file is actually skipped) with a short log entry in `conv_logs/` explaining why.

To avoid libavformat/grav1synth dropping attachments, turning cover art into a second video track, or stripping IETF language tags, the script extracts the AV1 video track into a video-only intermediate with `mkvmerge`, runs `grav1synth apply` on that intermediate, and remuxes the grained video back with all original audio, subtitles, attachments, chapters, tags, and video metadata via `mkvmerge`. It then verifies that the frame count, duration, track list (including IETF tags and flags), attachments, and chapters match the input.

Existing AV1 grain headers (for example from `SVT-AV1-Essential --film-grain -1`) are replaced automatically (`--replace` is enabled by default, and is a no-op on files without grain headers). Pass `--no-replace` if you want files that already carry grain headers to fail into `failed/` instead of being overwritten.

There is no CPU pin. Applying grain does not re-encode.

### Strength & Presets

Default is `--preset Modern35-3` (Kodak Vision3 200T) whenever no `--iso` / `--preset` flag is given.

Use either `--iso` or `--preset`, not both. With `--iso`, Av1an stores ISO as strength × 100, luma only, unless you also pass `--chroma`:

| Av1an | this script | Typical use |
| :--- | :--- | :--- |
| `--photon-noise 4` | `--iso 400` | Light. Clean modern shows, anime |
| `--photon-noise 8` | `--iso 800` | |
| `--photon-noise 12` | `--iso 1200` | Ordinary TV |
| `--photon-noise 16` | `--iso 1600` | Grainier, film-based shows |
| `--photon-noise 24` | `--iso 2400` | Heavy, old film |

Recommended ISO range is 100–6400. `--chroma` adds grain on the colour planes as well (Av1an's `--chroma-noise`). It only works with `--iso`.

Built-in `--preset` stock names: `Super8`, `MaxMid`, `16mm`, `Classic35`, `Modern35` (`Modern35-3` is the default).

For `16mm`, `Classic35`, and `Modern35` the suffix picks the stock:

| Suffix | Stock |
| :--- | :--- |
| *(none)* | Fujifilm Eterna 250D |
| `-1` | Fujifilm Eterna 500T |
| `-2` | Kodak Vision3 250D |
| `-3` | Kodak Vision3 200T |

`--preset 16mm` is Fujifilm Eterna 250D. `--preset Classic35-2` is Super 35mm with Kodak Vision3 250D.

### Prerequisites

Required on `PATH`: `grav1synth`, `mkvmerge`, `ffprobe`.

```bash
cargo install grav1synth
```

Put the binary on `PATH` (for example `~/bin`). If `--check` cannot find it, the script prints <https://github.com/rust-av/grav1synth> and that install line.

### Usage

```bash
av1grain.py --check
av1grain.py
av1grain.py --iso 400
av1grain.py --iso 800 --chroma
av1grain.py --preset 16mm
av1grain.py --iso 400 --no-replace
```

## `nodownmix-apply.py`

Batch-add or remove the `.nodownmix` filename tag on `.mkv` files right before the `.mkv` extension (`Movie.2016.mkv` → `Movie.2016.nodownmix.mkv`). Leading queue prefixes such as `01 ` stay untouched so queue sorting is preserved. All three encoder scripts (`xav_automation.py`, `svt_opus_encoder.py`, `aom_opus_encoder.py`) recognize the tag case-insensitively and skip surround-to-stereo downmixing for that file while keeping the tag on the output in `completed/`.

### Prerequisites

Python 3 standard library only (no external tools).

### Behavior

- Renames files **in place** (does not create `completed/`, `original/`, `failed/`, or `conv_logs/`).
- Defaults to the current directory (non-recursive) when no paths are passed; accepts any mix of `.mkv` files and folders.
- Skips encoder work files (`*.prep.mkv`, `*.cfr.mkv`, `*.cfr_full.mkv`, `*.x264.mkv`, `*.hevc.mkv`, `*.ut.mkv`, `*.cfr_temp.mkv`, `*_xav.mkv`, `temp-*.mkv`, `output-*.mkv`).
- Skips files that are already tagged (or untagged when using `--remove`) and refuses to overwrite an existing target file.
- `--remove` strips a trailing `nodownmix` tag preceded by `.`, `-`, `_`, or whitespace (case-insensitive).

### Usage

```bash
nodownmix-apply.py                       # Tag all .mkv files in the current folder
nodownmix-apply.py file1.mkv file2.mkv   # Tag only specific files
nodownmix-apply.py -n /path/to/folder    # Dry-run: preview renames without changing files
nodownmix-apply.py --remove .            # Strip the nodownmix tag in the current folder
nodownmix-apply.py -r /path/to/folder    # Scan subfolders recursively
nodownmix-apply.py -q ...                # Quiet: only print warnings and errors
nodownmix-apply.py --tag custom ...      # Use a custom tag instead of "nodownmix"
```

## Suggested order

```text
# Combined single-pass prep (recommended when you want both deinterlace/IVTC and denoise):
any source  →  deint_degrain.py  →  [nodownmix-apply.py]  →  xav_automation.py  →  completed/  →  av1grain.py

# Or as separate standalone steps:
interlaced/telecined source  →  deinterlace.py  →  [mdegrain.py]  →  [nodownmix-apply.py]  →  xav_automation.py  →  completed/  →  av1grain.py
```

Always deinterlace / IVTC **before** denoising (never denoise interlaced fields as progressive frames). `deint_degrain.py` runs both in one 16-bit graph without an extra intermediate encode; use `deinterlace.py` or `mdegrain.py` individually if you only need one stage. Run `nodownmix-apply.py` on any surround files you want kept surround before starting an encoder queue (and optionally `nodownmix-apply.py --remove` afterwards once you no longer need the visual marker in `completed/`). Skip `mdegrain.py` (or pass `--no-degrain`) when the source is already clean. Skip `av1grain.py` when you want the encode left grain-free. Do not point `av1grain.py` at a `deint_degrain.py`, `deinterlace.py`, or `mdegrain.py` result: that file is still H.264 or H.265.

[`legacy/`](legacy/) holds older versions of `mdegrain.py` and `av1grain.py`, kept only as a backup/reference.
