# Semantic Benchmark v2 Preview (40 Boards = 30 Core + 10 Ambiguous; Verifier x3)

- **Zero clipped verifier outputs:** `120/120` clean JSON parses
- **Verifier Flip Rate (3x repeats):** `0/30` flips on Core 30 boards; `0/10` flips on Ambiguous 10 boards
- **Latency (Median / p95 over N=120 verifier vs N=40 replan):**
  - Small Diff-Verifier (`gemini-3.1-flash-lite`): **976.2 ms** median / **7043.2 ms** p95 | **307.5 tokens**
  - Diff-or-Patch Baseline (`gemini-3.1-flash-lite`): **1004.8 ms** median / **6573.0 ms** p95 | **379.2 tokens** | breakdown={'valid': 20, 'patched_ok': 15, 'patched_bad': 5, 'cannot_patch': 0, 'error': 0}
  - Always-Replan (`gemini-3.5-flash-lite`): **1612.7 ms** median / **4866.1 ms** p95 | **839.6 tokens**
- **Conservative Pre-Filter Skips:** `4/40` boards (`10.0%`) safely skipped recolors on color-insensitive tasks (while routing Board 31 red urgency recolor to Verifier!)
- **Preliminary 30-Core Check (awaiting blind human labels for all 40):** Verifier missed=[], false_aborts=[0, 21]; Diff-or-Patch missed=[18], valid_patches=11, invalid_patches=3 ([6, 7, 9]), cannot_patch=0

## Analytical Cascade Curve Over Real-World Stale Rate p_stale (Baseline 9-node boards)
| p_stale | Always-Replan Tok | Cascade Tok (`prefilter -> verifier -> replan`) | Cascade Tok Saved % | Always-Replan Med ms | Cascade Med ms |
|---:|---:|---:|---:|---:|---:|
| 5% | 840 | 319 | 62.0% | 1613 | 959 |
| 10% | 840 | 361 | 57.0% | 1613 | 1040 |
| 20% | 840 | 445 | 47.0% | 1613 | 1201 |
| 30% | 840 | 529 | 37.0% | 1613 | 1362 |
| 50% | 840 | 697 | 17.0% | 1613 | 1685 |
| 70% | 840 | 864 | -3.0% | 1613 | 2007 |