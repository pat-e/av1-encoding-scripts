# Encoding guide

How the batch AV1 scripts run, and why they take the paths they do. Encoder flag tables live in [`parameters.md`](parameters.md). Crop detection is documented in [`../cropdetect/`](../cropdetect/). Denoise and film grain are documented in [`../tools/`](../tools/).

## Scripts

*   **`aom_opus_encoder.py`**: Uses the `aom` encoder (specifically designed for the `aom-psy101` fork) via `av1an`. Auto-detects SDR vs HDR and 1080p vs 4K with the same intermediate/automation path as `svt_opus_encoder.py`. Default `cq-level` is 25, `--tune=ssim`, `--tune-content=psy`, `--deltaq-mode=2` (SDR) / `5` (HDR), resolution-aware `--cpu-used` / `--sb-size` / `--tile-columns` / `--threads` / workers (reserving the last 2 logical CPUs).
*   **`svt_opus_encoder.py`**: Uses the `svt-av1` encoder (specifically designed for the `SVT-AV1-Essential` fork) via `av1an`. Auto-detects SDR vs HDR and 1080p vs 4K, then selects the matching intermediate, VapourSynth matrix, and SVT color/preset/parallelism settings (reserving the last 2 logical CPUs).
*   **`xav_automation.py`**: Uses the `xav` chunking encoder and `svt-av1` (SVT-AV1-Essential) instead of `av1an`. Features native autocrop, scene-detect, and chunking. A fail-closed packet-PTS CFR probe plus pixel-format checks decide whether to remux video-only or run HandBrake (with format conversion to `yuv420p` / `yuv420p10le` when needed).

A standalone crop detector lives in [`../cropdetect/`](../cropdetect/). The same logic is embedded directly in `svt_opus_encoder.py` and `aom_opus_encoder.py` via `--autocrop` so each encoder script stays self-contained.

Standalone helpers live in [`../tools/`](../tools/). `nodownmix-apply.py` batch-adds or removes the `.nodownmix` filename tag right before `.mkv` (in place, with `-n`/`--dry-run` and `-r`/`--recursive` support, no external tools needed). `mdegrain.py` denoises a folder of MKVs, including VFR and 4K/HDR, into CFR `yuv420p10le` files that `xav_automation.py` can take. No flag uses thsad 250. `--low` is 150, `--high` is 350, and `--thsad N` sets the strength. Combining those flags prints a warning and exits without encoding. `av1grain.py` adds grav1synth film grain to finished AV1 MKVs (`--preset Modern35-3` by default, or `--iso` / `--preset`). The grain is signalled in the AV1 headers, so the video is not re-encoded.

## Prerequisites

The scripts require several external tools to be installed and available in your system's `PATH`:

*   **ffmpeg** & **ffprobe**: For video/audio extraction, filtering (cropdetect), EBU R128 (`ebur128`) loudness measurement and post-encode verification, and (in `xav_automation.py`) packet-level CFR probing.
*   **mkvtoolnix** (`mkvmerge`, `mkvextract`, `mkvpropedit`): For remuxing the final MKV file, reading subtitle tracks and attachments during font cleanup, and restoring track metadata.
*   **fonttools** (optional Python package): Reads the name inside a font file so unused attachments can be dropped. Arch: `sudo pacman -S python-fonttools`. Elsewhere: `pip install fonttools`. If it is missing, font cleanup is skipped and every font stays attached.
*   **opusenc** (opus-tools): For encoding audio tracks to the Opus codec.
*   **mediainfo**: For extracting detailed media information (especially frame rate details and HDR metadata).
*   **av1an**: The core chunking encoder used by `svt_opus_encoder.py` and `aom_opus_encoder.py` to run multiple encode workers in parallel.
*   **HandBrakeCLI**: Used as a CFR pre-processor when a re-encode is required. `svt_opus_encoder.py` and `aom_opus_encoder.py` use it for ≤1080p SDR and for VFR 4K/HDR. `xav_automation.py` uses it unless packets prove CFR, MediaInfo is not VFR, and the pixel format is already `yuv420p` or `yuv420p10le`.
*   **ffmsindex** (ffms2): For indexing the video intermediate for Vapoursynth (`svt_opus_encoder.py` and `aom_opus_encoder.py`).
*   **Vapoursynth**: Required by `av1an` as the frame server via the generated `.vpy` scripts (`svt_opus_encoder.py` and `aom_opus_encoder.py`). On Arch Linux, `ffms2` installs into `/usr/lib/vapoursynth`, which VapourSynth and `av1an` do not scan by default unless `VAPOURSYNTH_EXTRA_PLUGIN_PATH` is exported:
    ```bash
    echo 'export VAPOURSYNTH_EXTRA_PLUGIN_PATH=/usr/lib/vapoursynth' | sudo tee /etc/profile.d/vapoursynth-plugins.sh && source /etc/profile.d/vapoursynth-plugins.sh
    ```
    Run `svt_opus_encoder.py --check` or `aom_opus_encoder.py --check` to confirm both Python VapourSynth and `av1an` (`com.vapoursynth.ffms2`) load it.
