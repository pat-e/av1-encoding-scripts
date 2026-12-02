# AV1 Encoding Scripts

Batch-encode `.mkv` files to **AV1** video and **Opus** audio. Drop the MKVs in a folder, run one of the scripts, get `completed/`, `original/`, and `failed/` plus per-file logs.

| Script | Encoder | Notes |
| :--- | :--- | :--- |
| [`svt_opus_encoder.py`](svt_opus_encoder.py) | [SVT-AV1-Essential](https://github.com/nekotrix/SVT-AV1-Essential/) via av1an | Auto SDR/HDR and 1080p/4K. Default CRF 30, tune SSIM. |
| [`aom_opus_encoder.py`](aom_opus_encoder.py) | [aom-psy101](https://gitlab.com/damian101/aom-psy101) via av1an | Same prep path as SVT. Default cq-level 25, two-pass. |
| [`xav_automation.py`](xav_automation.py) | [xav](https://github.com/emrakyz/xav) + SVT-AV1-Essential | Native autocrop/chunking. Packet-CFR probe before HandBrake. CRF 30 always (not Essential’s 35 above 1080p). |
| [`cropdetect/cropdetect.py`](cropdetect/cropdetect.py) | ffmpeg cropdetect | Safe crop for mixed AR (flashbacks, IMAX). Own [readme](cropdetect/). |
| [`tools/mdegrain.py`](tools/mdegrain.py) | MDegrain2 (mvtools) | Denoise before the xav queue. Default thsad 250, `--low` 150, `--high` 350. VFR and 4K/HDR. Writes a measured grain table `<name>.tbl` (SvtFgEssential). Own [readme](tools/). |
| [`tools/av1grain.py`](tools/av1grain.py) | [grav1synth](https://github.com/rust-av/grav1synth) | Film grain on finished AV1 MKVs, no re-encode. Uses a matching `<name>.tbl` from `mdegrain.py` when present (wins over `--iso` / `--preset`). Own [readme](tools/). |
| [`tools/nodownmix-apply.py`](tools/nodownmix-apply.py) | Python stdlib | Batch-add or `--remove` `.nodownmix` tags before `.mkv` for per-file `--no-downmix` (supports `-n` dry-run, `-r` recursive). Own [readme](tools/). |

Put the scripts (or symlinks) on your `PATH`, `cd` to a directory of `.mkv` files, and run the script you want:

```bash
svt_opus_encoder.py
# or: aom_opus_encoder.py
# or: xav_automation.py
```

**Requires in `PATH`:** ffmpeg, ffprobe, mkvmerge, mkvextract, mkvpropedit, opusenc, mediainfo, HandBrakeCLI. Av1an scripts also need av1an, ffmsindex, and VapourSynth. xav needs `xav` built with SVT-AV1-Essential. Linux also needs `taskset` (util-linux) to pin the encode off the last two logical CPUs. On Windows 11 and Windows Server 2022 the same pin is a process affinity mask, with no extra tool. That mask names at most 64 logical CPUs; any beyond that stay free. Python [fonttools](https://github.com/fonttools/fonttools) is optional (Arch: `python-fonttools`, otherwise `pip install fonttools`). Without it, unused-font cleanup is skipped and every font stays attached.

[`tools/`](tools/) has its own programs. `mdegrain.py` needs VapourSynth with ffms2, mvtools, and zsmooth. No flag uses thsad 250. `--low` is 150, `--high` is 350, and `--thsad N` sets the strength. Combining those flags prints a warning and exits without encoding. `mdegrain.py` also writes a grain table per movie with `SvtFgEssential` from SVT-AV1-Essential v4.3.1+ (`--grain-table pair|auto|off`). `av1grain.py` needs [grav1synth](https://github.com/rust-av/grav1synth), plus an `ffprobe` with libdav1d for grain tables. `nodownmix-apply.py` uses only Python's standard library to batch-tag or untag `.mkv` files with `.nodownmix` before encoding (or `--remove` afterwards). The full list and `--check` commands are in that readme.

Common flags: `--downmix [nightmode|balanced|standard]` (default `nightmode`), `--no-downmix` (or per file by ending a filename with `nodownmix` before `.mkv`, e.g. `Movie.2016-GROUP.nodownmix.mkv`, case-insensitive; the tag stays on the output file and the decision is logged in `conv_logs/`), `--autocrop` (av1an scripts), `--crf` / `--preset` / `--tune` / `--grain` where the encoder supports them, `--norm-i` / `--norm-tp` (defaults −18 LUFS when downmixing / −23 LUFS with `--no-downmix` or a `nodownmix` tag; −1.5 dBTP, LRA 50 LU), `--no-norm` (skip loudness normalization), `--nofontsclean` / `-nfc` (keep every attached font). `xav_automation.py` also has `--workers`, `--lp`, `--reserve-threads`, and `--no-taskset`.

Audio: stereo/mono AAC & Opus remuxed untouched; `>2ch` AAC & Opus remuxed when downmix is disabled, or downmixed to stereo Opus when downmix is enabled; all other codecs stream via zero-temp-FLAC two-pass loudnorm → single-step 48 kHz `soxr` resample → `opusenc` (~64 kbps per full-range channel, RFC 7845 Input Sample Rate header restored). Output folders: `completed/`, `original/`, `failed/`, `conv_logs/`. Encodes resume from `.prep.mkv` / `temp-*.mkv` when present.

**Subtitle fonts:** On the final mux, a font attachment is kept when a remaining ASS/SSA track names it (in `[V4 Styles]`, `[V4+ Styles]`, `[V4++ Styles]`, or `\fn` overrides inside `{...}` blocks). The match can be the attachment filename or a name inside the font: family, subfamily, full name, PostScript name, or a variable-font instance. It ignores case, spaces, hyphens, and underscores, and one leading `@`. Every face in a `.ttf`, `.otf`, `.ttc`, or `.otc` is checked. A font that cannot be read is kept. Byte-identical copies are kept once. Kept fonts and every other attachment are copied straight from the source by ID, so their names, MIME types, descriptions, and UIDs stay unchanged. With no ASS/SSA tracks, every font attachment is dropped. If the subtitles cannot be read, every font stays. `--nofontsclean` / `-nfc` copies every font. The encode log records one line each for fonts kept, dropped, and missing. Kept and dropped use the font’s full name, not the attachment filename, so the same font matches across MKVs that attach it under different file names. A font that cannot be read is logged as `(unreadable: filename)`. Missing names are the ones written in the subtitles. A semicolon separates names, because a comma can be part of a font name. `(none)` means that list is empty.

```
    - FONT_CLEAN kept: Arial Bold; Noto Sans CJK JP
    - FONT_CLEAN dropped: Comic Sans MS
    - FONT_CLEAN missing: Open Sans
```

How it works and why (HandBrake vs remux, VFR, downmix, folders): **[Encoding guide](docs/GUIDE.md)**  
Encoder flags, loudnorm, CFR probe, av1an/xav command lines: **[Parameters](docs/parameters.md)**

MIT — see [`LICENSE.md`](LICENSE.md).
