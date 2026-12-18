# When Structural Concurrency Fails: Small Semantic Diff Verification for Concurrent Human–Agent Canvas Collaboration

**Working Pilot Technical Report (Pre-Human-Annotation Release)**
*Evaluated with live Gemini API calls across developer-authored scenarios (single model family; blind dual-human annotation packet prepared, ratings pending).*

---

## Abstract

Shared 2D canvases increasingly host concurrent human–agent editing, where users modify text, add cards, and restyle items during multi-second agent planning. Structural optimistic concurrency (**Field-Versions + Spatial Rules**: `LOCK_REGION`, `MAX_CARDS`, `NO_OVERLAP`) prevents geometric collisions, yet misses semantic concurrent breaks where no card moves or overflows—such as relabeling a card into or out of task scope, flipping a target node's role, canceling an item, adding a matching card elsewhere on the board, or recoloring a card red to signal urgency.

We evaluate a lightweight **Conservative Semantic Cascade** (**Structural/Rule Pre-Filter $\rightarrow$ Small Diff-Verifier $\rightarrow$ Selective Replan**) using live Google Gemini calls (`gemini-3.5-flash-lite` planner; `gemini-3.1-flash-lite` checker) on **40 developer-authored boards** (30 core scenarios: 15 intended semantic breaks, 15 intended harmless edits; plus 10 deliberately ambiguous edits) and a **9–100 node scale sweep** (`4` trials per size). Key pilot observations (awaiting independent human labels):
- **Structural blind-spot existence proof (by design):** In our 15 core semantic-break scenarios (authored specifically to leave coordinates and capacity intact), `Field+Rules` missed **15/15**—an existence proof that structural rules can fail silently on prose/role edits, *not* a real-world miss rate.
- **Conservative Cascade behavior (preliminary, against design intent):** Observed **0/15** missed core breaks (exact **one-sided 95% UB $\le 18.1\%$**; **two-sided 95% UB $\le 21.8\%$**) and **0/15** false aborts (`≤18.1%` one-sided / `≤21.8%` two-sided), eliminating the **2/15** (`13.3%`, 95% Wilson CI `[3.7%, 37.9%]`) benign-recolor false aborts triggered by the verifier alone while routing a red-urgency recolor (`Board 31`) to verification.
- **Reliability & awkward cross-run flip:** Raising `maxOutputTokens=256` yielded **120/120** clean JSON parses (`0` clips) and **0/40** within-run flips across 3 repeats (**one-sided 95% UB $\le 7.2\%$**; **two-sided 95% UB $\le 8.8\%$**). However, ambiguous `Board 34` (*5% canary shadow traffic*) flipped verdict between separate API runs (`[True, True]` in `--smoke` vs. `[False, False, False]` in `--run-main`).
- **Fair competitor ablation (`Diff-or-Patch`):** A diff-only single-call patcher (`379.2` tokens) produced **5/20 (`25.0%`, CI `[11.2%, 46.9%]`)** out-of-bounds (`outside_zone`) patches because diff-only context withheld zone geometry. Giving it local zone geometry fixed `4/5` spatial violations (`1/31 = 3.2%`, `Board 7` overlap), **but** doubled token cost to **`703.9` tokens** (`2.29x` verifier cost), still missed `Board 18`, and caused unnecessary rewrites on **9/15 (`60.0%`, CI `[35.7%, 80.2%]`)** harmless edits.
- **$O(1)$ vs. $O(N)$ scaling crossover (cost only, not accuracy):** Verifier token cost stayed flat across canvas sizes (`294 → 292 → 289 → 295` tokens from `N=9` to `N=100`), while `Always-Replan` grew linearly (`900 → 1,779 → 3,186 → 6,014` tokens, `20.4x` at `N=100`), shifting break-even cost tolerance to **$p_{\text{stale}} < 95.1\%$** and delivering a **`1.7x`** median latency speedup at `N=100` (`977 ms` vs. `1,651 ms`), with notable API p95 tail spikes (`7.0s–14.6s`).

---

## 1. Introduction & Motivation

