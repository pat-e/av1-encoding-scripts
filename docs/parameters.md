# Encoding Configuration Parameters

This document details the configuration parameters used across the AomEnc, SVT-AV1, and xav encoding scripts. How the pipelines run (and why) is in [GUIDE.md](GUIDE.md).

## Audio Loudness Normalization

All scripts use a zero-temp-FLAC streaming two-pass `ffmpeg loudnorm` pipeline (`linear=true`, constant gain + true-peak ceiling) unless `--no-norm` is passed for a single-pass encode. Pass 1 measures integrated loudness, true peak, LRA, and threshold directly from the source MKV (with `-drc_scale 0` and any active downmix filter applied), and Pass 2 streams lossless 24-bit FLAC (`-compression_level 0 -frame_size 4096 -bits_per_raw_sample 24 -fflags +bitexact`) straight into `opusenc`.

- **Target Integrated Loudness (I)**:
  - **`-18.0` LUFS** when downmixing is active (default)
  - **`-23.0` LUFS** (EBU R128 film/surround standard) when `--no-downmix` or a `*nodownmix.mkv` filename tag is active
- **True Peak Ceiling (TP)**: `-1.5` dBTP
- **Loudness Range (LRA)**: `50.0` LU (FFmpeg's maximum LRA, preventing premature dynamic mode on wide-dynamic-range cinematic mixes)
- **Mono handling**: `dual_mono=true` is enabled automatically when the encoded output is mono (`1ch`)
- **Pass 2 reporting**: `loudnorm` Pass 2 summary lines (including measured/output loudness, true peak, and `Linear` vs `Dynamic` normalization type) are captured in `conv_logs/`

The I/TP defaults can be overridden at runtime with `--norm-i` and `--norm-tp`, or normalization can be disabled completely with `--no-norm`.

`loudnorm` true-peak analysis internally outputs 192 kHz. The filtergraph resamples once directly to 48 kHz using `aresample=48000:resampler=soxr:precision=28` (when `libsoxr` is built into FFmpeg; otherwise `aresample=48000`) followed by `aformat=sample_fmts=s32:sample_rates=48000`. After `opusenc` finishes, RFC 7845 Section 5.1 `OpusHead` Input Sample Rate and Ogg page 0 CRC-32 are patched when the source sample rate differs from 48000 Hz, so MKV headers still report the original source rate without double resampling.

## Audio Streaming & Layout-Aware Downmixing

Audio tracks are decoded with `-drc_scale 0` (decoder DRC off) and metadata stripped (`-map_metadata -1`, `-fflags +bitexact`, `opusenc --discard-comments --discard-pictures`).

- **Stereo/mono AAC & Opus (`<=2ch`)**: Always remuxed untouched from the source MKV.
- **Multi-channel AAC & Opus (`>2ch`)**: Remuxed untouched when downmix is disabled (`--no-downmix` or `*nodownmix.mkv`), or downmixed to stereo Opus when downmix is enabled.
- **All other audio codecs** (DTS, DTS-HD, TrueHD, AC3, E-AC3, FLAC, PCM, etc.): Encoded to Opus VBR.
- **Track sync & metadata**: Exact start offsets (ms from `mkvmerge -J` `minimum_timestamp`), BCP-47 languages (`language_ietf`), track names, and Matroska flags (`default`, `forced`, `enabled`, `hearing_impaired`, `visual_impaired`, `text_descriptions`, `commentary`, `original`) are passed directly to `mkvmerge` and preserved.

### Downmix Profiles (`--downmix [MODE]`)

Downmixing is enabled by default (skip globally with `--no-downmix` or per file by ending the filename with a case-insensitive `nodownmix` tag right before `.mkv`, e.g. `Movie.2016-GROUP.nodownmix.mkv`). Filters are selected from `ffprobe`'s exact `channel_layout` (distinguishing e.g. `5.1` back `BL/BR` from `5.1(side)` `SL/SR`, plus `5.0`, `6.1`, `6.1(back)`, `6.1(front)`, `7.1`, `7.1(wide)`, `7.1(wide-side)`, `4.0`, `4.1`, `quad`, `3.0`, `3.0(back)`, `3.1`, `2.1`, positional fallbacks for unlabeled 5/6/8ch tracks, and `aresample=ochl=stereo` for exotic layouts) using `pan '<'` renormalization so mixes cannot clip:

- **`nightmode`** *(default)*: Jellyfin NightmodeDialogue (Collier / Harrelson) — `+10.5 dB` center emphasis, LFE dropped (`FL<FC+0.30*FL+0.30*SL` / `BL`, `7.1` adds both `SL` and `BL` at `0.30`).
- **`balanced`**: Dialogue-forward balanced mix — `+6 dB` center lift while keeping music & ambience fuller (`FL<FC+0.50*FL+0.40*SL` / `BL`, `7.1` uses `0.35` surrounds).
- **`standard`**: Neutral ITU-R BS.775 / RFC 7845 stereo downmix (`FL<FL+0.707*FC+0.707*SL` / `BL`, `7.1` uses `0.50` surrounds).

### Opus VBR Bitrates (Quality-First)

Audio is encoded with `opusenc --vbr` at ~64 kbps per full-range channel based on the encoded output channel count:

| Output Channels | Typical Layout | Opus VBR Bitrate |
| :--- | :--- | ---: |
| 1 | Mono | `64 kbps` |
| 2 | Stereo (including downmixed surround) | `128 kbps` |
| 3 | 3.0 / 2.1 | `192 kbps` |
| 4 | 4.0 / 3.1 / Quad | `256 kbps` |
| 5 | 5.0 | `320 kbps` |
| 6 | 5.1 | `320 kbps` |
| 7 | 6.1 | `384 kbps` |
| 8 | 7.1 | `448 kbps` |

Fallback for other channel counts: `max(64, min(channels * 64, 512))` kbps.

## VFR to CFR Conversion

### `svt_opus_encoder.py`

`svt_opus_encoder.py` uses MediaInfo `FrameRate_Mode` (not a packet-PTS probe). The prep file is indexed with `ffmsindex` and fed to VapourSynth / av1an:

- **≤1080p SDR (8-bit)**: HandBrakeCLI `x264` CRF 0, all-intra (`keyint=1:bframes=0`)
- **≤1080p SDR (10-bit / Hi10p)**: HandBrakeCLI `x264_10bit` CRF 0, all-intra
- **>1080p or HDR, CFR**: mkvmerge video-only remux (no re-encode; keeps HDR10/DoVi track properties)
- **>1080p or HDR, VFR**: HandBrakeCLI `x265_10bit` CRF 0, normal GOP

If VFR is reported but a target frame rate cannot be determined, the source is sent on without a HandBrake pass. If HandBrakeCLI fails or cannot determine the frame rate, ffmpeg is used as a fallback with equivalent settings (forced CFR via `-fps_mode cfr`). Existing 4K/HDR HandBrake re-encode intermediates are discarded and remuxed instead.

HandBrake always gets `--rate` from MediaInfo's original frame rate (never HandBrake's guessed 29.97).

