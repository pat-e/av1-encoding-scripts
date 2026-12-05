# Real-World Production Benchmarks (`xav_automation.py`)

Measured end-to-end production numbers compiled from real [`xav_automation.py`](../xav_automation.py) batch logs on the Hetzner AX102, complementing the controlled clip benchmarks in [`benchmark.md`](benchmark.md).

All source titles, release names, and file paths are anonymized. This document is designed to be expanded as more encodes accumulate under the newer resolution-aware settings (`3622973`+).

---

## 1. Environment & Dataset Hygiene

- **CPU:** AMD Ryzen 9 7950X3D (16 cores / 32 threads), pinned with `taskset -c 0-29` (30 allowed CPUs, last 2 reserved)
- **Encoder stack:** `xav` + `SVT-AV1-Essential` (`--tune 2 --crf 30`)
- **Log window:** 2026-11-20 through 2026-12-05 (**568 logs** total: `526` pre-change / `old_version`, `42` post-change)
- **Metric note:** Logs record **total end-to-end wall time** per file (remux prep + `xav` video encode + audio processing/remux + `mkvmerge` assembly + font cleanup). Effective FPS is derived from exact audio/stream duration assuming 23.976 fps (`media_duration_s × 23.976 / total_runtime_s`) on clean, non-HandBrake runs.

### Dataset Breakdown

| Config | Resolution | Status | Logs | Notes |
|---|---|---|---:|---|
| `--preset 1 --lp 2 -w 15 -b 1` | ≤1080p | Clean full runs | **511** | Old default (`510` remux prep, `1` HandBrake VFR prep) |
| `--preset 1 --lp 2 -w 15 -b 4` | ≤1080p | Clean full runs | **41** | New default (`3622973`+) |
| `--preset 1 --lp 1 -w 30 -b 1` | ≤1080p | Clean full runs | **6** | Nov 23 `--lp 1` test (`162258b`) |
| `--preset 1 --lp 2 -w 10 -b 4` | ≤1080p | Clean full runs | **3** | Dec 3 intermediate `allowed//3` commit (`2fb3a66`) |
| `--preset 2 --lp 4 -w 6 -b 3` | 4K (2160p) | *Excluded (resumed)* | *1* | Resumed mid-encode (`Reusing existing intermediate`); see §5 |
| Various ≤1080p | ≤1080p | *Excluded* | *6* | `5` resumed partial runs + `1` aborted run (`22.9m`, exited before mux) |

**Clean full 1080p dataset:** **561 logs** (`332` of the `-w 15 --lp 2` runs have exact media durations logged from audio processing).

---

## 2. 1080p Old (`-b 1`) vs. New (`-b 4`) Same-Series Comparison

Because `xav_automation.py` already defaulted to `--preset 1 --lp 2 -w 15` at 1080p prior to `2fb3a66`, the **only** `xav` parameter change between old and new 1080p defaults is **`-b 1` → `-b 4`** (alongside the Dec 2 switch from temp-FLAC audio extraction to direct piped `ffmpeg → opusenc` streaming on files that re-encode audio).

All 6 controlled pairs below match the **same series, same release source, same 8-bit `yuv420p` format, and no HandBrake prep**:

| Anonymized Series | Audio Path (Old → New) | Old `-b 1` Median *(n)* | New `-b 4` *(n)* | Runtime Delta |
|---|---|---:|---:|---:|
| **Anime D** (WEB-DL) | AAC remux → AAC remux | 24.06m *(2)* | 20.90m *(1)* | −13.1% |
| **Anime E** (WEB-DL) | AAC remux → AAC remux | 30.13m *(8)* | 30.93m *(1)* | +2.7% |
| **Anime F** (WEB-DL) | AAC remux → AAC remux | 24.79m *(2)* | 24.20m *(1)* | −2.4% |
| **Anime A** (WEB-DL, 24.9m) | Temp FLAC → Streaming Opus | 26.78m *(2)* | 27.63m *(1)* | +3.2% |
| **Anime B** (WEB-DL, 23.7m) | Temp FLAC → Streaming Opus | 23.77m *(2)* | 21.30m *(1)* | −10.4% |
| **Anime C** (WEB-DL, 23.7m) | Temp FLAC → Streaming Opus | 25.75m *(5)* | 22.55m *(1)* | −12.4% |

- **Pure-video subset (`Anime D–F`, AAC remux on both sides):** median **−2.4%** (mean **−4.3%**), ranging from `−13.1%` to `+2.7%`.
- **Audio-reencoded subset (`Anime A–C`):** median **−10.4%** (mean **−6.6%**). Replacing temp-FLAC with direct streaming (`~55.9×` realtime median on Pass 2, `n=79` tracks) trims ~15–25s per track (~1–1.5% of total runtime); the remaining spread sits within normal ±10–15% episode-to-episode scene complexity variance.
- **Verdict:** Consistent with the synthetic clip benchmark in [`benchmark.md`](benchmark.md) (`71.81s` at `-b 1` vs. `71.79s` at `-b 4`), moving to `-b 4` at 1080p is **speed-neutral** on average — it acts as a low-overhead buffer against multi-worker chunk-finish bursts rather than a raw throughput multiplier. More `new` episodes per series will narrow the confidence interval in the next update.

