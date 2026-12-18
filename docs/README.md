# Docs

| File | What it is |
| :--- | :--- |
| [readme_main.md](readme_main.md) | Detailed project overview (requirements, flags, audio pipeline, subtitle font cleanup) |
| [GUIDE.md](GUIDE.md) | How the encoders run, and why (HandBrake vs remux, audio, subtitle fonts, folders) |
| [parameters.md](parameters.md) | Encoder flags, loudness normalization, downmix profiles, post-encode verification, CFR probe, av1an/xav command lines |
| [benchmark.md](benchmark.md) | Measured 7950X3D benchmarks for workers, `--lp`, `-b`, RAM, and presets 0–2 |
| [benchmark2.md](benchmark2.md) | Real-world production `xav_automation.py` log benchmarks (old vs. new settings, anonymized) |
| [benchmark3.md](benchmark3.md) | Head-to-head `aom-psy101` vs. `SVT-AV1-Essential` (`av1an` & `xav`) quality (Vship GPU), size, and speed comparison |
| [readme_deint_degrain.md](readme_deint_degrain.md) | `tools/deint_degrain.py` reference guide (single-pass 16-bit auto IVTC / QTGMC + MDegrain2, Arch Linux install, flags) |
| [readme_deinterlace.md](readme_deinterlace.md) | `tools/deinterlace.py` reference guide (Arch Linux / GCC 16+ install, auto IVTC vs 16-bit QTGMC, flags, presets) |

Crop detection lives in [`../cropdetect/`](../cropdetect/). Deinterlace/IVTC, denoise, film grain, and `.nodownmix` filename tagging live in [`../tools/`](../tools/). `mdegrain.py` defaults to thsad 250. `--low` is 150, `--high` is 350, and `--thsad N` sets the strength.
