# PrediCanvas (formerly PulseCanvas): Predicate-Checked Optimistic Concurrency for Concurrent Human–Agent Canvas Collaboration

## 1. Core Thesis ("Stale is not the same as overlapping")

On a live multimodal canvas where humans edit concurrently while semantic agents reason ($\Delta t \in [0.25\text{s}, 5\text{s}]$), neither **coarse object/input version checks** nor **2D bounding-box spatial leases** characterize true plan validity:
- **Disjoint-but-Breaking:** A human edit *far outside* the agent's target bounding box (e.g., moving an upstream flowchart node, dragging a card into a `MAX_CARDS` zone, or locking a downstream region) can silently invalidate the agent's layout or wiring plan.
- **Overlapping-but-Compatible:** A human edit *directly on* the agent's target object (e.g., recoloring a card, renaming a label, or tweaking non-structural metadata while the agent computes downstream layout/wiring) is often harmless and should **not** trigger a costly abort or LLM re-call.

## 2. Differentiation Against Closest 2025–2026 Prior Work

1. **`CLEO` (arXiv:2603.02050v5, Son et al.):** Exploratory Figma design probe ($N=12$, 33.73% concurrent turns) showing humans co-edit alongside agents, using LLM change-detection/attribution summaries to selectively update plans. **Gap:** No formal concurrency model, no graph-expanded read-set predicates, no user-authored spatial constraint zones, and no quantitative latency/invalidation benchmark.
2. **`TMerge` (arXiv:2612.14219v1, Zhang & Huang):** Uses validated replay across isolated virtualized workspaces, reusing recorded model outputs when rebuilt tool inputs match identically. **Gap:** Designed for isolated OS/CLI sandboxes; exact serialized input matching triggers false aborts on benign visual/attribute edits on shared 2D canvases and does not support spatial rule invariants or local geometric repair.
3. **`ZORO` (arXiv:2604.15625v3, Ma, Wang, Chilton):** Proves active `Enrich–Enforce–Evolve` rule controls boost process-rule adherence (35% → 87%) in sequential coding, at ~4× token overhead and CLI-blocking pauses. **Gap:** Targets linear coding plans rather than concurrent 2D spatial workflows.
4. **`TickingCollab` (arXiv:2606.15684v1, Yi et al.) & `JarvisHub` (arXiv:2607.23588v1):** `TickingCollab` isolates the catastrophic collapse of async latency (GPT-5.1 drops 0.62 → 0.05 in dynamic tasks); `JarvisHub` formalizes canvas-native typed graphs $\mathcal{C}_t$ under sequential turn-taking. **Gap:** No concurrent human-agent canvas concurrency protocol or quantitative canvas benchmark.
5. **`ACE` (arXiv:2608.24103v1) & `VoCa` (arXiv:2610.04706v1):** `ACE` introduces scene-graph editing + content-aware routing (`CARE`) without concurrent human edits; `VoCa` focuses on speech-canvas attention coordination.

## 3. Architecture: `PrediCanvas`

1. **Graph-Expanded Spatial Read-Set:**
   - The **typed scene graph** (nodes, typed edges, groups, spatial rule zones) is the single source of truth; visual ROI crops are used only for visual/appearance context.
   - Each agent proposal expands its read-set from target nodes along **incident edges, parent groups, and intersecting spatial rule zones** so remote structural dependencies are never missed.
2. **Typed Commit Predicates (Unifying Concurrency + User-Authored Rules):**
   - Every proposal bundles executable preconditions checked in `<1 ms` against the live scene graph at commit time:
     - `AttributeMaskPredicate` (which fields the proposal actually depends on, e.g. `geometry` vs. `color/label`)
     - `TopologyPredicate` (required source/target nodes & incident edges still exist/valid)
     - `ContainmentPredicate` (zone cardinality `MAX_CARDS`, group membership)
     - `DisjointnessPredicate` (`LOCK_REGION`, `NO_OVERLAP` against concurrent human placement)
   - User-authored **Spatial Rule Chips** pinned onto canvas zones compile directly into these commit predicates.
3. **Deterministic Commit Router (`Apply / Local-Repair / Ghost-Escalate`):**
   - **Auto-Apply (with Undo + inline Check Badge):** All predicates pass and edit is reversible → zero ghost clutter or modal interruption.
   - **Local Repair (Zero-LLM Rebase):** Benign drift detected (e.g., user shifted a neighbor or recolored a card; target moved slightly) → deterministic geometry/edge repair preserves human changes without re-invoking the planner.
   - **Ghost Preview / Escalate:** Unresolvable semantic or hard-rule conflict → renders non-blocking translucent Ghost overlay highlighting the failed predicate badge for one-click accept, drag-adjust (*in-situ* rule refine), or discard.

## 4. Quantitative Benchmark (`CanvasCollabBench`)

Same underlying planner logic across 5 conditions (`TurnBased-Block`, `Naive-Async-Direct`, `Version-Check OCC`, `BBox-Lease`, `PrediCanvas`) across latency sweeps $\Delta t \in \{0, 250, 1000, 2500, 5000\}\text{ ms}$:
1. **Invalidation Traps** (Paired Overlapping-but-Compatible vs. Disjoint-but-Breaking cases): Stale-detection Precision/Recall/F1, False-Abort Rate, Silent-Break Rate.
2. **Live Flowchart Relayout** (Concurrent node drags + edge rewiring under latency): Edge F1, Human-Edit Survival %, Human Blocked Time %, Wasted Re-Plan Rate.
3. **Rule-Bound Card Sorting** (Concurrent card adds/drags under `MAX_CARDS`, `NO_OVERLAP`, `LOCK_REGION`): Rule Violations/Commit, Task Completion %, Local Repairs vs. Re-Calls, Context Payload Reduction %.
