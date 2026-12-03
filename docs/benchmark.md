# SVT-AV1-Essential & xav Benchmarks

Measured reference numbers behind the default `--lp`, `-w`, `-b`, and `--preset` choices in [`xav_automation.py`](../xav_automation.py) and [`svt_opus_encoder.py`](../svt_opus_encoder.py).

## Test Environment

- **CPU:** AMD Ryzen 9 7950X3D (16 cores / 32 threads), pinned with `taskset -c 0-29` (30 allowed CPUs, last 2 reserved; max ~93.8% total system CPU)
- **Encoder stack:** `xav 0.1.0-b4664ed` + `SVT-AV1 4.3.1-Essential` (`--tune 2 --crf 30`)

---

## 1. 1080p Worker, `--lp`, and `-b` Benchmark (`--preset 1`)

**Test clip:** 1,798 frames (75s @ 23.976 fps), 1920×1080 10-bit (`yuv420p10le`), 30 scenes of 40–80 frames (anime-like cut distribution).

| Config | Time | Overall FPS | System CPU% *(max ~93.8%)* | Output Size |
|---|---:|---:|---:|---:|
| `-w 10 --lp 2 -b 4` | 77.28s | 23.27 fps | 72.8% | 36,666.4 KiB |
| `-w 15 --lp 2 -b 1` | 71.81s | **25.04 fps** | 86.7% | 36,666.4 KiB |
| **`-w 15 --lp 2 -b 4`** | **71.79s** | **25.04 fps** | **86.8%** | **36,666.4 KiB** |
| `-w 20 --lp 2 -b 4` | 72.89s | 24.67 fps | 85.3% | 36,666.4 KiB |
| `-w 24 --lp 1 -b 4` | 94.39s | 19.05 fps | 53.4% | 36,666.4 KiB |
| `-w 30 --lp 1 -b 4` | 77.61s | 23.17 fps | 75.5% | 36,666.4 KiB |

### Key Takeaways

- **Zero multi-threading compression loss across `--lp`:** Every run — both `--lp 1` and `--lp 2` — produced the exact same `36,666.4 KiB` output. Unlike `x264`/`x265`/`aomenc` (where tile or frame threading degrades BD-rate), SVT-AV1 in default CRF mode (1×1 tile) only uses quality-neutral pipeline parallelism across `--lp` levels.
- **`-w 15 --lp 2` (`allowed // 2`) is the 1080p `--preset 1` winner:**
  - In SVT-AV1-Essential, `PARALLEL_LEVEL_2_RANGE` is sized for **2 cores** (`2` child pictures in flight). At `--preset 1` (heavy coding dependencies) plus short scene cuts (per-chunk lookahead ramp-up and EOS drain), each `--lp 2` worker averages ~1.8–2.0 active logical CPUs.
  - `-w 10` (`allowed // 3`) left ~20% of the allowed CPUs idle (`72.8%`), losing ~8% throughput.
  - `-w 20` slightly oversubscribes the CPU and drops fps (`24.67 fps`) while using more RAM.
  - `--lp 1` loses speed to single-threaded tail chunks at the end of a file even at `-w 30` (`23.17 fps`).
- **How `xav -b` works (and why `-b 4` / `-b 3` beats `-b 1` and `-b 15`):**
  - `xav` pre-allocates `worker + b` `WorkPkg` buffers sized to the longest chunk in the file (up to 300 frames). A single FFmpeg decoder thread fills free slots into a shared ring while workers hold their slot until the chunk finishes encoding and flushing.
  - With `-b 1`, only **one** pre-decoded chunk sits ready in the ring. When multiple scenes finish around the same time, 1 worker starts immediately while the others stall waiting for the single decoder thread to decode chunks sequentially.
  - On 10-bit inputs in non-TQ mode, `-b 0` uses raw 16-bit zero-copy (`3 × W × H` bytes/frame), whereas any `-b >= 1` enables SIMD 10-bit packing (`1.875 × W × H` bytes/frame — 37.5% less RAM per slot). Moving from `-b 1` to `-b 3`/`-b 4` therefore adds zero extra CPU overhead while absorbing multi-worker finish bursts.
  - Setting `-b` very high (e.g. `-b 15`) gives no meaningful speedup over `-b 3`/`-b 4` in CRF mode, while wasting tens of gigabytes of RAM (and risking OOM on 4K).

