# Small Semantic Diff Verification for Concurrent Human–Agent Canvas Collaboration

> **Status: pilot, human labels pending.** All scenario counts below come from **developer-authored cases** and a **single model family** (Google Gemini Flash Lite); do not read them as human-validated benchmarks or general model-accuracy claims.

> **Repository vs. package name:** The GitHub repository is `canvas-hai-concurrency`, while the Python package inside `src/` is named `predicanvas` (the initial prototype package name).

When users and AI agents edit a shared 2D canvas asynchronously, structural optimistic concurrency (`Field-Versions + Spatial Rules`: `LOCK_REGION`, `MAX_CARDS`, `NO_OVERLAP`) prevents geometric collisions and dangling links, but cannot judge whether concurrent *prose*, *role*, or *urgency-color* edits invalidate the user's task intent.

This repository contains:
1. An interactive **FastAPI + SVG collaborative workspace** (`src/predicanvas/`) enforcing zero-eviction spatial containment and rule-preserving ghost escalation.
2. Live **Google Gemini API benchmark scripts** (`benchmarks/semantic_benchmark_v2.py`) evaluating a **Conservative Semantic Cascade** (`Structural/Rule Pre-Filter -> Small Diff-Verifier -> Selective Replan`), diff-only and geometry-aware `Diff-or-Patch` baselines, and a **9–100 node** scaling sweep.
3. A Cohen's $\kappa$ scorer (`benchmarks/score_human_labels.py`) for our upcoming dual-rater blind annotation pass. *(The blind packet itself is **withheld from the public repo** until labeling finishes because `benchmarks/semantic_benchmark_v2.py` and the saved JSONs contain the scenarios and design-intent labels; raters receive an isolated private copy without `blind_answer_key_PRIVATE.csv`.)*
4. The **Pilot Technical Report** ([paper/manuscript.md](paper/manuscript.md), [paper/main.tex](paper/main.tex)), updated architecture notes ([DESIGN.md](DESIGN.md)), and a links-only literature index ([RESEARCH_PACKET.md](RESEARCH_PACKET.md)).

---

## Key Pilot Findings (Developer-Authored Scenarios, Gemini Family Only)

- **Constructed existence proof of structural blind spots (`15/15` missed by design):** The 15 core semantic-break scenarios were deliberately authored so that no card moves, overlaps, or breaks capacity—proving structural OCC (`Field+Rules`) *can* miss intent-breaking edits, **not** measuring a real-world miss rate.
- **Conservative Cascade (`PreFilter -> Small Diff-Verifier -> Replan`):** Across 30 Core + 10 Ambiguous boards (`gemini-3.5-flash-lite` planner, `gemini-3.1-flash-lite` checker):
  - `120/120` clean JSON parses (`0` clipped outputs at `maxOutputTokens=256`).
  - `0/40` within-run verifier flips observed across 3 repeats (**one-sided 95% UB $\le 7.2\%$**; **two-sided 95% exact UB $\le 8.8\%$**). *Awkward cross-run flip:* Ambiguous `Board 34` (*5% canary shadow traffic*) flipped between preflight `--smoke` (`[True, True]`) and `--run-main` (`[False, False, False]`).
  - Against author design intent on Core 30: observed `0/15` missed breaks (**one-sided 95% UB $\le 18.1\%$**; **two-sided 95% exact UB $\le 21.8\%$**) and eliminated both verifier benign-recolor false aborts (`2/15 -> 0/15`) via `SAFE_SKIP` while routing red-urgency recolors (`Board 31`) to verification.
- **Fair `Diff-or-Patch` ablation:**
  - *Diff-Only (`379.2` tokens):* Lacked zone coordinates and produced `5/20` (`25.0%`, Wilson 95% CI `[11.2%, 46.9%]`) out-of-bounds (`outside_zone`) patches plus missed `Board 18`.
  - *+Local Zone Geometry (`703.9` tokens):* Cut spatial errors to `1/31` (`3.2%`, `[0.6%, 16.2%]`, `Board 7` zero-gap collision), **but** cost `2.29x` verifier tokens, still missed `Board 18`, and caused unnecessary rewrites on `9/15` (`60.0%`, `[35.7%, 80.2%]`) harmless edits.
