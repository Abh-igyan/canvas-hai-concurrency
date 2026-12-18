# Small Semantic Diff Verification for Concurrent Human–Agent Canvas Collaboration

**Pilot Research Repository & Interactive Prototype (Pre-Human-Annotation Release)**

When users and AI agents collaborate asynchronously on a shared 2D canvas, structural optimistic concurrency (`Field-Versions + Spatial Rules`: `LOCK_REGION`, `MAX_CARDS`, `NO_OVERLAP`) prevents geometric collisions—yet silently misses semantic breaks where prose labels, card roles, or visual urgency signals change concurrently while nothing moves or overlaps.

This repository contains:
1. An interactive **FastAPI + SVG collaborative workspace** (`src/predicanvas/`) enforcing zero-eviction spatial containment and rule-preserving ghost escalation.
2. Live **Google Gemini API benchmark scripts** (`benchmarks/semantic_benchmark_v2.py`) evaluating a **Conservative Semantic Cascade** (`Structural/Rule Pre-Filter -> Small Diff-Verifier -> Selective Replan`), diff-only and geometry-aware `Diff-or-Patch` competitor baselines, and an **$O(1)$ vs. $O(N)$ (`9–100` node)** scaling sweep.
3. A **40-item shuffled Blind Human Annotation Packet** (`outputs/blind_annotation_packet.csv` / `.md`) and Cohen's $\kappa$ scorer (`benchmarks/score_human_labels.py`)—prepared for dual-rater validation (**human ratings pending**).
4. An updated **Pilot Technical Report** ([paper/manuscript.md](paper/manuscript.md) and [paper/main.tex](paper/main.tex)).

---

## Key Pilot Findings (Developer-Authored Scenarios, Gemini Family Only)

- **Structural OCC misses every core semantic break (`15/15`):** Checking per-field positions plus spatial invariants alone does not detect relabels into/out of task scope, sink role flips, new matching cards elsewhere, or semantic contradictions.
- **Conservative Cascade (`PreFilter -> Small Diff-Verifier -> Replan`):** Across 30 Core + 10 Ambiguous boards (`gemini-3.5-flash-lite` planner, `gemini-3.1-flash-lite` checker):
  - `120/120` clean JSON parses (`0` clipped outputs at `maxOutputTokens=256`).
  - `0/40` within-run verifier flips over 3 repeats (exact 95% upper bound $\le 7.2\%$). *Awkward cross-run observation:* Ambiguous `Board 34` flipped between preflight `--smoke` (`[True, True]`) and `--run-main` (`[False, False, False]`).
  - Against author design intent on Core 30: observed `0/15` missed breaks (95% UB $\le 18.1\%$) and eliminated both verifier benign-recolor false aborts (`2/15 -> 0/15`) via `SAFE_SKIP` while routing red-urgency recolors (`Board 31`) to verification.
- **Fair `Diff-or-Patch` ablation:**
  - *Diff-Only (`379.2` tokens):* Lacked zone coordinates and produced `5/20` (`25.0%`) out-of-bounds (`outside_zone`) patches plus missed `Board 18`.
  - *+Local Zone Geometry (`703.9` tokens):* Cut spatial errors to `1/31` (`3.2%`, `Board 7` zero-gap collision), **but** cost `2.29x` verifier tokens, still missed `Board 18`, and caused unnecessary rewrites on `9/15` (`60.0%`) harmless edits.
- **Scale Crossover (`N = 9, 25, 50, 100` nodes):** Diff-Verifier cost stays flat ($O(1)$: `294 -> 295` tokens) while `Always-Replan` scales linearly ($O(N)$: `900 -> 6,014` tokens), shifting pure cost break-even tolerance to **$p_{\text{stale}} < 95.1\%$** (`977 ms` vs. `1,651 ms` median at `N=100`, `1.7x`, with API p95 tail spikes noted).

*(See [paper/manuscript.md](paper/manuscript.md) for confidence intervals, failure breakdowns, "What We Got Wrong" methodological dead ends, and full limitations.)*

---

## Quick Start

### 1. Run Unit & FastAPI Integration Tests (`11` tests)
```powershell
$env:PYTHONPATH = "src"
.\.venv\Scripts\python.exe -m pytest -v tests/test_predicanvas.py
```

### 2. Launch the Live Interactive Canvas Prototype
```powershell
$env:PYTHONPATH = "src"
.\.venv\Scripts\python.exe -m uvicorn predicanvas.server:app --host 127.0.0.1 --port 8765
```
Open `http://127.0.0.1:8765/` in your browser.

### 3. Reproduce Live Gemini API Benchmarks & Plots
Requires `GEMINI_API_KEY` set in environment or `$HOME\.env`:
```powershell
.\.venv\Scripts\python.exe benchmarks/semantic_benchmark_v2.py --run-main
.\.venv\Scripts\python.exe benchmarks/semantic_benchmark_v2.py --run-patch-geo
.\.venv\Scripts\python.exe benchmarks/semantic_benchmark_v2.py --run-scale
.\.venv\Scripts\python.exe scripts/plot_pilot_summary.py
```

### 4. Collect & Score Blind Human Labels (Next Step)
Two independent raters read `outputs/blind_annotation_packet.md`, record `YES`/`NO` in `outputs/blind_annotation_packet.csv`, adjudicate any disagreements, and run:
```powershell
.\.venv\Scripts\python.exe benchmarks/score_human_labels.py
```

---

## Repository Structure
- `src/predicanvas/` — Scene graph, spatial invariants (`LOCK_REGION`, `MAX_CARDS`, `NO_OVERLAP`), conservative containment, and FastAPI+SVG server
- `benchmarks/semantic_benchmark_v2.py` — 40-board semantic staleness suite, `Diff-or-Patch` (+geometry) ablations, 9–100 node scale sweep, and blind packet exporter
- `benchmarks/score_human_labels.py` — Dual-rater Cohen's $\kappa$, adjudication checker, and $p_{\text{stale}}$ plotter
- `scripts/plot_pilot_summary.py` — Reproduces `outputs/figures/fig_pilot_baselines.png`
- `paper/` — Pilot Technical Report ([manuscript.md](paper/manuscript.md), [main.tex](paper/main.tex), [references.bib](paper/references.bib))
- `outputs/` — Saved benchmark JSONs, figures (`fig_pilot_baselines.png`, `fig_scale_crossover.png`, `ui_ghost_escalated_fixed.png`), and blind human annotation packet