*   *(Specific to `aom_opus_encoder.py`)*: **aom-psy101** encoder. You must download the correct version from [Damian101's aom-psy101 GitLab](https://gitlab.com/damian101/aom-psy101).
*   *(Specific to `svt_opus_encoder.py`)*: **SVT-AV1-Essential** encoder. You must download the correct version from [nekotrix's SVT-AV1-Essential GitHub](https://github.com/nekotrix/SVT-AV1-Essential/).
*   *(Specific to `xav_automation.py`)*: **xav** chunking encoder (Linux-only — run on Arch Linux / derivatives or WSL with Arch Linux such as `cachyos-wsl`). You must download the source from [emrakyz's xav GitHub](https://github.com/emrakyz/xav) and build it specifically with the SVT-AV1-Essential encoder. xav does not use `av1an`, `ffmsindex`, or VapourSynth. The script pins `xav` with **taskset** (`util-linux`, already on Arch) so the last two logical CPUs stay free for the OS, desktop, and ssh.

### Optimized Native Encoder Builds (Single-Machine Linux / Arch)

If you compile the encoders directly on the machine that will run them (no need to copy binaries to older CPUs), these build commands enable native CPU instructions (`-march=native` + AVX-512 on Zen 4/5 or Ice Lake+), static linking, and Clang + `lld` LTO (plus 2-stage PGO for SVT-AV1-Essential). Prerequisites on Arch: `clang`, `lld`, `llvm`, `cmake`, `ninja`, `nasm`, `yasm`, `ffms2` (plus `libdovi` / `libhdr10plus-rs` for DoVi/HDR10+ in SVT-AV1-Essential).

**SVT-AV1-Essential (`v4.3.1-Essential-fast` / `2a341eb3+`):**
```bash
git clone https://github.com/nekotrix/SVT-AV1-Essential.git
cd SVT-AV1-Essential/Build/linux
# If rebuilding an existing tree, run `./build.sh --clean` first as a separate command (--clean exits immediately).
./build.sh --release --gen Ninja --jobs $(nproc) \
  --cc clang --cxx clang++ \
  --static --native --enable-avx512 \
  --enable-lto --enable-pgo \
  --enable-dovi --enable-hdr10plus --use-ffms2
sudo cp ../../Bin/Release/SvtAv1EncApp ../../Bin/Release/SvtFgEssential ../../Bin/Release/SvtScdEssential /usr/local/bin/
```

**`aom-psy101` (`psy101` branch, active psychovisual `libaom` fork):**
```bash
git clone -b psy101 https://gitlab.com/damian101/aom-psy101.git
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
*(Omitting `-DENABLE_NASM=ON` lets CMake use `yasm`, avoiding a NASM 3.x multipass check error on Arch. `CONFIG_AV1_DECODER=0` skips the decoder since `dav1d`/`ffmpeg` handle decoding.)*

## Features

*   **Automated Batch Processing**: Simply place your `.mkv` files in the same directory as the script. The script will process them one by one.
*   **Resumable Encoding**: `svt_opus_encoder.py` and `aom_opus_encoder.py` pass `--resume` to `av1an`. All three scripts reuse an existing `.prep.mkv` intermediate, encoded video (`temp-*.mkv`), and remuxed `output-*.mkv` when those files are already usable. If an encode fails, the source is moved to `failed/` and intermediates are kept so a retry can continue.
*   **Audio Normalization and Downmixing**:
    *   **Zero-temp-FLAC streaming pipeline**: Pass 1 measures loudness directly from the source MKV with DRC disabled (`-drc_scale 0`), and Pass 2 pipes lossless 24-bit FLAC straight from `ffmpeg` into `opusenc` (no multi-GB temporary FLAC files on disk).
    *   **Two-pass, pure-linear EBU R128 normalization (with opt-in DRC/restoration)**: Pass 1 measures integrated loudness, true peak, and LRA with FFmpeg's `ebur128` meter (mono measured as dual-mono) through the same pre-gain filter chain as Pass 2; Pass 2 applies one linear `volume=` gain, `min(norm_i − measured_I, norm_tp − measured_TP)` — by default no `loudnorm`, no compression, no limiter, LRA untouched. When reaching the target would push the true peak above the ceiling, the target is **auto-lowered** instead and the log says so. The default target follows each file's effective downmix mode: **`-23.0 LUFS`** (EBU R128) when `--no-downmix` or a `*nodownmix.mkv` filename tag is active, **`-18.0 LUFS`** for `nightmode`/`balanced`, **`-20.0 LUFS`** for `standard`/`lfe`; True Peak `-1.5 dBTP`. Configurable via `--norm-i` / `--norm-tp`, or disabled completely with `--no-norm` (single-pass encode). Opt-in `--audio-drc {off,mild,moderate,strong}` adds stereo/mono `acompressor` + latency-compensated `alimiter`, and `--audio-restore` adds `declick`/`declip`/`fft`/`nlmeans` (with lookahead delay compensated via `apad`+`atrim`). The planned gain, any auto-lowered target, and the exact Pass 2 filter chain are logged in `conv_logs/`.
    *   **48 kHz resampling only when needed + RFC 7845 header restoration**: Native 48 kHz sources are never resampled. Other rates (44.1 kHz, 96 kHz, …) are resampled once directly to 48 kHz using `soxr` (`precision=28`, when built into FFmpeg), and RFC 7845 `OpusHead` Input Sample Rate + Ogg page 0 CRC are patched so the MKV header still reports the original source sample rate without double resampling.
    *   **Post-encode & final-MKV verification** (default on, `--no-verify` to skip): every encoded `.opus` track is re-measured with the same EBU R128 meter plus `ffprobe` duration, and the final muxed MKV is checked for audio track count, speaker layouts, and A/V relative start timestamps. The log shows post-Opus I / TP / LRA / duration per track and a per-file verification summary, the console prints an `Audio:` status line per file, and a batch summary lists every file at the end. Warnings: clipping (`> 0.0 dBTP`), true-peak overshoot (`> --norm-tp + 1.0 dB`), loudness drift (`> ±1.0 LU` from the effective target), silent/corrupt output, duration mismatch (`> 0.25 s`, accepting both Matroska `DURATION` conventions for delayed tracks), and final-MKV layout/sync mismatches. Warnings never abort a file.
    *   **Layout-aware stereo downmixing & surround validation**: Enabled by default using `--downmix [nightmode|balanced|standard|lfe]` (`nightmode` = Jellyfin NightmodeDialogue, `balanced` = +6 dB dialogue lift with fuller music/ambience, `standard` = neutral ITU-R BS.775 / RFC 7845, `lfe` = cinematic full-range fold-down that keeps the LFE through a zero-phase 120 Hz 4th-order Butterworth low-pass). Matrices are generated from `ffprobe`'s resolved speaker names (`5.1` back `BL/BR` vs `5.1(side)` `SL/SR`, `6.0`, `6.1`, `7.0`, `7.1`, `4.0`, `quad`, `3.0`, `2.1`, etc.; height channels such as `5.1.2`/`7.1.4` are dropped cleanly and logged). `nightmode`/`balanced`/`standard` use `pan '<'` clipping protection; `lfe` uses `pan '='` in float when a measured linear gain follows (Pass 2 brings the peak under `--norm-tp`) and `pan '<'` with `--no-norm` or for silent tracks. Skip globally with `--no-downmix` or per file by ending the filename with `nodownmix` right before `.mkv` (e.g. `Movie.2016-GROUP.nodownmix.mkv`, case-insensitive; tag is kept on the output and the decision is logged in `conv_logs/`). Without downmix, Opus-compatible side/back layouts (`quad(side)`, `5.0(side)`, `5.1(side)`, `6.1(back)`) are mapped to canonical RFC 7845 speaker layouts via `channelmap`, while Opus-incompatible layouts (`2.1`, `3.0(back)`, `3.1`, `4.0`, `4.1`, `6.0`, `7.0`, `7.1(wide)`/`7.1(wide-side)`, `5.1.2`, `>8ch`, etc.) are remuxed untouched instead of scrambling speakers.
    *   **Smart codec & bitrate handling**: Stereo/mono `aac` and `opus` tracks are remuxed untouched by default (re-encoded when `--audio-drc` or `--audio-restore` is explicitly active). Multi-channel (`>2ch`) `aac` and `opus` tracks are remuxed untouched when downmix is disabled (including under `--audio-restore` if their layout is unreported or Opus-incompatible), or downmixed to stereo Opus when downmix is enabled. All other codecs are encoded with `opusenc --vbr` at quality-first bitrates (~64 kbps per full-range channel: e.g., `64k` mono, `128k` stereo, `320k` 5.1, `384k` 6.1, `448k` 7.1) with Lavf/Lavc metadata tags stripped.
    *   **Full MKV metadata preservation**: Uses `mkvmerge -J` for exact millisecond track sync (`minimum_timestamp`), BCP-47 languages (`language_ietf`), track titles, and Matroska track flags (`default`, `forced`, `enabled`, `hearing_impaired`, `visual_impaired`, `text_descriptions`, `commentary`, `original`), and captures `ffmpeg`, `opusenc`, and `mkvmerge` output in `conv_logs/`.
*   **VFR to CFR Conversion**: Detects Variable Frame Rate (VFR) media and converts it to Constant Frame Rate (CFR) when needed.
    *   `svt_opus_encoder.py` and `aom_opus_encoder.py` use MediaInfo `FrameRate_Mode`. ≤1080p SDR always gets a HandBrake x264 all-intra intermediate. 4K/HDR CFR is an mkvmerge video-only remux (keeps HDR/DoVi metadata). VFR 4K/HDR uses HandBrake `x265_10bit`. ffmpeg is a fallback.
    *   `xav_automation.py` does not trust MediaInfo/ffprobe "CFR" flags. A packet-PTS probe must prove CFR, MediaInfo must not report VFR, and the pixel format must already be `yuv420p` or `yuv420p10le` before HandBrake is skipped. Then mkvmerge video-only remuxes (1080p or 4K/HDR). Otherwise HandBrake converts to CFR and to an xav-compatible 4:2:0 8-bit or 10-bit format. ffmpeg is a fallback.
*   **Automatic Cropping**: Optional `--autocrop` flag detects black bars and applies the crop in VapourSynth before encoding (in `svt_opus_encoder.py` and `aom_opus_encoder.py`). `xav_automation.py` relies on xav's native autocrop (no CLI flag).
*   **Subtitle font cleanup**: On the final mux, a font attachment is kept when a remaining ASS/SSA style or `\fn` override names it. That includes `[V4 Styles]`, `[V4+ Styles]`, `[V4++ Styles]`, and `\fn` inside `{...}` override blocks on Dialogue and Comment lines (plain-text `\fn` outside `{...}` is ignored). The match can be the attachment’s filename or a name inside the font: family, subfamily, full name, PostScript name, typographic family or subfamily, or a variable-font instance. Matching ignores case, spaces, hyphens, and underscores, and one leading `@` (the ASS vertical-text marker). Every face in a `.ttf`, `.otf`, `.ttc`, or `.otc` is checked, so a later face in a collection is not missed. A font that cannot be read is kept. Byte-identical copies are kept once. Kept fonts and every non-font attachment are copied straight from the source by attachment ID, so their names, MIME types, descriptions, and UIDs stay unchanged. Names the subtitles ask for but no attachment provides are not in the output; they are logged as missing. With no ASS/SSA tracks, every font attachment is dropped. If the subtitles cannot be read, every font stays. `--nofontsclean` / `-nfc` copies every font instead.
    The per-file log in `conv_logs/` has one line for kept, one for dropped, and one for missing. Kept and dropped use the font’s full name, not the attachment filename, so the same font can be tracked across MKVs that use different file names. A font that cannot be read is logged as `(unreadable: filename)`. Names are separated with `; ` because a comma can be part of a font name (`Arial, Bold`). An empty list is `(none)`.

    ```
        - FONT_CLEAN kept: Arial Bold; Noto Sans CJK JP
        - FONT_CLEAN dropped: Comic Sans MS
        - FONT_CLEAN missing: Open Sans
    ```
*   **Organized Output**:
    *   Completed files are moved to a `completed/` directory.
    *   Original files are moved to an `original/` directory.
    *   Failed files are moved to a `failed/` directory, preserving intermediates for retry.
    *   Files ffmpeg cannot decode are moved to `original/` and skipped.
    *   Per-file processing logs are saved in a `conv_logs/` directory.
    *   Temporary files are automatically cleaned up upon success.

## Usage

It is highly recommended to place these scripts (or symbolic links to them) in a directory that is included in your system's `PATH` variable (e.g., `~/bin` on Linux/macOS, or a custom Scripts folder on Windows). This allows you to run the commands directly from any directory.

To use the scripts, open your terminal (bash, PowerShell, etc.), navigate to the folder containing your `.mkv` files, and simply type the name of the script.

### `aom_opus_encoder.py`

```bash
aom_opus_encoder.py [options]
```

**Options:**
*   `--downmix [MODE]`: Stereo downmix profile for multi-channel (`>2ch`) audio tracks (including `>2ch` AAC/Opus): `nightmode` (default, Jellyfin NightmodeDialogue), `balanced` (+6 dB dialogue lift, fuller music/ambience), `standard` (neutral ITU-R BS.775 / RFC 7845), or `lfe` (cinematic full-range fold-down that keeps the LFE: zero-phase 120 Hz 4th-order Butterworth LFE low-pass, LFE mixed at 0.8 / −1.9 dB). Mutually exclusive with `--no-downmix`.
*   `--no-downmix`: Preserve original audio channel layouts — remuxing Opus-incompatible surround layouts (`2.1`, `4.0`, `6.0`, `7.1(wide-side)`, `5.1.2`, `>8ch`, etc.) and `>2ch` AAC/Opus untouched, and defaulting loudness target to `-23.0 LUFS` unless `--norm-i` is set — for the whole batch. Can also be triggered per file without the flag by ending its filename with `nodownmix` right before `.mkv` (case-insensitive; tag is kept in `completed/` and the decision is logged in `conv_logs/`). Stereo/mono AAC/Opus tracks are remuxed unless `--audio-drc` or `--audio-restore` is active.
*   `--autocrop`: Automatically detect and crop black bars from the video.
*   `--crf <int>`: Override aom `cq-level`. Default: 25 for all resolutions (SDR and HDR).
*   `--cpu-used <int>`: Override aom `--cpu-used` speed preset (`0–6`). Default: `2` for ≤1080p, `3` for >1080p.
*   `--tune <ssim|psnr>`: Override aom `--tune` metric (default: `ssim`).
*   `--tune-content <psy|psy101|film|default>`: Override aom `--tune-content` mode (default: `psy` for best quality/size efficiency; `psy101` for high-bitrate sharpness).
*   `--threads <N>`: Override aom `--threads` (and av1an `--set-thread-affinity`) per worker. Default: `2` for ≤1080p, `4` for >1080p.
*   `--workers <N>`: Override av1an `-w`. Default is `allowed // threads` after reserving the last 2 logical CPUs (`15` at ≤1080p, `7` at >1080p on a 32-thread CPU).
*   `--reserve-threads <N>`: Logical CPUs left free for the OS / remote access (default: 2).
*   `--grain <int>`: Set the `photon-noise` value for grain synthesis. Disabled by default.
*   `--audio-drc <off|mild|moderate|strong>`: Optional dynamic range compression (`acompressor` + latency-compensated `alimiter`) for mono/stereo outputs (default: `off`; skipped on surround).
*   `--audio-restore <FILTERS>`: Optional comma-separated audio restoration filters (`declick`, `declip`, `fft`, `nlmeans`) run before downmix and loudness measurement, with `fft`/`nlmeans` lookahead compensated via `apad`+`atrim`.
*   `--norm-i <float>`: Target integrated loudness in LUFS, reached with one linear gain or auto-lowered when peaks require it (no compression). Default per file: `-23.0` with `--no-downmix` or a `nodownmix` tag, `-18.0` for `nightmode`/`balanced`, `-20.0` for `standard`/`lfe`. An explicit value always wins (accepted range `-70` to `-5`).
*   `--norm-tp <float>`: True-peak ceiling in dBTP (default: `-1.5`, leaving headroom for Opus coding overshoot; accepted range `-20` to `0`).
*   `--no-norm`: Disable loudness normalization completely (single-pass audio encode).
*   `--verify` / `--no-verify`: Post-encode Opus verification (default: on). Re-measures each encoded track (EBU R128 I, true peak, LRA, duration) and warns about clipping, true-peak overshoot, loudness drift, silent/corrupt output, and duration mismatches. `--no-verify` skips the extra decode pass.
*   `--nofontsclean`, `-nfc`: Keep every font attachment. Default: drop fonts that remaining ASS/SSA tracks do not name. A font that cannot be read is kept.
*   `--check`: Check required tools, `aomenc` (`aom-psy101`), VapourSynth/`ffms2`, and `fonttools`, print the CPU/encoder plan, and exit without encoding.

**Workflow specific to `aom_opus_encoder.py`:**
1. **Detection**: Same MediaInfo HDR/4K rules as `svt_opus_encoder.py`. 10-bit BT.709 Hi10p stays SDR.
2. **Video Preparation**: ≤1080p SDR gets a HandBrake x264 all-intra CFR intermediate. 4K/HDR CFR is an mkvmerge video-only remux. VFR 4K/HDR uses HandBrake `x265_10bit`. ffmpeg is a fallback. The prep file is indexed with `ffmsindex` and fed to VapourSynth (`709` for SDR, `2020ncl` for HDR).
3. **Video Encode**: `av1an` + `aom-psy101`, two passes. Efficiency-first parameters: `--tune=ssim`, `--tune-content=psy`, `--frame-parallel=0`, `--enable-cdef=1`, `--arnr-strength=1`, `--min-q=0`, `--auto-tiling=0`, `--deltaq-mode=2` (SDR) / `5` (HDR `BT.2020`). Resolution-aware parallelism after reserving the last 2 logical CPUs: ≤1080p uses `--cpu-used=2`, `--sb-size=64`, `--tile-columns=0`, `--lag-in-frames=64`, `--threads=2`, and `allowed // 2` workers (`15` on 32T); >1080p uses `--cpu-used=3`, `--sb-size=dynamic`, `--tile-columns=1`, `--lag-in-frames=48`, `--threads=4`, and `allowed // 4` workers (`7` on 32T). `cq-level` is always 25 unless `--crf` is set; `--grain` / `--photon-noise` is off by default. HDR sets BT.2020 / PQ (or HLG) color metadata.
4. **Audio / Remux / Failures**: Same as `svt_opus_encoder.py`.

### `svt_opus_encoder.py`

```bash
svt_opus_encoder.py [options]
```

**Options:**
*   `--downmix [MODE]`: Stereo downmix profile for multi-channel (`>2ch`) audio tracks (including `>2ch` AAC/Opus): `nightmode` (default, Jellyfin NightmodeDialogue), `balanced` (+6 dB dialogue lift, fuller music/ambience), `standard` (neutral ITU-R BS.775 / RFC 7845), or `lfe` (cinematic full-range fold-down that keeps the LFE: zero-phase 120 Hz 4th-order Butterworth LFE low-pass, LFE mixed at 0.8 / −1.9 dB). Mutually exclusive with `--no-downmix`.
*   `--no-downmix`: Preserve original audio channel layouts — remuxing Opus-incompatible surround layouts (`2.1`, `4.0`, `6.0`, `7.1(wide-side)`, `5.1.2`, `>8ch`, etc.) and `>2ch` AAC/Opus untouched, and defaulting loudness target to `-23.0 LUFS` unless `--norm-i` is set — for the whole batch. Can also be triggered per file without the flag by ending its filename with `nodownmix` right before `.mkv` (case-insensitive; tag is kept in `completed/` and the decision is logged in `conv_logs/`). Stereo/mono AAC/Opus tracks are remuxed unless `--audio-drc` or `--audio-restore` is active.
*   `--autocrop`: Automatically detect and crop black bars from the video.
*   `--preset <int>`: Override SVT-AV1 preset. Default: 1 if height ≤1080 and SDR, else 2.
*   `--crf <int>`: Override SVT-AV1 CRF. Default: 30 for all resolutions (SDR and HDR).
*   `--grain <int>`: SVT-AV1-Essential `--film-grain` level (`-1` to `50`). Default: `-1` (automatic non-denoising grain analysis with `--fgs-seed -1`; requires `v4.3.1-Essential-fast` / `2a341eb3+`). Pass `0` to disable film grain synthesis, or `1–50` for a fixed level.
*   `--tune <int>`: SVT-AV1-Essential `--tune` mode: 0=VQ, 1=PSNR, 2=SSIM, 3=IQ, 4=MS_SSIM (default: 2 = SSIM).
*   `--lp <N>`: Override SVT-AV1-Essential `--lp` (LevelOfParallelism 0–6) per av1an worker. Default: `2` for ≤1080p, `4` for >1080p. `0` lets a single worker auto-size to the allowed CPUs.
*   `--workers <N>`: Override av1an `-w`. Default scales with `--lp` after reserving the last two logical CPUs (`allowed // 2` for `--lp 2` at ≤1080p, `allowed // 5` for `--lp 4` at >1080p → 15 and 6 on a 32-thread CPU).
*   `--reserve-threads <N>`: Logical CPUs left free for the OS / remote access (default: 2).
*   `--audio-drc <off|mild|moderate|strong>`: Optional dynamic range compression (`acompressor` + latency-compensated `alimiter`) for mono/stereo outputs (default: `off`; skipped on surround).
*   `--audio-restore <FILTERS>`: Optional comma-separated audio restoration filters (`declick`, `declip`, `fft`, `nlmeans`) run before downmix and loudness measurement, with `fft`/`nlmeans` lookahead compensated via `apad`+`atrim`.
*   `--norm-i <float>`: Target integrated loudness in LUFS, reached with one linear gain or auto-lowered when peaks require it (no compression). Default per file: `-23.0` with `--no-downmix` or a `nodownmix` tag, `-18.0` for `nightmode`/`balanced`, `-20.0` for `standard`/`lfe`. An explicit value always wins (accepted range `-70` to `-5`).
*   `--norm-tp <float>`: True-peak ceiling in dBTP (default: `-1.5`, leaving headroom for Opus coding overshoot; accepted range `-20` to `0`).
*   `--no-norm`: Disable loudness normalization completely (single-pass audio encode).
*   `--verify` / `--no-verify`: Post-encode Opus verification (default: on). Re-measures each encoded track (EBU R128 I, true peak, LRA, duration) and warns about clipping, true-peak overshoot, loudness drift, silent/corrupt output, and duration mismatches. `--no-verify` skips the extra decode pass.
*   `--nofontsclean`, `-nfc`: Keep every font attachment. Default: drop fonts that remaining ASS/SSA tracks do not name. A font that cannot be read is kept.
*   `--check`: Check required tools, `SvtAv1EncApp` capabilities, VapourSynth/`ffms2`, and `fonttools`, print the CPU/encoder plan, and exit without encoding.

**Workflow specific to `svt_opus_encoder.py`:**
1. **Detection**: MediaInfo HDR format/transfer (PQ/HLG/DoVi) and height `>1080` choose the encode path. 10-bit BT.709 Hi10p stays SDR.
2. **Video Preparation**: ≤1080p SDR gets a HandBrake x264 all-intra CFR intermediate. 4K/HDR CFR is an mkvmerge video-only remux. VFR 4K/HDR uses HandBrake `x265_10bit`. ffmpeg is a fallback. The prep file is indexed with `ffmsindex` and fed to VapourSynth (`709` for SDR, `2020ncl` for HDR).
3. **Video Encode**: `av1an` + SVT-AV1-Essential. Parallelism is resolution-aware after reserving the last two logical CPUs: ≤1080p uses `--lp 2`, `allowed // 2` workers, and `--set-thread-affinity 2` (15 workers on 32 threads); >1080p uses `--lp 4`, `allowed // 5` workers, and `--set-thread-affinity 5` (6 workers on 32 threads). CRF is always 30 unless `--crf` is set. HDR 1080p uses preset 2 (same as 4K). HDR sets BT.2020 / PQ (or HLG) color metadata.
4. **Audio / Remux / Failures**: Same as `xav_automation.py` (ordered AAC/Opus remux or LUFS→Opus, restore track titles/flags, move failures to `failed/`).

### `xav_automation.py`

```bash
xav_automation.py [options]
```

**Options:**
*   `--downmix [MODE]`: Stereo downmix profile for multi-channel (`>2ch`) audio tracks (including `>2ch` AAC/Opus): `nightmode` (default, Jellyfin NightmodeDialogue), `balanced` (+6 dB dialogue lift, fuller music/ambience), `standard` (neutral ITU-R BS.775 / RFC 7845), or `lfe` (cinematic full-range fold-down that keeps the LFE: zero-phase 120 Hz 4th-order Butterworth LFE low-pass, LFE mixed at 0.8 / −1.9 dB). Mutually exclusive with `--no-downmix`.
*   `--no-downmix`: Keep surround layouts — remuxing Opus-incompatible surround layouts (`2.1`, `4.0`, `6.0`, `7.1(wide-side)`, `5.1.2`, `>8ch`, etc.) and `>2ch` AAC/Opus untouched, and defaulting loudness target to `-23.0 LUFS` unless `--norm-i` is set — for the whole batch. You can also trigger no-downmix for a single file without the flag by ending its filename with `nodownmix` right before `.mkv` (e.g. `Movie.2016-GROUP.nodownmix.mkv`, case-insensitive, preceded by `.`, `-`, `_`, or space). The tag is kept on the output filename in `completed/`, and each file’s decision is logged in `conv_logs/` (e.g. `No-downmix: yes (filename tag)`). Stereo/mono AAC/Opus are remuxed unless `--audio-drc` or `--audio-restore` is active.
*   `--preset <int>`: Override SVT-AV1 preset. Default: 1 if height ≤1080, else 2 (height only; HDR 1080p still uses preset 1 unless overridden).
*   `--tune <int>`: SVT-AV1-Essential `--tune` mode: 0=VQ, 1=PSNR, 2=SSIM, 3=IQ, 4=MS_SSIM (default: 2 = SSIM).
*   `--crf <int>`: Override SVT-AV1 CRF. Default: 30 for all resolutions (SDR and HDR). Always passed so Essential does not use CRF 35 above 1080p.
*   `--grain <int>`: SVT-AV1-Essential `--film-grain` level (`-1` to `50`). Default: `-1` (automatic non-denoising grain analysis with `--fgs-seed -1`; requires `v4.3.1-Essential-fast` / `2a341eb3+`). Pass `0` to disable film grain synthesis, or `1–50` for a fixed level.
*   `--audio-drc <off|mild|moderate|strong>`: Optional dynamic range compression (`acompressor` + latency-compensated `alimiter`) for mono/stereo outputs (default: `off`; skipped on surround).
*   `--audio-restore <FILTERS>`: Optional comma-separated audio restoration filters (`declick`, `declip`, `fft`, `nlmeans`) run before downmix and loudness measurement, with `fft`/`nlmeans` lookahead compensated via `apad`+`atrim`.
*   `--norm-i <float>`: Target integrated loudness in LUFS, reached with one linear gain or auto-lowered when peaks require it (no compression). Default per file: `-23.0` with `--no-downmix` or a `nodownmix` tag, `-18.0` for `nightmode`/`balanced`, `-20.0` for `standard`/`lfe`. An explicit value always wins (accepted range `-70` to `-5`).
*   `--norm-tp <float>`: True-peak ceiling in dBTP (default: `-1.5`, leaving headroom for Opus coding overshoot; accepted range `-20` to `0`).
*   `--no-norm`: Disable loudness normalization completely (single-pass audio encode).
*   `--verify` / `--no-verify`: Post-encode Opus verification (default: on). Re-measures each encoded track (EBU R128 I, true peak, LRA, duration) and warns about clipping, true-peak overshoot, loudness drift, silent/corrupt output, and duration mismatches. `--no-verify` skips the extra decode pass.
*   `--nofontsclean`, `-nfc`: Keep every font attachment. Default: drop fonts that remaining ASS/SSA tracks do not name. A font that cannot be read is kept.
*   `--workers <N>`: Override xav `-w`. Default scales with `--lp` after reserving the last two logical CPUs (`allowed // 2` for `--lp 2` at ≤1080p, `allowed // 5` for `--lp 4` at >1080p → 15 and 6 on a 32-thread CPU).
*   `--reserve-threads <N>`: How many logical CPUs at the high end xav must not use (default: 2). On 32 threads that is CPUs `0-29`.
*   `--no-taskset`: Do not pin `xav` or intermediate encoders (`HandBrakeCLI`/`ffmpeg`) with `taskset`. Worker count still follows the reserved-CPU formula unless `--workers` is set.
*   `--xav-tui`: Show `xav`'s native fullscreen alternate-screen TUI instead of the default inline single-line progress wrapper (which keeps terminal scrollback intact and logs `xav`'s `DONE` summary).
*   `--lp <N>`: Override SVT-AV1-Essential `--lp` (LevelOfParallelism 0–6) for each xav worker. Default: `2` for ≤1080p, `4` for >1080p. `0` lets a single worker auto-size to the whole CPU.
*   `--buff <N>`: Override xav `-b` (extra pre-decoded chunks buffered ahead of workers). Default: `min(4, workers)` for ≤1080p, `min(3, workers)` for >1080p. Pass `0` for 10-bit zero-copy.

**Workflow specific to `xav_automation.py`:**
1. **CFR / pixel-format gate**: ffprobe packet PTS must prove CFR (fail-closed). MediaInfo `FrameRate_Mode` is not treated as proof of CFR. If MediaInfo reports VFR, HandBrake always runs. A few GOP-start or probe-window duration outliers are allowed so real CFR MKVs are not sent to HandBrake. xav accepts only `yuv420p` or `yuv420p10le`; anything else (4:2:2, 4:4:4, RGB, 12-bit+) is converted.
2. **Video Preparation**: Skip HandBrake only when packets prove CFR, MediaInfo is not VFR, and the pixel format is already xav-compatible. Then mkvmerge video-only remuxes (1080p or 4K/HDR; no re-encode; keeps HDR10/DoVi track properties). Otherwise HandBrake: x264 all-intra for ≤1080p SDR 8-bit 4:2:0, `x264_10bit` all-intra for 1080p SDR that needs 10-bit, `x265_10bit` normal GOP for >1080p or HDR. ffmpeg is a fallback if HandBrake produces an empty file.
3. **Video Encode**: `xav` handles autocrop, scene-detect, and chunking natively. Starts it as `taskset -c 0-(N-3) xav -e svt-av1 -p "--preset <p> --tune <t> --crf <c> --lp <lp> --film-grain <g> --fgs-seed -1" -w <workers> -b <buff>` (leaving the last two logical CPUs free — on a 32-thread CPU: cores 0–29; `--grain 0` omits `--film-grain` and `--fgs-seed`). By default, `xav` runs inside a PTY wrapper that translates its alternate-screen redraws into a single updating inline progress line and prints/logs `xav`'s `DONE` summary box so your terminal scrollback is never cleared (use `--xav-tui` to restore `xav`'s native fullscreen TUI). Parallelism and chunk pre-decode buffering are resolution-aware: ≤1080p uses `--lp 2`, `allowed // 2` workers, and `-b 4` (15 workers / `-b 4` on 32 threads); >1080p uses `--lp 4`, `allowed // 5` workers, and `-b 3` (6 workers / `-b 3` on 32 threads), keeping 4K RAM well-bounded while preventing worker stalls when scenes finish together. No `av1an` or `.vpy` required. CRF is always 30 unless `--crf` is set (same as `svt_opus_encoder.py`), so Essential does not apply `--quality medium` / CRF 35 above 1080p.
4. **Audio Processing**: Stereo/mono AAC and Opus tracks are remuxed untouched; `>2ch` AAC/Opus tracks are remuxed when downmix is disabled or downmixed to stereo Opus when downmix is enabled. All other audio tracks run through a zero-temp-FLAC streaming pipeline: layout-aware stereo downmix (`--downmix [nightmode|balanced|standard|lfe]`; skipped globally via `--no-downmix` or per file via a `*nodownmix.mkv` tag), two-pass EBU R128 normalization (`ebur128` Pass 1, mono as dual-mono; pure-linear `volume=` Pass 2 with the target auto-lowered instead of compressing; `-23.0 LUFS` without downmix, `-18.0 LUFS` for `nightmode`/`balanced`, `-20.0 LUFS` for `standard`/`lfe`, or skipped with `--no-norm`), 48 kHz `soxr` resample only for non-48 kHz sources, 24-bit FLAC pipe straight into `opusenc`, RFC 7845 `OpusHead` Input Sample Rate restoration, and post-encode verification (skip with `--no-verify`).
5. **Remuxing**: Combines using `mkvmerge` (xav video + processed/remuxed audio + source subs/chapters). Font attachments are filtered as described under Subtitle font cleanup; other attachments are copied. The `FONT_CLEAN` lines are written to that file’s log. Track metadata (flags, titles, languages) is restored from the source. Failed files move the source MKV to `failed/` while keeping video intermediates for easy retry resuming.

## Process workflow

1.  **Preparation**: Scans for `.mkv` files (skipping intermediates such as `.prep.mkv`, `temp-*`, `output-*`) and checks for required tools.
2.  **Analysis**: Examines video and audio tracks using `ffprobe` and `mediainfo`. `xav_automation.py` also probes packet timestamps to confirm true CFR.
3.  **Video Processing**:
    *   Runs crop detection (if `--autocrop` is enabled in the av1an scripts).
    *   Creates a video intermediate when required (see per-script workflows above).
    *   Encodes the video using `av1an` (or `xav` for `xav_automation.py`).
4.  **Audio Processing**:
    *   Remuxes stereo/mono AAC and Opus untouched (and `>2ch` AAC/Opus when downmix is disabled).
    *   Streams other tracks (plus `>2ch` AAC/Opus when downmixing) through optional layout-aware downmix, two-pass EBU R128 pure-linear normalization (unless `--no-norm`), 48 kHz `soxr` resampling (non-48 kHz sources only), and `opusenc`.
    *   Verifies every encoded Opus track (unless `--no-verify`) and records the results in the log, the console `Audio:` line, and the end-of-run batch summary.
5.  **Muxing**: Combines the newly encoded video and audio tracks using `mkvmerge`, copying source subtitles, non-font attachments, and chapters. Font attachments are kept when a remaining ASS/SSA track names them. A font that cannot be read is also kept. `--nofontsclean` copies every font. The encode log records `FONT_CLEAN kept`, `dropped`, and `missing` (one line each, names separated by `; `). Synchronization delays, metadata, and languages are preserved.
6.  **Cleanup**: Moves files to respective folders (`completed/`, `original/`) and deletes temporary working files. On failure, the source goes to `failed/` and intermediates are kept.

## Notes

- Encoding AV1 takes a significant amount of time and CPU resources.
- Ensure you have sufficient disk space, as the scripts generate intermediate CRF 0 video files which can be very large depending on the length and resolution of the source media.
- Dolby Vision sources are encoded as HDR10/HLG AV1. Av1an/aom/SVT and xav do not emit a DoVi RPU; the mkvmerge remux path keeps source DoVi track properties on the *intermediate* only.

## License

This project is licensed under the MIT License - see [`LICENSE.md`](../LICENSE.md).