### `aom_opus_encoder.py`

`aom_opus_encoder.py` uses the same intermediate strategy as `svt_opus_encoder.py`. The prep file is indexed with `ffmsindex` and fed to VapourSynth / av1an:

- **≤1080p SDR (8-bit)**: HandBrakeCLI `x264` CRF 0, all-intra (`keyint=1:bframes=0`)
- **≤1080p SDR (10-bit / Hi10p)**: HandBrakeCLI `x264_10bit` CRF 0, all-intra
- **>1080p or HDR, CFR**: mkvmerge video-only remux (no re-encode; keeps HDR10/DoVi track properties)
- **>1080p or HDR, VFR**: HandBrakeCLI `x265_10bit` CRF 0, normal GOP

If HandBrakeCLI fails or cannot determine the frame rate, ffmpeg is used as a fallback with equivalent settings (forced CFR via `-fps_mode cfr`).

### `xav_automation.py`

xav requires seekable, constant-frame-rate input in `yuv420p` or `yuv420p10le` only. MediaInfo/ffprobe "CFR" flags are not trusted.

**Skip HandBrake** (mkvmerge video-only remux, 1080p or 4K/HDR) only when all of these are true:

1. Packet-PTS probe proves CFR (fail-closed)
2. MediaInfo `FrameRate_Mode` is not VFR/Variable
3. Pixel format is already `yuv420p` or `yuv420p10le`