- **Scale Crossover (`N = 9, 25, 50, 100` nodes):** Diff-Verifier cost stays flat ($O(1)$: `294 -> 295` tokens) while `Always-Replan` scales linearly ($O(N)$: `900 -> 6,014` tokens), placing the **cost-only** break-even threshold at **$p_{\text{stale}} < 95.1\%$** (`977 ms` vs. `1,651 ms` median at `N=100`, `1.7x`, with API p95 tail spikes noted). This measures relative cost, **not** verifier accuracy.

*(See [paper/manuscript.md](paper/manuscript.md) for confidence intervals, failure breakdowns, "What We Got Wrong" methodological dead ends, and full limitations.)*

---

## Quick Start

### 1. Run Unit & FastAPI Integration Tests (`11` tests)

**Linux / macOS (`bash` / `zsh`):**
```bash
PYTHONPATH=src .venv/bin/python -m pytest -v tests/test_predicanvas.py
```

**Windows (PowerShell):**
```powershell
$env:PYTHONPATH = "src"
.\.venv\Scripts\python.exe -m pytest -v tests/test_predicanvas.py
```

### 2. Launch the Live Interactive Canvas Prototype

**Linux / macOS (`bash` / `zsh`):**
```bash
PYTHONPATH=src .venv/bin/python -m uvicorn predicanvas.server:app --host 127.0.0.1 --port 8765
```

**Windows (PowerShell):**
```powershell
$env:PYTHONPATH = "src"
.\.venv\Scripts\python.exe -m uvicorn predicanvas.server:app --host 127.0.0.1 --port 8765
```

Open `http://127.0.0.1:8765/` in your browser.

### 3. Reproduce Live Gemini API Benchmarks & Plots
Requires `GEMINI_API_KEY` set in your environment or `~/.env`:

**Linux / macOS (`bash` / `zsh`):**
```bash
.venv/bin/python benchmarks/semantic_benchmark_v2.py --run-main
.venv/bin/python benchmarks/semantic_benchmark_v2.py --run-patch-geo
.venv/bin/python benchmarks/semantic_benchmark_v2.py --run-scale
.venv/bin/python scripts/plot_pilot_summary.py
```

**Windows (PowerShell):**
```powershell
.\.venv\Scripts\python.exe benchmarks/semantic_benchmark_v2.py --run-main
.\.venv\Scripts\python.exe benchmarks/semantic_benchmark_v2.py --run-patch-geo
.\.venv\Scripts\python.exe benchmarks/semantic_benchmark_v2.py --run-scale
.\.venv\Scripts\python.exe scripts/plot_pilot_summary.py
```

### 4. Private Blind Human Labeling & Scoring (Next Step)
Keep `outputs/blind_annotation_packet.md` / `.csv` and `outputs/blind_answer_key_PRIVATE.csv` **out of public git**. Send raters **only** the packet privately (do not point them at `semantic_benchmark_v2.py` or JSON outputs), complete your own ratings from a copy without `blind_answer_key_PRIVATE.csv`, adjudicate disagreements, and run:
```bash
# Linux / macOS
.venv/bin/python benchmarks/score_human_labels.py
# Windows PowerShell
.\.venv\Scripts\python.exe benchmarks/score_human_labels.py
```

---

## Repository Structure
- `src/predicanvas/` — Scene graph, spatial invariants (`LOCK_REGION`, `MAX_CARDS`, `NO_OVERLAP`), conservative containment, and FastAPI+SVG server
- `benchmarks/semantic_benchmark_v2.py` — 40-board semantic staleness suite, `Diff-or-Patch` (+geometry) ablations, 9–100 node scale sweep, and private blind packet exporter
- `benchmarks/score_human_labels.py` — Dual-rater Cohen's $\kappa$, adjudication checker, and $p_{\text{stale}}$ plotter
- `scripts/plot_pilot_summary.py` — Reproduces `outputs/figures/fig_pilot_baselines.png`
- `paper/` — Pilot Technical Report ([manuscript.md](paper/manuscript.md), [main.tex](paper/main.tex), [references.bib](paper/references.bib))
- `DESIGN.md` — Updated pilot architecture notes
- `RESEARCH_PACKET.md` — Links-only literature index (no third-party abstracts redistributed)
- `outputs/` — Saved benchmark JSONs and figures (`fig_pilot_baselines.png`, `fig_scale_crossover.png`, `ui_ghost_escalated_fixed.png`). *Note: `outputs/llm_stability_pilot.md` is explicitly marked **superseded**.*
- `LICENSE` — MIT License