Live shared workspaces break chat's turn-taking assumptions. In **CLEO**, Figma designers edited concurrently with AI agents on **33.73% of agent turns** [son2026cleo], while asynchronous delay severely degrades dynamic collaborative performance (**TickingCollabBench** Table 4, centralized GPT-5.1: *Prepare for a crisis* drops `0.42 → 0.15` and *Mine vanishing blocks* drops `0.62 → 0.05` from sync to async [yi2026tickingcollab]; **HAFS** coordinates network traffic contention between concurrent human live-video and agent context flows in on-device agent-augmented RTC [lee2026hafs]).

Prior collaborative-agent designs target complementary layers of this problem (we did **not** benchmark or empirically evaluate these external systems): **JarvisHub** [lin2026jarvishub] provides a canvas-native creative harness, **TMerge** [zhang2026tmerge] focuses on serializable replay validation of serialized tool inputs across concurrent agents, and **ZORO** [ma2026zoro] introduces active controls (`Enrich–Enforce–Evolve`) for rule following in coding workflows. On semantic 2D canvases (diagramming [suh2023sensecape, jiang2023graphologue], UI/layout [shi2025brickify, wang2026compo, tseng2026onefigure], slide decks [jang2026ace], voice-canvas tools [ge2026voca]), an under-explored tension is **semantic divergence without structural collision**:
- A user changes `"Quarterly PDF Archive"` or `"User Auth DB (PII)"` to `"[DEPRECATED / NO PII] Anonymous Demo User"` while the agent wires PII services.
- A user drops a new card matching `"Billing: ..."` or changes a card's color to alert red (`#ef4444`) on a `P0 Security` board.
- Meanwhile, changing a card's wording slightly (`"Expired JWT accepted"` $\to$ `"Expired JWT token accepted"`) overlaps an agent target textually without invalidating its plan.

Code-based structural rules (`Field+Rules`: per-field geometry/version checks plus `LOCK_REGION`, `MAX_CARDS`, `NO_OVERLAP`) cannot decide whether edited prose or newly added labels change *intent satisfaction*. Conversely, calling the full multimodal/board planner (`Always-Replan`) on every concurrent edit scales linearly (`O(N)`) with canvas size. We test whether a tiny **$O(1)$ diff-only LLM verifier**, shielded by a **conservative deterministic pre-filter**, separates cheap semantic gating from expensive full replanning.

---

## 2. What We Got Wrong: Two Early Dead Ends

Recording abandoned assumptions cleanly is essential to our current design:
1. **Self-grading deterministic benchmarks and fixed graph-hop proxies:** Our initial `PrediCanvas` deterministic prototype tested rule checks and fixed graph-hop neighborhoods over scripted local and topological relayout planners. That framing suffered two fatal flaws we uncovered during auditing: (a) deterministic planners produced circular `"1.000"` metrics whenever validation reused task rules or scripted read traces, and (b) arbitrary fixed-hop windows were artifacts of toy graph planners—meaningless once we switched to LLM planners whose semantic dependencies span prose labels anywhere on the board. We dropped every deterministic benchmark claim and fixed-hop proxy.
2. **Black-box perturbation probing for opaque LLMs:** We next prototyped counterfactual perturbation probing to infer which nodes an LLM planner "read." In practice, probing cost **6–10 extra planner calls** per check just to approximate staleness—more tokens and latency than simply running one `Always-Replan` call at commit time. Checking **the plan diff directly** replaces multi-call probing with a single $O(1)$ call.

---

## 3. Prototype & Conservative Cascade Architecture

We built an interactive FastAPI + SVG collaborative workspace (`src/predicanvas/server.py`) enforcing zero-eviction spatial containment (`BBox.contains_box`), non-blocking ghost previews under capacity overflow (`MAX_CARDS`), and explicit rule-preserving escalation (`Expand Zone Limit (+N) & Apply` / `Discard Ghost`) without forced rule overrides (Figure 1).

![PrediCanvas Live Prototype Session](../outputs/figures/ui_ghost_escalated_fixed.png)
*Figure 1: Verified interactive browser session of the FastAPI + SVG canvas prototype (`ghost_escalated` under saturated `MAX_CARDS<=3`): `0% (0/2)` placed, zero eviction of human cards, contained ghost previews, and rule-preserving zone expansion controls.*