Otherwise HandBrake runs (CFR hammer plus format conversion). ffmpeg is only a fallback if HandBrake produces an empty file.

When HandBrake (or ffmpeg) re-encodes:

- **≤1080p SDR, 8-bit 4:2:0**: `x264` CRF 0, all-intra (`keyint=1:bframes=0`), `yuv420p` (xav upconverts 8-bit internally)
- **≤1080p SDR that needs 10-bit** (Hi10p, 12/16-bit, 4:2:2, 4:4:4, RGB): `x264_10bit` CRF 0, all-intra, `yuv420p10le`
- **>1080p or HDR**: `x265_10bit` CRF 0, normal GOP, `yuv420p10le`

An existing `.prep.mkv` is remade if it is VFR, fails the packet CFR probe, is not xav-compatible, or (for 4K/HDR that should remux) was a leftover HandBrake re-encode.

#### Packet-level CFR probe

The probe reads up to 800 video packets via ffprobe, merges same-frame NAL timestamps within 0.5 ms, and compares inter-frame durations to the median. It fails closed on any doubt (too few packets, negative timestamps, header FPS mismatch, too many outliers).

A handful of duration outliers is treated as GOP-start / probe-window noise, not VFR. The first and last measured duration are dropped before the median/outlier test. At 0.2% max outliers, 2/799 already failed; the floor is now `max(4, 1% of measured durations)`.

| Check | Value |
| :--- | :--- |
| Packets sampled | 800 |
| Minimum unique PTS / durations | 120 |
| Same-frame PTS merge | 0.5 ms |
| Edge durations dropped | first and last (when enough samples remain) |
| Duration slop | max(1.2% of median, 2 ms) — 2 ms so 24 fps MKV 41/42 ms ticks still count as CFR |
| Outliers allowed | `max(4, 1% of measured durations)` |
| Header FPS vs packet FPS | within 3% |

## Encoder-Specific Parameters

