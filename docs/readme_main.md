# AV1 Encoding Scripts (Detailed Overview)

Batch-encode `.mkv` files to **AV1** video and **Opus** audio. Drop the MKVs in a folder, run one of the scripts, get `completed/`, `original/`, and `failed/` plus per-file logs in `conv_logs/`.

For a quick summary, see the [main README](../README.md).

## Scripts

| Script | Encoder | Notes |
| :--- | :--- | :--- |
| [`xav_automation.py`](../xav_automation.py) | [xav](https://github.com/emrakyz/xav) + [SVT-AV1-Essential](https://github.com/nekotrix/SVT-AV1-Essential/) | Native autocrop/chunking. Packet-CFR probe before HandBrake. CRF 30 always (not Essential’s 35 above 1080p). |
| [`svt_opus_encoder.py`](../svt_opus_encoder.py) | [SVT-AV1-Essential](https://github.com/nekotrix/SVT-AV1-Essential/) via av1an | Auto SDR/HDR and 1080p/4K. Default CRF 30, tune SSIM. |
| [`aom_opus_encoder.py`](../aom_opus_encoder.py) | [aom-psy101](https://gitlab.com/damian101/aom-psy101) via av1an | Same prep path as SVT. Efficiency-tuned `--tune=ssim --tune-content=psy`, default cq-level 25, two-pass, resolution-aware workers. |
| [`cropdetect/cropdetect.py`](../cropdetect/cropdetect.py) | ffmpeg cropdetect | Safe crop for mixed AR (flashbacks, IMAX). Own [readme](../cropdetect/). |
| [`tools/deint_degrain.py`](../tools/deint_degrain.py) | QTGMC / VIVTC + MDegrain2 | Single-pass 16-bit auto IVTC / QTGMC + MDegrain2 (no intermediate dither/encode), optional CPU BM3D / deband. Dedicated [guide](readme_deint_degrain.md). |
| [`tools/deinterlace.py`](../tools/deinterlace.py) | QTGMC / VIVTC (16-bit) | Standalone auto IVTC (`23.976p`) and 16-bit QTGMC (`very-slow` default) before `mdegrain.py` / `xav_automation.py`, optional deband. Dedicated [guide](readme_deinterlace.md). |
| [`tools/mdegrain.py`](../tools/mdegrain.py) | MDegrain2 (mvtools) | Standalone denoise before the xav queue. Default thsad 250, `--low` 150, `--high` 350, optional `--bm3d` / `--deband`. VFR and 4K/HDR. Own [readme](../tools/). |
| [`tools/av1grain.py`](../tools/av1grain.py) | [grav1synth](https://github.com/rust-av/grav1synth) | Film grain on finished AV1 MKVs, no re-encode. Own [readme](../tools/). |
| [`tools/nodownmix-apply.py`](../tools/nodownmix-apply.py) | Python stdlib | Batch-add or `--remove` `.nodownmix` tags before `.mkv` for per-file `--no-downmix` (supports `-n` dry-run, `-r` recursive). Own [readme](../tools/). |

## Usage

Put the scripts (or symlinks) on your `PATH`, `cd` to a directory of `.mkv` files, and run the script you want:

```bash
xav_automation.py
# or: svt_opus_encoder.py
# or: aom_opus_encoder.py
```

## Requirements

**Requires in `PATH`:** `ffmpeg`, `ffprobe`, `mkvmerge`, `mkvextract`, `mkvpropedit`, `opusenc`, `mediainfo`, `HandBrakeCLI`.

- **xav (`xav_automation.py`)**: Linux-only (run on Arch Linux / derivatives, or WSL with Arch Linux such as `cachyos-wsl`). Needs `xav` built with `SVT-AV1-Essential` (`v4.3.1-Essential-fast` / `2a341eb3+` recommended for default `--film-grain -1`) and `taskset` (`util-linux`) to pin the encode off the last two logical CPUs.
- **Av1an scripts (`svt_opus_encoder.py`, `aom_opus_encoder.py`)**: Also need `av1an`, `ffmsindex`, and VapourSynth (with `com.vapoursynth.ffms2`). On Arch Linux, `ffms2` installs into `/usr/lib/vapoursynth`, which VapourSynth / `av1an` do not scan unless `VAPOURSYNTH_EXTRA_PLUGIN_PATH` is exported:
  ```bash
  echo 'export VAPOURSYNTH_EXTRA_PLUGIN_PATH=/usr/lib/vapoursynth' | sudo tee /etc/profile.d/vapoursynth-plugins.sh && source /etc/profile.d/vapoursynth-plugins.sh
  ```
  Run `svt_opus_encoder.py --check` or `aom_opus_encoder.py --check` to verify `av1an` sees `com.vapoursynth.ffms2`.
- **Subtitle font cleanup (optional)**: Python [fonttools](https://github.com/fonttools/fonttools) (Arch: `python-fonttools`, otherwise `pip install fonttools`). Without it, unused-font cleanup is skipped and every font stays attached.

### Optimized Native Encoder Builds (Linux / Arch)

For maximum single-machine speed (Clang + Ninja + `-march=native` + AVX-512 + LTO; plus 2-stage PGO for SVT-AV1-Essential):

- **`SVT-AV1-Essential` (`v4.3.1-Essential-fast`):**
  ```bash
  cd SVT-AV1-Essential/Build/linux
  ./build.sh --release --gen Ninja --jobs $(nproc) \
    --cc clang --cxx clang++ \
    --static --native --enable-avx512 \
    --enable-lto --enable-pgo \
    --enable-dovi --enable-hdr10plus --use-ffms2
  sudo cp ../../Bin/Release/SvtAv1EncApp ../../Bin/Release/SvtFgEssential ../../Bin/Release/SvtScdEssential /usr/local/bin/
  ```
- **`aom-psy101` (`psy101` branch):**
  ```bash
  cd aom-psy101
  cmake -S . -B build -G Ninja \
    -DCMAKE_BUILD_TYPE=Release \
    -DCMAKE_C_COMPILER=clang -DCMAKE_CXX_COMPILER=clang++ \
    -DCMAKE_C_FLAGS="-march=native -O3" -DCMAKE_CXX_FLAGS="-march=native -O3" \
    -DCMAKE_INTERPROCEDURAL_OPTIMIZATION=ON \
    -DCMAKE_EXE_LINKER_FLAGS="-fuse-ld=lld" \
    -DENABLE_AVX512=ON \
    -DCONFIG_AV1_DECODER=0 -DCONFIG_SHARED=0 \
    -DENABLE_EXAMPLES=ON -DENABLE_TESTS=OFF -DENABLE_DOCS=OFF -DENABLE_TOOLS=OFF
  cmake --build build -j $(nproc) --target aomenc
  sudo cp build/aomenc /usr/local/bin/
  ```

See [GUIDE.md](GUIDE.md) for prerequisite packages and notes (`--clean` runs as a separate command in SVT's `build.sh`; `yasm` avoids a NASM 3.x check error in `aom-psy101`).

### Helper tools (`tools/`)

[`tools/`](../tools/) has its own programs:

- `deint_degrain.py` and `deinterlace.py` need VapourSynth with `bestsource` (or `ffms2`), `mvtools`, `zsmooth`, `znedi3`, `eedi3m`, and `vivtc` (plus optional `misc`). `deint_degrain.py` runs deinterlace/IVTC and MDegrain2 in a single 16-bit graph (see [readme_deint_degrain.md](readme_deint_degrain.md) and [readme_deinterlace.md](readme_deinterlace.md)).
- `mdegrain.py` needs VapourSynth with `ffms2`, `mvtools`, and `zsmooth`. No flag uses thsad 250. `--low` is 150, `--high` is 350, and `--thsad N` sets the strength. Combining those flags prints a warning and exits without encoding.
- Optional, off by default: `--deband {low,medium,high}` (`deint_degrain.py`, `deinterlace.py`, `mdegrain.py`) and CPU `--bm3d` (`deint_degrain.py`, `mdegrain.py`). Both need `vszip` (`paru -S vapoursynth-plugin-vszip`), which is not needed otherwise. See the [tools README](../tools/README.md#deband-and-bm3d-optional).
- `av1grain.py` needs [grav1synth](https://github.com/rust-av/grav1synth).
- `nodownmix-apply.py` uses only Python's standard library to batch-tag or untag `.mkv` files with `.nodownmix` before encoding (or `--remove` afterwards).

The full list and `--check` commands are in the [tools README](../tools/).

## Common Flags

- `--downmix [nightmode|balanced|standard|lfe]`: Stereo downmix profile (default `nightmode`; `lfe` = cinematic full-range fold-down that keeps the LFE through a zero-phase 120 Hz 4th-order Butterworth low-pass).
- `--no-downmix`: Preserve surround for the whole batch (layouts Opus cannot represent are [remuxed untouched](parameters.md#surround-layouts-without-downmix)). Can also be enabled per file by ending a filename with `nodownmix` before `.mkv` (e.g. `Movie.2016-GROUP.nodownmix.mkv`, case-insensitive; the tag stays on the output file and the decision is logged in `conv_logs/`).
- `--autocrop`: Auto-detect and crop black bars (av1an scripts; `xav_automation.py` uses xav's native autocrop).
- `--crf` / `--preset` / `--tune` / `--grain`: Encoder overrides where supported (`svt_opus_encoder.py` and `xav_automation.py` default to `--grain -1` with `--fgs-seed -1`; pass `--grain 0` to disable).
- `--norm-i` / `--norm-tp`: Loudness target and true-peak ceiling. `--norm-i` defaults per file: −23 LUFS with `--no-downmix` or a `nodownmix` tag, −18 LUFS for `nightmode`/`balanced`, −20 LUFS for `standard`/`lfe` (an explicit `--norm-i` always wins); `--norm-tp` defaults to −1.5 dBTP. The target is reached with one linear gain, or auto-lowered when peaks would exceed the ceiling (no compression unless `--audio-drc` is set).
- `--no-norm`: Skip loudness normalization completely (single-pass audio encode).
- `--audio-drc {off,mild,moderate,strong}`: Compression plus peak limiter for mono/stereo output (default `off`; skipped on surround output).
- `--audio-restore FILTERS`: Comma-separated `declick`, `declip`, `fft`, `nlmeans` (default none). See [optional DRC and restoration](parameters.md#optional-drc-and-restoration).
- `--verify` / `--no-verify`: Post-encode Opus verification (default on): re-measures every encoded track and warns about clipping, true-peak overshoot, loudness drift, silent/corrupt output, and duration mismatches. Also checks the final MKV's audio track count, layouts, and relative A/V start times.
- `--nofontsclean` / `-nfc`: Keep every attached font.
- All three encoder scripts support `--workers` (SVT / aom / xav), `--reserve-threads`, and `--check`; `svt_opus_encoder.py` and `xav_automation.py` support `--lp`, `aom_opus_encoder.py` supports `--cpu-used`, `--tune-content`, and `--threads`, and `xav_automation.py` also supports `--buff`, `--no-taskset`, and `--xav-tui`.
- `--check`: Report CPU/encoder plan, required tools, and optional `fonttools` without encoding (supported by all three encoder scripts).

## Audio & Resume Behavior

- **Audio**: Stereo/mono AAC & Opus are remuxed untouched unless `--audio-drc` or `--audio-restore` is set; `>2ch` AAC & Opus are remuxed when downmix is disabled (unless restoration is set), or downmixed to stereo Opus when downmix is enabled. All other codecs stream via a zero-temp-FLAC pipeline (surround layouts Opus cannot represent are remuxed instead): optional restoration / downmix / DRC / 48 kHz `soxr` resample (non-48 kHz sources only) → Pass 1 `ebur128` measurement (I / true peak / LRA) → Pass 2 linear `volume=` gain (target auto-lowered when peaks require), plus a limiter only with DRC → `opusenc` (~64 kbps per full-range channel, Lavf/Lavc tags stripped, RFC 7845 `OpusHead` Input Sample Rate restored) → post-encode verification (per-track `[Verify]` lines, a per-file verification summary in `conv_logs/`, an `Audio:` status line on the console, and a batch summary at the end of the run).
- **Output folders**: `completed/`, `original/`, `failed/`, `conv_logs/`.
- **Resume**: Encodes resume from `.prep.mkv` / `temp-*.mkv` / `output-*.mkv` when present.

## Subtitle Fonts

On the final mux, a font attachment is kept when a remaining ASS/SSA track names it (in `[V4 Styles]`, `[V4+ Styles]`, `[V4++ Styles]`, or `\fn` overrides inside `{...}` blocks). The match can be the attachment filename or a name inside the font: family, subfamily, full name, PostScript name, or a variable-font instance. It ignores case, spaces, hyphens, and underscores, and one leading `@`. Every face in a `.ttf`, `.otf`, `.ttc`, or `.otc` is checked. A font that cannot be read is kept. Byte-identical copies are kept once. Kept fonts and every other attachment are copied straight from the source by ID, so their names, MIME types, descriptions, and UIDs stay unchanged. With no ASS/SSA tracks, every font attachment is dropped. If the subtitles cannot be read, every font stays. `--nofontsclean` / `-nfc` copies every font.

The encode log records one line each for fonts kept, dropped, and missing. Kept and dropped use the font’s full name, not the attachment filename, so the same font matches across MKVs that attach it under different file names. A font that cannot be read is logged as `(unreadable: filename)`. Missing names are the ones written in the subtitles. A semicolon separates names, because a comma can be part of a font name. `(none)` means that list is empty.

```text
    - FONT_CLEAN kept: Arial Bold; Noto Sans CJK JP
    - FONT_CLEAN dropped: Comic Sans MS
    - FONT_CLEAN missing: Open Sans
```

## Further Reading

- How it works and why (HandBrake vs remux, VFR, downmix, folders): **[Encoding guide](GUIDE.md)**
- Encoder flags, loudness normalization, downmix profiles, verification, CFR probe, av1an/xav command lines: **[Parameters](parameters.md)**

MIT — see [`LICENSE.md`](../LICENSE.md).
