# Design Notes: Conservative Semantic Cascade for Concurrent Human–Agent Canvases

**Status:** Working pilot architecture (human labels pending). Earlier read-tracked/fixed-hop deterministic designs were deprecated after self-auditing; see Section 2 of [paper/manuscript.md](paper/manuscript.md) (*What We Got Wrong*).

> **Naming note:** The repository is `canvas-hai-concurrency`; the Python package under `src/` remains `predicanvas` (the initial prototype package name).

## 1. Problem Framing

When a human keeps editing a shared 2D canvas during multi-second LLM planning, geometric/structural checks (`LOCK_REGION`, `MAX_CARDS`, `NO_OVERLAP`, and per-field coordinate versions) are necessary to prevent spatial collisions and dangling references, but cannot evaluate whether concurrent *text* or *role/urgency-color* changes invalidate the user's task intent.

The 15 core semantic-break scenarios in `benchmarks/semantic_benchmark_v2.py` were **constructed by design** to be invisible to structural rules—serving as an **existence proof** of that blind spot rather than an estimate of real-world miss frequency.

## 2. Positioning Relative to Related Work

*(Descriptions summarize what each paper targets; we did not benchmark or empirically test these external systems.)*

- **CLEO** (`arXiv:2603.02050v5`, Son et al.): Studies concurrent human–agent Figma editing (33.73% concurrent turns) with LLM reflection to adapt plans. Our pilot targets a narrower cost question: whether an $O(1)$ diff-only verifier plus deterministic pre-filter can cheaply gate replanning at scale.
- **TMerge** (`arXiv:2612.14219v1`, Zhang & Huang): Targets serializable execution across concurrent agents via replay validation of serialized tool inputs. Our pilot focuses on shared 2D semantic canvases with prose labels and spatial rule zones; we did not evaluate TMerge on canvas edits.
- **ZORO** (`arXiv:2604.15625v3`, Ma, Wang, Kung, Chilton): Introduces active controls (`Enrich–Enforce–Evolve`) for rule following in coding workflows. We focus on asynchronous 2D canvas commit gating rather than coding-agent process controls.
- **DoubleAgents** (`arXiv:2509.12626v4`, Long et al.) & **Rewriting Video** (`arXiv:2601.08565v2`, Wang et al.): Explore alignment artifacts and multimodal authoring interfaces. Our work shares the goal of legible human–agent control around edits.
- **TickingCollabBench** (`arXiv:2606.15684v1`, Yi et al.): Evaluates time-sensitive multi-agent collaboration in Minecraft (Table 4, centralized GPT-5.1: *Prepare for a crisis* `0.42 → 0.15`, *Mine vanishing blocks* `0.62 → 0.05` from sync to async). Motivates studying latency sensitivity in asynchronous human–agent workspaces.
- **HAFS** (`arXiv:2607.22854v2`, Lee et al.): Targets coordinated networking for on-device agent-augmented real-time communication. Motivates keeping verification lightweight under live latency constraints.
- **JarvisHub** (`arXiv:2607.23588v1`, Lin et al.), **ACE** (`arXiv:2608.24103v1`, Jang et al.), & **VoCa** (`arXiv:2610.04706v1`, Ge et al.): Explore canvas-native multimodal orchestration, slide scene-graph editing, and speech–canvas interaction. We did not evaluate them under concurrent human edits.

## 3. Architecture (`Conservative Semantic Cascade`)

1. **Interactive Prototype (`src/predicanvas/server.py`):** FastAPI + SVG shared canvas implementing typed rule zones (`LOCK_REGION`, `MAX_CARDS`, `NO_OVERLAP`, `PRESERVE_EDGES`), full-box containment (`BBox.contains_box`), zero eviction, and non-blocking ghost preview escalation (`Expand Zone Limit (+N) & Apply` / `Discard Ghost`).
2. **Stage 1 — Deterministic Pre-Filter (`<0.1 ms`, `0` tokens):** Runs structural/field/rule checks (`_field_and_rules_allows`). Any violation routes straight to `HARD_BREAK_REPLAN`. Pure `recolor_node` edits receive `SAFE_SKIP` only when the task prompt contains none of `{urgent, p0, critical, status, color, red, green, blocked}`.
3. **Stage 2 — Small Diff-Verifier (`O(1)` prompt size):** Sends only `TASK`, concise `AGENT_PLAN`, and neutral `HUMAN_DIFF` to `gemini-3.1-flash-lite` (`maxOutputTokens=256`, `thinkingBudget=0`), returning JSON `{"still_valid": true|false, "reason": "..."}`. Prompt size does not grow with total canvas node count $N$.
4. **Stage 3 — Selective Replan (`O(N)` prompt size):** Re-runs the full-board planner (`gemini-3.5-flash-lite`, `maxOutputTokens=768`) only when Stage 1 signals a hard break or Stage 2 returns `still_valid: false`.

## 4. Open Empirical Questions

- **Human validation:** Dual-rater blind labels and Cohen's $\kappa$ across the 40 scenarios (conducted privately outside this public repo to prevent spoilers; see `README.md`).
- **Real base rate ($p_{\text{stale}}$):** Measuring how often concurrent edits actually invalidate cached plans in real collaborative canvas sessions.
- **Cross-model robustness:** Replicating beyond a single model family (Gemini Flash Lite).
