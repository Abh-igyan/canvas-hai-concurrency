# Semantic Staleness 30-Board Pilot (Per-Board N=30: 15 Meaning-Changing, 15 Harmless)

> Scored initially against scenario design intent; clean blind packet exported to `outputs/blind_annotation_packet.csv` / `.md` for 2 human raters.

| Policy | Missed Breaks (`n=15`) | False Aborts (`n=15`) | Replans Avoided | Check Latency (ms) | Check Tokens (In + Out) | Amortized Latency (ms) | Amortized Tokens |
|---|---:|---:|---:|---:|---:|---:|---:|
| Field + Rules (<0.1ms) | 100.0% (15/15) | 0.0% (0/15) | 100.0% | 0.5 | 0 (0+0) | 0.5 | 0 |
| Short Diff-Verifier (gemini-3.5-flash-lite) | 0.0% (0/15) | 0.0% (0/15) | 48.3% | 4652.8 | 325 (289+37) | 6908.1 | 781 |
| Small Diff-Verifier (gemini-3.1-flash-lite) | 0.0% (0/15) | 0.0% (0/15) | 51.7% | 1172.6 | 327 (288+39) | 3277.5 | 752 |
| Always-Replan (gemini-3.5-flash-lite, full board) | 0.0% (baseline) | 0.0% (baseline) | 0.0% | 4360.1 | 881 (717+163) | 4360.1 | 881 |

## Per-Policy Failure Inspection
- **Field + Rules (<0.1ms):** missed=[5, 6, 7, 8, 9, 15, 16, 17, 18, 19, 25, 26, 27, 28, 29], false_aborts=[], api_errors=0
- **Short Diff-Verifier (gemini-3.5-flash-lite):** missed=[], false_aborts=[], api_errors=1
- **Small Diff-Verifier (gemini-3.1-flash-lite):** missed=[], false_aborts=[], api_errors=1