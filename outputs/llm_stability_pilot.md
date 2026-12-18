> **SUPERSEDED (Historical Artifact Only):** This earlier pilot report contains a mislabeled `Always-Replan` row (`56.7%` was Always-Replan's pass rate mistakenly placed in the `False Aborts %` column), and its structural-check comparisons do **not** reflect semantic staleness. Do not cite its availability framing or numbers. See [outputs/semantic_benchmark_v2_preview.md](semantic_benchmark_v2_preview.md) and [paper/manuscript.md](../paper/manuscript.md) for the current pilot evaluation.

# Real-LLM 30-Board Stability & Post-Edit Label Pilot (`gemini-3.5-flash-lite`)

- **API calls:** 180 real calls (`30 × 5` unchanged + `30` edited Always-Replan), `133529` total tokens (`10` unchanged HTTP/network errors, `4` replan network errors)
- **Unchanged Boards (`n=150`):** Parse & Task-Pass rate = **93.3%** overall (**100.0%** across 140 reachable responses; 0 JSON failures)
- **Stochastic Plan Variance (Unchanged Boards):** Identical 5/5 plans on only **8/30** boards; mean unique signatures = **2.47/5**; mean coordinate spread = **19.0 px**
- **Post-Edit Label Reliability:** Valid plans from the same board agreed **100% on post-edit `still_passes_task` on `30/30` (`100.0%`)** of boards (mixed boards: `[]`)

## Breakdown by Canvas Regime
| Regime | Unchanged Task Pass % | Unique Plans / 5 | Mean Coord Spread (px) | Post-Edit Label Agreement % |
|---|---:|---:|---:|---:|
| sorting | 100.0% | 2.00 | 28.0 | 100.0% |
| flowchart | 82.0% | 2.80 | 19.6 | 100.0% |
| expansion | 98.0% | 2.60 | 9.4 | 100.0% |

## Cheap Commit Checks vs. Always-Replan (`n=140` valid unchanged LLM plans)
| Check Policy | Replans Avoided % | Breaks Missed % (Count) | False Aborts % | Extra Latency (ms) | Avg Tokens Saved / Check |
|---|---:|---:|---:|---:|---:|
| Always-Replan (gemini-3.5-flash-lite) | 0.0% | 0.0% (0) | 56.7% (65.4% valid API) | 4244.4 | 0.0 |
| Version-Check OCC | 46.4% | 62.3% (38/61) | 65.8% (52/79) | <0.1 | 379.2 |
| Field-Versions + Post-Rules | 56.4% | 0.0% (0/61) | 0.0% (0/79) | <0.1 | 460.9 |
| LLM Declared-ReadSet + Rules | 50.7% | 0.0% (0/61) | 10.1% (8/79) | <0.1 | 414.2 |
| Task-Structure + Rules Check | 50.7% | 0.0% (0/61) | 10.1% (8/79) | <0.1 | 414.2 |