### AomEnc (aom-psy101)
> **Special Version Repository**: [https://gitlab.com/damian101/aom-psy101](https://gitlab.com/damian101/aom-psy101) (`psy101` branch)

Parameters passed to the `aom` encoder (as used in `aom_opus_encoder.py`), tuned for maximum quality-per-byte efficiency with chunked `av1an` encoding (no auto grain; `--grain` / `--photon-noise` is off by default):

| Parameter | Value | Description |
| :--- | :--- | :--- |
| `--bit-depth` | `10` | Force 10-bit encoding for better color precision and less banding |
| `--cpu-used` | `2` (≤1080p) / `3` (>1080p) | Speed preset (0–6). Lower is slower/higher efficiency; overridable via `--cpu-used` |
| `--good` | *(flag)* | Good quality mode (deadline preset) |
| `--end-usage` | `q` | Constant Quality mode |
| `--cq-level` | `25` | Target quality level (0–63). Lower is higher quality/larger file. Always passed; overridable via `--crf` |
| `--min-q` | `0` | Allow full quality on clean/flat frames (do not artificially clamp quantizer) |
| `--threads` | `2` (≤1080p) / `4` (>1080p) | Threads per av1an worker (also sets `--set-thread-affinity`); overridable via `--threads` |
| `--row-mt` | `1` | Enable row-based multi-threading within each worker |
| `--tune-content` | `psy` | Psychovisual efficiency mode in `aom-psy101` (keeps loop restoration, 64-pt transforms, and full block RDO; overridable via `--tune-content`) |
| `--tune` | `ssim` | Perceptual SSIM rate-distortion tuning (`aom-psy101` default; overridable via `--tune`) |
| `--sharpness` | `2` | Edge protection that avoids halos in live-action |
| `--arnr-maxframes` | `7` | Temporal AltRef lookahead window |
| `--arnr-strength` | `1` | Light AltRef temporal filtering for fine texture/grain retention without excessive smoothing |
| `--quant-b-adapt` | `1` | Universal B-frame quantization efficiency |
| `--frame-parallel` | `0` | Keep backward CDF probability updates enabled across frames (~1–3% better compression efficiency) |
| `--auto-tiling` | `0` | Disable `aom-psy101`'s automatic tile splitting so explicit `--tile-columns`/`--tile-rows` control tiling (omitted automatically on mainline `aomenc` without `--auto-tiling`) |
| `--tile-columns` | `0` (≤1080p) / `1` (>1080p) | Single tile at ≤1080p for max spatial prediction efficiency; 2 tile columns at 4K for decode parallelism |
| `--tile-rows` | `0` | Single tile row |
| `--gf-max-pyr-height` | `5` | Golden Frame pyramid height (max is 5) |
| `--deltaq-mode` | `2` (SDR) / `5` (HDR) | Perceptual delta-Q for SDR (`2`), BT.2020 HDR delta-Q for HDR (`5`) |
| `--enable-keyframe-filtering` | `0` | Disable internal KF filtering so chunk joins in Av1an stay clean |
| `--disable-kf` | *(flag)* | Disable internal keyframes (av1an inserts them at scene cuts) |
| `--kf-max-dist` | `9999` | Keep max keyframe distance high within chunks |
| `--sb-size` | `64` (≤1080p) / `dynamic` (>1080p) | 64×64 superblocks at ≤1080p (tuned for `--tune-content=psy`); dynamic 64/128 at 4K for large smooth areas |
| `--enable-cdef` | `1` | Explicitly enable CDEF deringing (overrides `aom-psy101`'s `0` default for cleaner small-file compression) |
| `--enable-chroma-deltaq` | `1` | Enable chroma quantization adjustment |
| `--enable-qm` | `1` | Enable quantization matrices for better high-frequency detail retention |
| `--lag-in-frames` | `64` (≤1080p) / `48` (>1080p) | Lookahead buffer (`aom-psy101` supports up to 128; capped at 48 on 4K to bound per-worker RAM) |
| `--color-primaries` | `bt709` (SDR) / `bt2020` (HDR) | Color primaries |
| `--transfer-characteristics`| `bt709` (SDR) / `smpte2084` (PQ) / `arib-std-b67` (HLG) | Transfer characteristics |
| `--matrix-coefficients` | `bt709` (SDR) / `bt2020ncl` (HDR) | Matrix coefficients. VapourSynth uses `matrix_in_s="709"` or `"2020ncl"` to match. |

*(Note: `--cq-level` defaults to `25` for all resolutions and can be overridden via `--crf`. `--photon-noise` is omitted by default unless `--grain` is provided. Dolby Vision sources are encoded as HDR10/HLG AV1; Av1an/aom does not emit a DoVi RPU.)*

### SVT-AV1 (SVT-AV1-Essential)
> **Special Version Repository**: [https://github.com/nekotrix/SVT-AV1-Essential/](https://github.com/nekotrix/SVT-AV1-Essential/)

Parameters initialized for the `svt-av1` encoder (as used in `svt_opus_encoder.py`). Color metadata and preset are chosen per file from MediaInfo (SDR vs HDR, height ≤1080 vs 4K). CRF is always `30` unless `--crf` is passed, so Essential does not apply `--quality medium` (CRF 35) above 1080p.

| Parameter | SDR | HDR (PQ) | HDR (HLG) | Description |
| :--- | :--- | :--- | :--- | :--- |
| `--preset` | `1` (≤1080p) / `2` (>1080p) | `2` | `2` | Speed preset. Lower is slower and yields better compression efficiency. HDR uses 2 even at 1080p. |
| `--crf` | `30` | `30` | `30` | Constant Rate Factor. Always passed. |
| `--color-primaries` | `1` (BT.709) | `9` (BT.2020) | `9` (BT.2020) | Color primaries. |
| `--transfer-characteristics` | `1` (BT.709) | `16` (PQ / SMPTE 2084) | `18` (HLG) | Transfer characteristics. |
| `--matrix-coefficients` | `1` (BT.709) | `9` (BT.2020 NCL) | `9` (BT.2020 NCL) | Matrix coefficients. VapourSynth uses `matrix_in_s="709"` or `"2020ncl"` to match. |
| `--scd` | `0` | `0` | `0` | Scene change detection OFF (av1an handles scene cuts). |
| `--scm` | `0` | `0` | `0` | Screen content detection OFF (0: off, 1: on, 2: content adaptive). |
| `--keyint` | `0` | `0` | `0` | Keyframe interval OFF (av1an inserts keyframes). |
| `--lp` | `2` (≤1080p) / `4` (>1080p) | `2` (≤1080p) / `4` (>1080p) | `2` (≤1080p) / `4` (>1080p) | LevelOfParallelism per av1an worker (0–6). Chosen from video height unless `--lp` is set. |
| `--tune` | `2` | `2` | `2` | SVT-AV1-Essential tune: 0=VQ, 1=PSNR, 2=SSIM, 3=IQ, 4=MS_SSIM. |
| `--film-grain` | `-1` | `-1` | `-1` | SVT-AV1-Essential automatic non-denoising grain analysis (`--film-grain-denoise` stays `0`). `-1` = auto (default), `0` = off, `1–50` = manual. Requires `v4.3.1-Essential-fast` (`2a341eb3+`). |
| `--fgs-seed` | `-1` | `-1` | `-1` | Pre-tested film-grain seed sequence to avoid repeating grain patterns. Passed whenever `--grain != 0`. |
| `--progress` | `2` | `2` | `2` | Detailed progress output. |

*(Note: `--preset`, `--crf`, `--tune`, and `--grain` can be overridden when executing the script. Pass `--grain 0` to omit both `--film-grain` and `--fgs-seed`. At startup, `svt_opus_encoder.py` probes `SvtAv1EncApp --help` and automatically omits `--film-grain -1` / `--fgs-seed -1` on older or non-Essential binaries so encodes still succeed cleanly. Dolby Vision sources are encoded as HDR10/HLG AV1; Av1an/SVT does not emit a DoVi RPU.)*

### SVT-AV1 via xav (SVT-AV1-Essential)

Parameters used for the `svt-av1` encoder when invoked via `xav` (as used in `xav_automation.py`):

| Parameter | Value | Description |
| :--- | :--- | :--- |
| `--preset` | `1` (≤1080p) / `2` (>1080p) | Speed preset. Chosen from video height only (HDR 1080p stays preset 1 unless `--preset` is set). |
| `--tune` | `2` | SVT-AV1-Essential tune mode: 0=VQ, 1=PSNR, 2=SSIM, 3=IQ, 4=MS_SSIM. |
| `--crf` | `30` | Constant Rate Factor. Always passed for every resolution so Essential does not apply `--quality medium` (CRF 35) above 1080p. |
| `--lp` | `2` (≤1080p) / `4` (>1080p) | LevelOfParallelism per xav worker (0–6). Chosen from video height unless `--lp` is set. |
| `--film-grain` | `-1` | SVT-AV1-Essential automatic non-denoising grain analysis (`--film-grain-denoise` stays `0`). `-1` = auto (default), `0` = off, `1–50` = manual. Requires `v4.3.1-Essential-fast` (`2a341eb3+`). |
| `--fgs-seed` | `-1` | Pre-tested film-grain seed sequence to avoid repeating grain patterns. Passed whenever `--grain != 0`. |

*(Note: `--preset`, `--tune`, `--crf`, and `--grain` can be overridden when executing the script; `--grain 0` omits both `--film-grain` and `--fgs-seed`. At startup, `xav_automation.py` probes `xav`'s parameter validator and automatically omits `--film-grain -1` / `--fgs-seed -1` on older `xav` binaries for compatibility. Color primaries/transfer/matrix are not set on the xav command line.)*

## Chunking Encoder Initiation Commands

### av1an (AomEnc)
Arguments used to start `av1an` using the AomEnc encoder:
```text
av1an -i <vpy_script> -o <encoded_mkv> -n \
  -e aom \
  --resume \
  --sc-pix-format yuv420p \
  -c mkvmerge \
  --set-thread-affinity <threads> \
  --pix-format yuv420p10le \
  --force \
  --no-defaults \
  -w <calculated_workers> \
  --passes 2 \
  -v "<aom_encoder_parameters_above>"
```

`<calculated_workers>` and `--set-thread-affinity` scale with `--threads` after reserving the last 2 logical CPUs (`--reserve-threads`): ≤1080p defaults to `--threads=2`, `allowed // 2` workers (`15` workers on 32 threads); >1080p defaults to `--threads=4`, `allowed // 4` workers (`7` workers on 32 threads). Override with `--threads` / `--workers`.

*(Note: `--photon-noise <int>` is appended to the `av1an` arguments only when `--grain` is provided at runtime.)*

### av1an (SVT-AV1)
Arguments used to start `av1an` using the SVT-AV1 encoder:
```text
av1an -i <vpy_script> -o <encoded_mkv> -n \
  -e svt-av1 \
  --resume \
  --sc-pix-format yuv420p \
  -c mkvmerge \
  --set-thread-affinity <affinity> \
  --pix-format yuv420p10le \
  --force \
  --no-defaults \
  -w <calculated_workers> \
  -v "<svt_av1_encoder_parameters_above>"
```

`<calculated_workers>` and `--set-thread-affinity` scale with `--lp` after reserving the last 2 logical CPUs (`--reserve-threads`): ≤1080p defaults to `--lp 2`, `allowed // 2` workers, `--set-thread-affinity 2` (`15` workers on 32 threads); >1080p defaults to `--lp 4`, `allowed // 5` workers, `--set-thread-affinity 5` (`6` workers on 32 threads). Override with `--lp` / `--workers`.

The VapourSynth script uses `ffms2.Source`, optional `std.CropAbs` when `--autocrop` is set, then `resize.Point` to `YUV420P10` with `matrix_in_s="709"` (SDR) or `"2020ncl"` (HDR).

### xav (SVT-AV1)
Arguments used to start `xav` using the SVT-AV1 encoder (as used in `xav_automation.py`):
```text
taskset -c 0-<last_allowed> xav -e svt-av1 \
  -p "--preset <preset> --tune <tune> --crf <crf> --lp <lp> --film-grain <grain> --fgs-seed -1" \
  -w <workers> \
  -b <buff> \
  <intermediate_file> \
  <encoded_video_file>
```
- `taskset -c`: Pins xav to every logical CPU except the last two (32 threads → `0-29`). Override with `--reserve-threads`. Skip pinning with `--no-taskset`. (`xav_automation.py` is Linux-only; on Windows, run under Arch Linux or WSL with Arch Linux such as `cachyos-wsl`.)
- Progress UI: By default, `xav` runs inside a PTY wrapper that keeps a single updating inline progress line and prints/logs `xav`'s `DONE` summary box without switching to the alternate screen. Pass `--xav-tui` to use `xav`'s native fullscreen alternate-screen TUI instead.
- `--lp`: Defaults to `2` for ≤1080p and `4` for >1080p so SVT does not auto-size each encode to the whole CPU. Override with `--lp`.
- `-w`: Scales with `--lp` (`allowed // 2` for `--lp 2`, `allowed // 5` for `--lp 4`; `1` for `--lp 0`). On a 32-thread CPU (`allowed = 30`): `15` workers for ≤1080p and `6` workers for >1080p. Override with `--workers`.
- `-b`: Extra pre-decoded chunks buffered ahead of workers. Defaults to `min(4, workers)` for ≤1080p and `min(3, workers)` for >1080p. Override with `--buff` (use `--buff 0` for 10-bit zero-copy).
- `--preset`: Defaults to `1` for ≤1080p, `2` for >1080p (overridable via `--preset`).
- `--tune`: Defaults to `2` (SSIM) (overridable via `--tune`).
- `--crf`: Defaults to `30` for all resolutions (overridable via `--crf`). Always passed.
- `--film-grain` / `--fgs-seed`: Defaults to `--film-grain -1 --fgs-seed -1` (Essential automatic non-denoising grain analysis; requires `v4.3.1-Essential-fast` / `2a341eb3+`). Override with `--grain N` (`-1` to `50`; `--grain 0` omits both flags).

*(Note: `--preset`, `--tune`, `--crf`, and `--grain` can be overridden when executing the script, which modifies the arguments passed to `-p`. No `-a` flag is used — audio processing is handled entirely by the script.)*