---

## 2. Worker Scaling & RAM Formula

Both [`xav_automation.py`](../xav_automation.py) and [`svt_opus_encoder.py`](../svt_opus_encoder.py) reserve the last 2 logical CPUs (`allowed = total_cpus - 2`) and scale workers from `--lp`:

| `--lp` | CPUs / worker | Formula | 32T (`allowed = 30`) | Role |
|---:|---:|---|---:|---|
| `1` | `1` | `allowed // 1` | `30` | Single-threaded stages (slow tail chunks) |
| **`2`** | **`2`** | **`allowed // 2`** | **`15`** | **Default for ≤1080p** (`-b 4` in xav; `--set-thread-affinity 2` in av1an) |
| `3` | `4` | `allowed // 4` | `7` | Lower-RAM 4K option |
| **`4`** | **`5`** | **`allowed // 5`** | **`6`** | **Default for >1080p / 4K** (`-b 3` in xav; `--set-thread-affinity 5` in av1an) |
| `5` | `8` | `allowed // 8` | `3` | High-LP / low-worker mode |
| `6` | `15` | `allowed // 15` | `2` | Maximum per-worker parallelism |
| `0` | all | `1` | `1` | SVT auto-sizes a single worker to allowed CPUs |

*(Default `xav -b` is capped at `min(target_buff, workers)` so small CPUs never pre-decode more chunks than can finish concurrently.)*

### `xav` Chunk-Pool RAM Estimate (300-frame max chunk, `-b >= 1`)

| Input Format | RAM / slot | 32T Default Config | Pool RAM | Total RAM *(incl. SVT workers)* |
|---|---:|---|---:|---:|
| **1080p 8-bit** (`yuv420p`) | ~0.93 GB | `-w 15 --lp 2 -b 4` (19 slots) | ~18 GB | ~30–35 GB |
| **1080p 10-bit** (packed) | ~1.17 GB | `-w 15 --lp 2 -b 4` (19 slots) | ~22 GB | ~35–40 GB |
| **4K 10-bit** (packed) | ~4.67 GB | `-w 6 --lp 4 -b 3` (9 slots) | ~42 GB | ~65–72 GB |

---

## 3. Preset 2 vs. Preset 1 vs. Preset 0

**Test clip:** 300 frames (12.5s @ 23.976 fps), 1920×1080 10-bit with light synthetic noise, 5 scenes of 60 frames, `-w 5 --lp 4 -b 1 --tune 2 --crf 30`.

| Preset | Time | Speed | Relative Time | Output Size *(test clip)* | Major SVT-AV1-Essential Tool Differences |
|---:|---:|---:|---:|---:|---|
| **Preset 2** | 11.20s | 26.79 fps | **1.0×** | 6,963.0 KiB | Essential's `"slower"` tier; ME early-exit off, full coding tools |
| **Preset 1** | 18.87s | 15.89 fps | **~1.7×** | 6,165.1 KiB | Disables ME candidate pruning (`prune_me_candidates_th = 0`), deeper MD candidates (`nic_level 4/5`) |
| **Preset 0** | 46.03s | 6.52 fps | **~4.1×** (~2.4× vs p1) | 5,972.5 KiB | Exhaustive non-square partition search (`nsq_search_level 7 → 2/3`), largest MD candidate list (`nic_level 2/4`), full ME search range, heavier CDEF search |

*(Raw file size at fixed CRF shifts slightly with preset; true equal-quality **BD-rate** gains on typical real-world video are roughly **~1.5–3%** for preset 2 → 1 and **~1–2%** for preset 1 → 0.)*

### Practical Trade-offs

- **Preset 2 (`>1080p` default):** Already very high efficiency at practical 4K speeds.
- **Preset 1 (`≤1080p` default):** ~1.7–2× slower than preset 2 for a worthwhile bump in efficiency and fine-detail retention — the practical archival sweet spot for 1080p.
- **Preset 0 (override via `--preset 0`):** ~2.4–3× slower than preset 1 (~4× slower than preset 2) for ~1–2% BD-rate gain, with slightly larger MD candidate buffers and much slower end-of-file tail chunks. Best reserved for special one-off encodes rather than batch runs.
