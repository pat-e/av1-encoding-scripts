# Cross-Encoder Comparison (`aom_opus_encoder.py` vs. `svt_opus_encoder.py` vs. `xav_automation.py`)

Head-to-head size, speed, and perceptual quality comparison of all three encoding scripts on the exact same 1080p clip using their default settings (with `--autocrop` enabled on the two `av1an` scripts to match `xav`'s automatic pillarbox cropping).

This complements the `xav` scaling benchmarks in [`benchmark.md`](benchmark.md) and real-world `xav_automation.py` production logs in [`benchmark2.md`](benchmark2.md).

---

## 1. Test Environment & Source Clip

- **CPU:** AMD Ryzen 9 7950X3D (16 cores / 32 threads), 30 logical CPUs allowed (last 2 reserved)
- **GPU (metrics):** NVIDIA GeForce RTX 4090 running [Vship](https://codeberg.org/Line-fr/Vship) (`core.vship` VapourSynth plugin: `SSIMULACRA2`, `BUTTERAUGLI`, `CVVDP`)
- **Encoders & wrappers:**
  - `aom_opus_encoder.py`: `av1an 0.6.0-unstable (rev 641ce62)` + `aom-psy101 3.14.1-174-g74890d72b1` (native Clang + LTO + AVX-512 build)
  - `svt_opus_encoder.py`: `av1an 0.6.0-unstable (rev 641ce62)` + `SVT-AV1-Essential v4.3.1-fast` (native Clang + LTO + PGO + AVX-512 build)
  - `xav_automation.py`: `xav 0.1.0-10f27cb` + `SVT-AV1-Essential 4.3.1-2a341eb3`
- **Source clip:** `53.39s` (`1,280` frames @ `23.976 fps`), `1920×1080` 10-bit `yuv420p10le` H.264 pillarboxed 4:3 SDR (`430.98 MB` total; `403.33 MB` / `60,439 kbps` video + 5.1 DTS-HD MA audio + 3 PGS subtitle tracks)
- **Commands used:**
  - `aom_opus_encoder.py --autocrop` → 2-pass `--cpu-used=2 --cq-level=25 --tune=ssim --tune-content=psy --deltaq-mode=2 --sb-size=64 --tile-columns=0 --tile-rows=0 --frame-parallel=0 --min-q=0 --enable-cdef=1 --arnr-strength=1 --lag-in-frames=64 --auto-tiling=0 --threads=2`, `-w 15 --set-thread-affinity 2`, photon-noise off
  - `svt_opus_encoder.py --autocrop` → 1-pass `--preset 1 --crf 30 --tune 2 --lp 2 --film-grain -1 --fgs-seed -1 --scd 0 --scm 0 --keyint 0`, `-w 15 --set-thread-affinity 2`
  - `xav_automation.py` → `taskset -c 0-29 xav -e svt-av1 -p --preset 1 --tune 2 --crf 30 --lp 2 --film-grain -1 --fgs-seed -1 -w 15 -b 4`

### Measurement Methodology

- `av1an --autocrop` cropped `aom` and `svt` to `1440×1080` (`left=240, right=240`), while `xav` auto-cropped to `1444×1080` (`left=238, right=238`, 2 px wider per side).
- To keep metrics strictly pixel-aligned across all three runs, `source` and `xav` were cropped to the exact shared `1440×1080` region (`left=240` on source, `left=2` on `xav`), with explicit BT.709 limited-range frame props (`_Matrix=1`, `_Transfer=1`, `_Primaries=1`, `_Range=1`) on both source and encodes.
- `xav` was also scored at its native `1444×1080` (`source` cropped `left=238`) to verify no crop-boundary skew; scores differed by ≤0.15 points.

---

## 2. Summary Results (All 1,280 Frames)

![AV1 Cross-Encoder Comparison: aom-psy101 vs. SVT-AV1-Essential (av1an & xav)](img/benchmark3_comparison.png)

| Metric | `aom_opus_encoder.py` (`aom-psy101`) | `svt_opus_encoder.py` (`SVT-AV1` via `av1an`) | `xav_automation.py` (`SVT-AV1` via `xav`) |
|---|---:|---:|---:|
| **Output resolution** | `1440×1080` | `1440×1080` | `1444×1080` |
| **Total MKV size** | **6.07 MB** (`6,072,321 B`) | `6.32 MB` (`6,320,226 B`) | `6.36 MB` (`6,361,644 B`) |
| **Video stream size** | **5.31 MB** (`5,314,744 B`) | `5.56 MB` (`5,562,680 B`) | `5.60 MB` (`5,600,511 B`) |
| **Video bitrate** | **796.4 kbps** *(−4.5% vs svt)* | `833.6 kbps` | `839.2 kbps` |
| **Video encode phase** | `261.1s` (`4.90 fps`, 2-pass) | `67.9s` (`18.85 fps`, 1-pass) | **61.0s** (**20.65 fps**) |
| **Relative encode speed** | `1.00×` | `3.85×` | **4.21×** *(+ skips HandBrake prep)* |
| **SSIMULACRA2 mean** *(↑)* | **78.96** | `76.76` *(−2.20)* | `76.56` *(−2.40)* |
| **SSIMULACRA2 median** *(↑)* | **82.57** | `81.79` *(−0.78)* | `81.82` *(−0.75)* |
| **SSIMULACRA2 p05** *(↑, worst 5%)* | **62.75** | `55.96` *(−6.79)* | `54.59` *(−8.16)* |
| **SSIMULACRA2 min** *(↑, worst frame)* | **47.38** | `37.36` *(−10.02)* | `31.93` *(−15.45)* |
| **CVVDP (JOD)** *(↑, spatio-temporal)* | **9.574** *(mean `9.463`)* | `9.458` *(mean `9.315`)* | `9.447` *(mean `9.302`)* |
| **Butteraugli 3-norm** *(↓)* | **0.974** *(p95 `1.604`)* | `1.127` *(p95 `2.008`)* | `1.136` *(p95 `2.054`)* |
| **Butteraugli Inf-norm** *(↓, peak)* | `5.321` *(p95 `9.213`)* | **4.868** *(p95 `7.680`)* | `4.908` *(p95 `7.737`)* |

*Note on `xav` native `1444×1080` scores:* SSIMULACRA2 `76.69` mean / `82.02` median / `54.85` p05 / `32.20` min; CVVDP `9.444` (mean `9.296`); Butteraugli 3-norm `1.134` (p95 `2.050`); Butteraugli Inf-norm `4.885` (p95 `7.603`).

---

## 3. Segment Bitrate & Frame-by-Frame Analysis

### Bitrate Allocation Across the Clip

`aom-psy101` used less bitrate than both SVT runs in **every** section of the clip — not just in easy scenes:

| Segment | `aom-psy101` | `svt` (`av1an`) | `xav` (`svt`) | Notes |
|---|---:|---:|---:|---|
| **0–20s** *(high complexity)* | **1,399 kbps** | `1,443 kbps` | `1,456 kbps` | `aom` leads up to **+16.1 SSIMU2** despite lower bitrate |
| **20–30s** *(medium/clean)* | **606 kbps** | `646 kbps` | `651 kbps` | `svt`/`xav` edge ahead by 3–5 SSIMU2 on `22–25s` |
| **30–53s** *(calm/low motion)* | **369 kbps** | `399 kbps` | `399 kbps` | Quality nearly tied (`~84–88` SSIMU2) |
| **Peak 1-second bitrate** | **2,871 kbps** | `3,068 kbps` | `3,434 kbps` | Tighter bitrate peaks on `aom` 2-pass |

### Win Rates & Notable Nuances

- **Frame-level win rate (SSIMULACRA2):** `aom` beat `svt` on **932 / 1,280 frames (72.8%)** and beat `xav` on **911 / 1,280 frames (71.2%)**. Between the two SVT pipelines, `svt` and `xav` were virtually tied (`svt` won **49.2%** of frames).
- **Hard-scene consistency:** The biggest gap happened in the complex `0–20s` opening (`19.02s` frame 456: `aom 53.96` vs `svt 37.84` vs `xav 32.43`; `12.80s` frame 307: `aom 58.54` vs `svt 42.48` vs `xav 41.97`). `aom`'s two-pass lookahead + `tune=ssim` / `tune-content=psy` preserved detail without starving hard chunks.
- **Auto film-grain synthesis caveat:** Bitstream header inspection (`ffmpeg -bsf:v trace_headers`) confirms `aom.mkv` has `apply_grain=0` (grain synthesis disabled by default), while both `svt.mkv` and `xav.mkv` triggered `--film-grain -1` (`apply_grain=1` on `77/100` sampled frames). Because synthesized grain uses a random noise phase, pixel-aligned SSIMULACRA2 penalizes FGS somewhat more than human eyes perceive. Even with that caveat, `aom` still leads clearly on spatio-temporal **CVVDP** (`+0.116` to `+0.127` JOD) and **Butteraugli 3-norm** (`−13.6%` mean / `−20.1%` p95 error), and +14 to +16 pt gaps on the hardest frames go well beyond FGS phase noise alone.
- **Peak single-pixel error (Butteraugli Inf-norm):** Both SVT runs scored slightly better than `aom` on Butteraugli Inf-norm (`4.87` / `4.91` vs `5.32`), and beat `aom` by 3–5 SSIMULACRA2 points during the cleaner `22–25s` section.

---

## 4. Takeaways

1. **Maximum quality per byte (`aom_opus_encoder.py`):** Reworked `aom-psy101` defaults delivered **4.5–5.1% smaller video** *and* higher perceptual quality (SSIMULACRA2 `+2.2` mean / `+6.8` p05, CVVDP `+0.12` JOD, Butteraugli 3-norm `−13.6%`) than default CRF 30 `SVT-AV1-Essential`, at **~3.9×–4.2× longer** encode time. Best fit for archival / small-file targets where runtime is secondary.
2. **Best speed/efficiency balance (`xav_automation.py`):** Matches `svt_opus_encoder.py` in perceptual quality while running **~10% faster** during encoding and avoiding the HandBrake all-intra intermediate on CFR sources (`1m 06s` total end-to-end wall time including audio + mux). Best fit for daily batch queues.
3. **Flexible `av1an` SVT path (`svt_opus_encoder.py`):** Virtually identical quality to `xav_automation.py` while offering VapourSynth filtering (`--autocrop`, custom filters) and `av1an`'s chunk/resume ecosystem.
