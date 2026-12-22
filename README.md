# AV1 Encoding Scripts

Batch-encode `.mkv` files to **AV1** video and **Opus** audio. Drop your MKVs in a folder, run one script, and get organized `completed/`, `original/`, `failed/`, and `conv_logs/` folders with automatic resume support.

## Scripts

| Script | Tool / Encoder | Purpose |
| :--- | :--- | :--- |
| [`xav_automation.py`](xav_automation.py) | [xav](https://github.com/emrakyz/xav) + [SVT-AV1-Essential](https://github.com/nekotrix/SVT-AV1-Essential/) | Native autocrop/chunking, packet-CFR probe, CRF 30 (default). |
| [`svt_opus_encoder.py`](svt_opus_encoder.py) | [SVT-AV1-Essential](https://github.com/nekotrix/SVT-AV1-Essential/) via av1an | Auto SDR/HDR & 1080p/4K, CRF 30, tune SSIM. |
| [`aom_opus_encoder.py`](aom_opus_encoder.py) | [aom-psy101](https://gitlab.com/damian101/aom-psy101) via av1an | Auto SDR/HDR & 1080p/4K, efficiency-tuned `--tune=ssim --tune-content=psy`, two-pass cq-level 25. |
| [`cropdetect/cropdetect.py`](cropdetect/cropdetect.py) | ffmpeg cropdetect | Safe crop detection for mixed aspect ratios ([docs](cropdetect/)). |
| [`tools/deint_degrain.py`](tools/deint_degrain.py) | QTGMC / VIVTC + MDegrain2 | Single-pass 16-bit auto IVTC / QTGMC + MDegrain2 (optional CPU BM3D / deband) before encoding ([docs](docs/readme_deint_degrain.md)). |
| [`tools/deinterlace.py`](tools/deinterlace.py) | QTGMC / VIVTC (16-bit) | Standalone auto IVTC (`23.976p`) & 16-bit QTGMC deinterlacing, optional deband ([docs](docs/readme_deinterlace.md)). |
| [`tools/mdegrain.py`](tools/mdegrain.py) | MDegrain2 (mvtools) | Standalone 16-bit denoise (optional CPU BM3D / deband) before encoding ([docs](tools/)). |
| [`tools/av1grain.py`](tools/av1grain.py) | [grav1synth](https://github.com/rust-av/grav1synth) | Add film grain to finished AV1 MKVs without re-encoding ([docs](tools/)). |
| [`tools/nodownmix-apply.py`](tools/nodownmix-apply.py) | Python stdlib | Batch-add or remove `.nodownmix` filename tags ([docs](tools/)). |

## Quick Start

Put the scripts (or symlinks) on your `PATH`, `cd` into a folder of `.mkv` files, and run one:

```bash
xav_automation.py
# or: svt_opus_encoder.py
# or: aom_opus_encoder.py
```

### Common Options

- **Audio downmix**: `--downmix [nightmode|balanced|standard|lfe]` (default `nightmode`; `lfe` is a cinematic fold-down that keeps the LFE through a zero-phase 120 Hz low-pass), or keep surround via `--no-downmix` / per-file `*.nodownmix.mkv` tag (layouts Opus cannot represent are remuxed untouched).
- **Loudness**: two-pass EBU R128 with one linear gain (no compression unless `--audio-drc` is set; the target is auto-lowered when peaks would exceed the ceiling). `--norm-i` defaults per file: `-23 LUFS` without downmix (`--no-downmix` / `*.nodownmix.mkv`), `-18 LUFS` for `nightmode`/`balanced`, `-20 LUFS` for `standard`/`lfe`; `--norm-tp -1.5 dBTP`; `--no-norm` to skip.
- **Audio filters (opt-in)**: `--audio-drc {off,mild,moderate,strong}` (default `off`; mono/stereo output only) and `--audio-restore declick,declip,fft,nlmeans` (default none).
- **Verification**: every encoded Opus track is re-measured (loudness, true peak, LRA, duration) with clipping, overshoot, drift, silence, and duration-mismatch warnings in the log and the per-file/batch summaries, then the final MKV's audio track count, layouts, and A/V starts are checked (on by default, `--no-verify` to skip).
- **Video**: `--crf`, `--preset` / `--cpu-used`, `--tune`, `--tune-content` (`aom`), `--grain` (SVT scripts default to `--film-grain -1 --fgs-seed -1`; `aom` off by default), `--autocrop` (av1an scripts), `--lp` (SVT), `--threads` (`aom`), `--workers`, `--reserve-threads`, `--buff`, `--no-taskset`, `--xav-tui` (`xav`), and `--check` (all scripts).
- **Fonts**: Unused ASS/SSA font attachments are cleaned automatically (skip with `--nofontsclean` / `-nfc`).

## Highlights

- **Streaming Opus audio**: Stereo/mono AAC & Opus remuxed untouched unless DRC or restoration is requested (`>2ch` remuxed when downmix is off, or downmixed to stereo Opus). Everything else streams via zero-temp-FLAC (except surround layouts Opus cannot represent): optional filters / downmix / 48 kHz `soxr` resample (non-48 kHz sources only) → `ebur128` Pass 1 measurement → linear `volume=` gain → `opusenc` with RFC 7845 sample-rate restoration → post-encode verification.
- **Full MKV preservation**: Preserves BCP-47 languages, track titles, sync delays, Matroska flags, chapters, subtitles, and referenced subtitle fonts.
- **Core requirements**: `ffmpeg`, `ffprobe`, `mkvmerge`, `mkvextract`, `mkvpropedit`, `opusenc`, `mediainfo`, `HandBrakeCLI`, plus `xav` (or `av1an` + `ffmsindex` + VapourSynth). Optional: `fonttools` for unused-font cleanup, VapourSynth `vszip` for the prep tools' `--deband` / `--bm3d`.

## Documentation

- **[Full README & details](docs/readme_main.md)** — complete requirements, flags, audio pipeline, and subtitle font cleanup behavior
- **[Encoding guide](docs/GUIDE.md)** — how each script works and why (HandBrake vs remux, VFR, downmix, folders, optimized native `SVT-AV1-Essential` & `aom-psy101` builds)
- **[Parameters](docs/parameters.md)** — encoder flag tables, loudness normalization/downmix/verification specs, CFR probe, and av1an/xav commands
- **[Benchmarks](docs/benchmark.md)** — measured 7950X3D worker, `--lp`, `-b`, RAM, and preset 0/1/2 comparisons
- **[Production Benchmarks](docs/benchmark2.md)** — real-world anonymized `xav_automation.py` batch log analysis (old vs. new settings)
- **[Cross-Encoder Benchmarks](docs/benchmark3.md)** — head-to-head `aom-psy101` vs. `SVT-AV1-Essential` (`av1an` & `xav`) Vship GPU quality, size, and speed comparison
- **[Deint + Degrain guide](docs/readme_deint_degrain.md)** — unified single-pass 16-bit auto IVTC / QTGMC + MDegrain2 setup, flags, and presets
- **[Deinterlace guide](docs/readme_deinterlace.md)** — standalone `deinterlace.py` Arch Linux setup (including GCC 16+ `eedi3m`), auto IVTC vs 16-bit QTGMC, flags, and presets
- **[Tools](tools/)** & **[Cropdetect](cropdetect/)** — standalone helper scripts

MIT — see [`LICENSE.md`](LICENSE.md).