### Excluded Confounded Pair (Why Source Matching Matters)

One 12-episode anime series (**Anime G**, `S01E01–E12`) appeared in both folders and initially looked **−9.9% faster** (`32.79m` → `29.54m` mean across `E02–E12`, every episode 7.5–12.6% faster). Inspecting the logs showed it was **not** an apples-to-apples test:

- **Old logs:** 8-bit `yuv420p` Blu-ray release with FLAC audio re-encoded via 2-pass loudnorm + Opus (~1.1–1.2 min/ep of audio work, plus VFR HandBrake prep on `E01`).
- **New logs:** Different 10-bit `yuv420p10le` release with untouched AAC remuxing (~0s audio work, CFR remux on all 12 episodes).

It is therefore excluded from the `-b 1` vs. `-b 4` comparison.

---

## 3. Production Verification of `--lp` and Worker Scaling

Logs captured during the earlier Nov 23 and Dec 3 configuration experiments corroborate [`benchmark.md`](benchmark.md) in real production workloads:

### `--lp 2 -w 15` vs. `--lp 1 -w 30` (both `--preset 1 -b 1`)

| Matched Workload | `--lp 1 -w 30` *(n)* | `--lp 2 -w 15` *(n)* | Result |
|---|---:|---:|---|
| **Drama A** (exact same 42m episode) | 60.37m / 0.696× *(1)* | 59.91m / 0.709× *(2)* | **`--lp 2 -w 15` ~1.8% faster**, half the workers/RAM |
| **Anime H** (neighboring 24m episodes) | 24.43m / 0.979× *(4)* | 23.78m / 1.006× *(17)* | **`--lp 2 -w 15` ~2.7% faster** (IQR `22.1–25.1` vs `23.1–24.2` fps) |
| **Anime I** (same CR WEB-DL series) | 23.05m *(1)* | 20.02m *(1)* | **`--lp 2 -w 15` ~13.1% faster** *(small n)* |

### Intermediate `-w 10 --lp 2 -b 4` (`2fb3a66`) vs. `-w 15 --lp 2 -b 1`

Only 3 runs completed before `3622973` restored `-w 15`: one matched anime slowed by `+43.5%` (`26.00m → 37.30m`), while two others finished at `−4.7%` and `−1.4%`. The sample is too small to isolate exact magnitude on its own, though it aligns with the synthetic `-w 10` under-saturation finding (~8% throughput loss / ~20% idle CPU).

---

## 4. Real-World 1080p `--preset 1` Production Throughput

Combined clean, non-HandBrake `--preset 1 --lp 2 -w 15` runs (`-b 1` and `-b 4` pooled) with exact media durations on 30 threads of the 7950X3D:

| Content Category | Sample Size | Median Speed | Median Eff. FPS *(23.976)* | IQR (25th–75th pct) | Min–Max FPS |
|---|---:|---:|---:|---:|---:|
| **Anime / Short TV** *(~20–28m)* | 236 | **1.03×** | **24.64 fps** | 21.9–29.2 fps *(0.91–1.22×)* | 14.7–38.2 fps |
| **Live-Action TV** *(~40–54m)* | 31 | **0.69×** | **16.65 fps** | 15.0–17.5 fps *(0.63–0.73×)* | 11.0–25.3 fps |
| **Feature Films / Specials** *(≥75m)* | 27 | **0.66×** | **15.73 fps** | 13.9–18.0 fps *(0.58–0.75×)* | 11.3–25.7 fps |

### Takeaways

- **Synthetic benchmark matches production anime:** Real-world 1080p anime median throughput (**24.64 fps**, end-to-end including audio & mux) tracks the synthetic anime-cut benchmark in [`benchmark.md`](benchmark.md) (**25.04 fps**) within ~1.6%.
- **Live-action grain & texture cost ~32–36% speed:** At `--preset 1 --tune 2 --crf 30`, live-action TV averages ~16.7 fps (~60–65 min for a 42-min episode) and 1080p Blu-ray films average ~15.7 fps (~2.5–3.2 hrs for a 2-hr film; heavily grained 1980s/90s film remuxes drop to ~11.3–13.5 fps, while cleaner modern digital transfers reach ~18–20 fps).

---

## 5. 4K Status & Next Update Checklist

- **Current 4K sample count:** **0 clean full runs** (`0` in `old_version/`, `1` in the new batch).
  - The single 4K (`2160p`, `yuv420p10le`, `--preset 2 --lp 4 -w 6 -b 3`) log in the 2026-12-05 batch was a **resumed partial run** (`Reusing existing intermediate (resume)`, total logged runtime `1:27:38` for a 140-min film including ~10 min of 2× 7.1 TrueHD→Opus streaming audio — indicating only the final ~20–25% of chunks ran in that session).
- **Planned additions for the next log drop:**
  1. Larger post-`3622973` sample of same-series 1080p encodes (`-b 4` + streaming audio) to tighten the old-vs-new delta beyond `n=1` per series.
  2. Multiple **clean, non-resumed** 4K HDR/SDR logs (`--preset 2 --lp 4 -w 6 -b 3`, no `Reusing existing intermediate/xav`) to establish real-world 4K throughput and runtime distributions.