To handle **semantic staleness** alongside structural invariants, commits follow a three-stage **Conservative Cascade**:
1. **Stage 1 — Structural/Rule Pre-Filter (`<0.1 ms`, `0` tokens):** Checks per-field geometry conflicts, deleted targets, `LOCK_REGION`, `NO_OVERLAP`, and `MAX_CARDS` capacity (`_field_and_rules_allows`). Any violation escalates directly (`HARD_BREAK_REPLAN`). Pure `recolor_node` edits receive `SAFE_SKIP` **only** when the user prompt contains no color/status/urgency keywords (`urgent`, `p0`, `critical`, `status`, `color`, `red`, `green`, `blocked`); otherwise they escalate to Stage 2.
2. **Stage 2 — Small Diff-Verifier (`gemini-3.1-flash-lite`, `maxOutputTokens=256`, `thinkingBudget=0`):** Receives **only** `TASK`, concise `AGENT_PLAN`, and neutral `HUMAN_DIFF`—never the full board graph—returning `{"still_valid": true|false, "reason": "..."}`. Prompt size is independent of board node count $N$.
3. **Stage 3 — Selective Replan (`gemini-3.5-flash-lite`, `maxOutputTokens=768`):** Re-invokes the full board planner **only** when Stage 1 signals `HARD_BREAK_REPLAN` or Stage 2 returns `still_valid: false`.

---

## 4. Pilot Experimental Setup & Honesty Scope

- **Single model family & hardware caveats:** Initial planning and `Always-Replan` use `gemini-3.5-flash-lite` (no `thinkingConfig`, `temp=0.1`); checking and patching baselines use `gemini-3.1-flash-lite` (`temp=0.2` for verifier repeats, `temp=0.1` for diff-patching). Latencies measure live REST calls over public Google endpoints (`0.25 s` inter-call pacing, `max_workers=2`) and include network/API queueing spikes.
- **40 developer-authored semantic scenarios (`benchmarks/semantic_benchmark_v2.py`):**
  - **Core 30 (`Boards 0–29`, 9 nodes each):** Split evenly across `Triage Card Sorting`, `Architecture Edge Wiring`, and `Synthesis Summary Cards` (`15` author-intended breaking edits: semantic relabels into/out of scope, role-flipped sinks, new matching cards, canceled items, metric contradictions; `15` author-intended harmless edits: minor paraphrases, non-urgency recolors, unrelated notes).
  - **Ambiguous 10 (`Boards 30–39`):** Borderline cases where reasonable humans can disagree (`Tech Debt` vs. `Bug`, `#ef4444` alert-red recolor on `P0 Security`, mitigated escalation with temp workaround, iOS 18 Beta UI glitch, `5%` canary shadow traffic vs. production API, `SHA-256` hashed `user_id` PII, 60s micro-batch vs. real-time, `42ms → 58ms` metric drift, pending-PR quote, minor docs typos).
- **Pre-human-label status:** Our generator exports a shuffled **40-item Blind Human Annotation Packet** (`benchmarks/score_human_labels.py` computes Cohen's $\kappa$), **but human ratings have not yet been collected**. Because `benchmarks/semantic_benchmark_v2.py` and the saved JSONs contain the scenario definitions and design-intent labels, the packet is **withheld from the public repository** until labeling concludes and should be distributed privately (with raters never seeing `blind_answer_key_PRIVATE.csv`). Core-30 counts below reflect developer design intent only.

---

## 5. Pilot Results

### 5.1 Reliability, Within-Run Stability, and Cross-Run Ambiguity
- **Zero output clipping:** Raising `maxOutputTokens=256` eliminated truncated JSON entirely: **`120/120`** clean parses across 40 boards $\times$ 3 verifier repeats.
- **Within-run repeat stability:** Verifier showed **`0/30`** flips on Core 30 (exact **one-sided 95% UB $\le 9.5\%$**; **two-sided 95% UB $\le 11.6\%$**) and **`0/10`** flips on Ambiguous 10 (**`0/40`** total within-run flips; **one-sided 95% UB $\le 7.2\%$**; **two-sided 95% UB $\le 8.8\%$**).
- **Awkward cross-run flip:** Despite `0/10` within `--run-main`, **Ambiguous `Board 34`** (*relabeling `Staging QA Server` to `Canary Mirror API (5% shadow prod traffic)`*) flipped from **`[True, True]`** in our preflight `--smoke` run to **`[False, False, False]`** in `--run-main`. Even low-temperature verdicts on genuinely ambiguous edits remain sensitive across separate API invocations.

### 5.2 Core 30 Semantic Detection & Fair `Diff-or-Patch` Competitor Comparison

![Pilot Baseline Comparison](../outputs/figures/fig_pilot_baselines.png)
*Figure 2: Developer-authored Core 30 failure modes (left) and mean per-check token consumption on 9-node boards (right) across structural rules, diff verification, diff-only patching, geometry-aware patching, and full replanning.*

| Policy / Variant | Model | Missed Core Breaks (`/15`) | Harmless Disruptions (`/15`) | Mean Tokens | Med / p95 Latency (ms) | Spatial Patch Failures (all `40`) |
|---|---|---:|---:|---:|---:|---|
| `Field+Rules` (Structural) | Deterministic | `15/15` | `0/15` | `0` | `<0.1` | N/A |
| `Small Diff-Verifier` (3x Maj.) | `3.1-flash-lite` | `0/15` *(95% UB: 1-s $\le 18.1\%$, 2-s $\le 21.8\%$)* | `2/15` *(CI `[3.7%, 37.9%]`)* | `307.5` | `976.2` / `7,043.2` | N/A |
| `Conservative Cascade` | Deterministic + `3.1` | **`0/15`** *(1-s $\le 18.1\%$, 2-s $\le 21.8\%$)* | **`0/15`** *(1-s $\le 18.1\%$, 2-s $\le 21.8\%$)* | **`276.8`** *(check)* | — | N/A |
| `Diff-or-Patch` (Diff-Only) | `3.1-flash-lite` | `1/15` missed (`B18`) + `3/15` bad | `1/15` over-patch (`B22`) | `379.2` | `1,004.8` / `6,573.0` | `5/20` (`25.0%`, `[11.2%, 46.9%]`) `outside_zone` |
| `Diff-or-Patch` (`+Zone Geo`) | `3.1-flash-lite` | `1/15` missed (`B18`) + `1/15` bad | **`9/15`** rewritten (`60.0%`, `[35.7%, 80.2%]`) | `703.9` | `1,206.2` / `24,161.6` | `1/31` (`3.2%`, `[0.6%, 16.2%]`) (`B7` overlap) |
| `Always-Replan` | `3.5-flash-lite` | `0/15` | `15/15` *(always replans)* | `839.6` | `1,612.7` / `4,866.1` | N/A |

Key empirical findings (Figure 2):
1. **Structural OCC blind spot (existence proof by construction):** `Field+Rules` silently passed **`15/15`** core semantic breaks because those 15 edits were explicitly authored to keep geometry and spatial rules intact—demonstrating the failure mode rather than estimating a population miss rate.
2. **Cascade eliminates verifier false aborts cleanly:** The verifier alone produced **`2/15`** harmless false aborts (`Boards 0, 21`, non-signaling color edits). Stage 1 (`SAFE_SKIP`) safely skipped **`4/40` (`10.0%`)** color-insensitive recolors (`Boards 0, 10, 14, 21`), leaving **`0/15`** observed misses and **`0/15`** observed false aborts on Core 30—while conservatively forwarding `Board 31` (`#ef4444` red recolor on `P0 Security`) to the verifier.
3. **Why Diff-Only patching looked weak—and what happens when fixed fairly:** Without scene coordinates, `Diff-or-Patch (Diff-Only)` returned `valid=20`, `patched_ok=15`, `patched_bad=5`, `cannot_patch=0`, placing **`5/20` (`25.0%`)** patches outside zone bounds (`Boards 6, 7, 9, 22, 33`) and missing `Board 18` (`n_sink` flipped to *Compliance Vault Batch-Only Archive*). Recognizing that withholding coordinates penalized patching unfairly, we ran **`--run-patch-geo`**, supplying target zone bounds and current occupant bounding boxes across the exact same 40 initial plans (`outputs/patch_with_geometry.json`). Adding local zone geometry dropped spatial errors to **`1/31` (`3.2%`, `Board 7` zero-gap card overlap)**, **but introduced three worse failure modes**:
   - Token cost more than doubled from `379.2` to **`703.9` tokens** (`2.29x` verifier cost; `84%` of full 9-node replanning), with API tail spikes reaching `24.2 s` p95.
   - It **still missed `Board 18`** (`13/15` valid core break fixes) and never used `cannot_patch` (`0/40`).
   - Seeing zone geometry nudged the small model into **unnecessarily modifying `9/15` (`60.0%`) harmless plans** (e.g., shifting cards inside `Board 0` or rewriting cached text in `Board 20`). Deciding *whether* a plan is stale separately from generating coordinates remains cleaner and far cheaper.

### 5.3 $O(1)$ vs. $O(N)$ Scale Crossover (`N = 9, 25, 50, 100` Nodes)

![Token and Latency Scaling Across Canvas Size](../outputs/figures/fig_scale_crossover.png)
*Figure 3: Token scaling (left) and median latency (right) across `N = 9, 25, 50, 100` canvas nodes (`4` trials per size). Verifier cost remains $O(1)$ (`294–295` tokens) while `Always-Replan` scales $O(N)$ (`900 → 6,014` tokens).*

| Canvas Nodes | Verifier Mean Tokens | Replan Mean Tokens | Ratio $c_{\text{check}}/c_{\text{replan}}$ | Cost Break-Even $p_{\text{stale}}$ | Verifier Med / p95 (ms) | Replan Med / p95 (ms) |
|---:|---:|---:|---:|---:|---:|---:|
| 9 | `294` | `900` | `0.326` | `67.4%` | `1,289` / `8,940` | `1,290` / `2,592` |
| 25 | `292` | `1,779` | `0.164` | `83.6%` | `868` / `7,936` | `1,488` / `1,905` |
| 50 | `289` | `3,186` | `0.091` | `90.9%` | `1,074` / `14,600` | `1,781` / `3,434` |
| **100** | **`295`** | **`6,014`** | **`0.049`** | **`95.1%`** | **`977` / `1,130`** | **`1,651` / `2,821`** |

- **Cost vs. correctness distinction:** On tokens, `Small Diff-Verifier` stays strictly **$O(1)$** (`294 → 295` tokens) while `Always-Replan` scales **$O(N)$** to **`6,014` tokens** at 100 nodes (`20.4x`). The break-even inequality $p_{\text{stale}} < 1 - c_{\text{check}}/c_{\text{replan}} = \mathbf{95.1\%}$ at `N=100` (and expected 9-node cascade savings: `62.0%` at $p_{\text{stale}}=5\%$, `47.0%` at $20\%$, `17.0%` at $50\%$, turning negative at `-3.0%` for $70\%$) establishes **purely when checking is cheaper than always replanning**—it says *nothing* about verifier accuracy, which depends on downstream human-validated precision/recall.
- **Latency nuance:** At `N=100`, median latency favors the verifier by **`1.7x`** (`977 ms` vs. `1,651 ms`). However, with `n=4` trials per board size, `N=9` had tied medians (`1,289` vs. `1,290 ms`), and `N=25` / `N=50` exhibited large `gemini-3.1-flash-lite` tail spikes (`7,936 ms` and `14,600 ms` p95), reflecting public API queueing variability.

---

## 6. Limitations & Immediate Roadmap

1. **No human ratings yet (Priority #1):** Our next milestone is collecting two independent blind ratings across the 40 shuffled cases (distributed privately to raters from a clean copy without `blind_answer_key_PRIVATE.csv`, keeping the packet out of public git while `semantic_benchmark_v2.py` exposes scenarios), computing Cohen's $\kappa$, adjudicating disagreements (especially the 10 ambiguous edits), and scoring all policies strictly against human ground truth (`benchmarks/score_human_labels.py`).
2. **Real-world concurrent stale rate ($p_{\text{stale}}$) is unknown:** While **CLEO** reports concurrent edits in `33.73%` of designer-agent turns [son2026cleo], how often natural user edits *actually invalidate* cached canvas plans remains unmeasured outside live collaborative logs.
3. **Model diversity & sample size:** All calls used a single vendor family (`gemini-3.5-flash-lite` / `gemini-3.1-flash-lite`) over small pilot sample sizes (`n=15` Core breaking/harmless, `n=4` per scale bucket). Broader cross-model evaluation and multi-turn human studies are needed before conference submission.

---

## References

- **[ge2026voca]** Yate Ge et al. (2026). *VoCa: Designing Speech-Canvas Interaction for Voice-Based Conversational Agents*. https://arxiv.org/abs/2610.04706v1
- **[jang2026ace]** JooYoung Jang et al. (2026). *ACE: A Self-Correcting Agentic Canvas Editor for Multi-Slide Presentation Automation*. EMNLP 2026 Industry Track. https://arxiv.org/abs/2608.24103v1
- **[jiang2023graphologue]** Peiling Jiang, Jude Rayan, Steven P. Dow, Haijun Xia (2023). *Graphologue: Exploring Large Language Model Responses with Interactive Diagrams*. UIST '23. https://arxiv.org/abs/2305.11473v2
- **[lee2026hafs]** Goodsol Lee, Juheon Yi, Jinglu Wang, Haowen Xu, Saewoong Bahk, Yan Lu (2026). *Coordinated Networking for On-Device Agent-Augmented Real-Time Communication*. USENIX NSDI 2027. https://arxiv.org/abs/2607.22854v2
- **[lin2026jarvishub]** Yunlong Lin et al. (2026). *JarvisHub: An Open Harness for Canvas-Native Multimodal Creative Agents*. https://arxiv.org/abs/2607.23588v1
- **[long2025doubleagents]** Tao Long, Xuanming Zhang, Sitong Wang, Zhou Yu, Lydia B. Chilton (2026). *DoubleAgents: Human-Agent Alignment in a Socially Embedded Workflow*. HCOMP 2026. https://arxiv.org/abs/2509.12626v4
- **[ma2026zoro]** Jenny Ma, Sitong Wang, Joshua H. Kung, Lydia B. Chilton (2026). *ZORO: Active Controls to Support Rule Following in Vibe Coding*. https://arxiv.org/abs/2604.15625v3
- **[shi2025brickify]** Xinyu Shi, Yinghou Wang, Ryan Rossi, Jian Zhao (2025). *Brickify: Enabling Expressive Design Intent Specification through Direct Manipulation on Design Tokens*. CHI '25. https://arxiv.org/abs/2502.21219v1
- **[son2026cleo]** Kihoon Son et al. (2026). *"When to Hand Off, When to Work Together": Understanding Concurrent Human-Agent Interaction in Shared Co-Creative Workspaces*. https://arxiv.org/abs/2603.02050v5
- **[suh2023sensecape]** Sangho Suh, Bryan Min, Srishti Palani, Haijun Xia (2023). *Sensecape: Enabling Multilevel Exploration and Sensemaking with Large Language Models*. UIST '23. https://arxiv.org/abs/2305.11483v2
- **[tseng2026onefigure]** Shih-Chen Tseng et al. (2026). *One Figure, Every Canvas: Editable Flowchart Relayout via Agentic Pipeline*. https://arxiv.org/abs/2610.06852v1
- **[wang2026compo]** Yitong Wang, Fangyun Wei, Jinjing Zhao, Sirui Zhang, Hongyang Zhang, Dong Chen, Bo Dai, Yan Lu (2026). *From Prompting to Composing: A Spatial Canvas Interface for Poster Generation*. https://arxiv.org/abs/2610.12230v1
- **[wang2026rewriting]** Sitong Wang, Anh Truong, Lydia B. Chilton, Dingzeyu Li (2026). *Rewriting Video: Text-Driven Reauthoring of Video Footage*. https://arxiv.org/abs/2601.08565v2
- **[yi2026tickingcollab]** Juheon Yi, Jinglu Wang, Xiaoyi Zhang, Yan Lu (2026). *Multi-agent Framework for Time-Sensitive Complementary Collaboration in Minecraft*. https://arxiv.org/abs/2606.15684v1
- **[zhang2026tmerge]** Yiying Zhang, Yutong Huang (2026). *TMerge: Serializable Execution for Concurrent AI Agents at Parallel Speed*. https://arxiv.org/abs/2612.14219v1
