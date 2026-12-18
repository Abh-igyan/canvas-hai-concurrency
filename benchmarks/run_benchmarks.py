"""CanvasCollabBench v3: Dynamic Read-Tracked Concurrency Benchmark (Counterfactual Oracle).

Key methodological invariants:
- No fixed hop hyperparameter in PrediCanvas: PrediCanvas executes planners through
  TrackedCanvasView and validates ONLY what the planner actually accessed.
- Dual-Planner Evaluation with ZERO retuning:
  * Suite 1A: Planner A (Local Direct-Upstream Relayout) — 100 cases
  * Suite 1B: Planner B (Full Transitive Topological DAG Relayout) — 100 cases
- Ground-truth labels derive strictly from counterfactual replanning + board invariants
  in oracle.py (never assuming unread chain edges are required).
- Includes Claude's strong baseline: Field-Versions + Post-Rules (field_occ_rules),
  isolating the exact non-target & topological edge where Read-Tracking wins.
- Evaluates black-box perturbation read-set discovery (Suite 5) alongside ROI bytes (Suite 4)
  and traced rule-bound card sorting (Suite 3).
"""

from __future__ import annotations

import json
from pathlib import Path
import random
import statistics
import sys
import time
from typing import Callable

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt

sys.path.insert(0, str(Path(__file__).resolve().parent))
from oracle import (
    GroundTruthTrapSpec,
    audit_canvas_invariants,
    derive_counterfactual_spec,
    evaluate_card_sorting_goal,
    evaluate_policy_counterfactual,
)

try:
  from predicanvas.concurrency import (
      HumanEditEvent,
      PolicyName,
      commit_proposal,
      derive_event_box,
  )
  from predicanvas.planner import (
      compute_context_reduction_stats,
      discover_read_set_via_perturbation,
      plan_card_sorting,
      plan_global_topo_relayout,
      plan_local_flowchart_relayout,
  )
  from predicanvas.scene import CanvasOp, CanvasState
except ImportError:
  from concurrency import (
      HumanEditEvent,
      PolicyName,
      commit_proposal,
      derive_event_box,
  )
  from planner import (
      compute_context_reduction_stats,
      discover_read_set_via_perturbation,
      plan_card_sorting,
      plan_global_topo_relayout,
      plan_local_flowchart_relayout,
  )
  from scene import CanvasOp, CanvasState

SUITE1_CONFIGS: list[tuple[str, PolicyName, int | None, str]] = [
    ("turn_based", "turn_based", None, "Turn-Based (blocks)"),
    ("naive_async", "naive_async", None, "Naive Async"),
    ("version_check", "version_check", None, "Version-Check OCC"),
    ("postcheck_occ", "postcheck_occ", None, "PostCheck-OCC"),
    ("field_occ_rules", "field_occ_rules", None, "Field-Versions + Post-Rules"),
    ("bbox_lease", "bbox_lease", None, "BBox-Lease"),
    ("fixed_1hop", "predicanvas", 1, "Fixed 1-Hop Baseline"),
    ("fixed_2hop", "predicanvas", 2, "Fixed 2-Hop Baseline"),
    ("fixed_3hop", "predicanvas", 3, "Fixed 3-Hop Baseline"),
    ("predicanvas", "predicanvas", None, "PrediCanvas (Read-Tracked)"),
]

LATENCY_CONFIGS: list[tuple[str, PolicyName, int | None, str]] = [
    ("turn_based", "turn_based", None, "Turn-Based"),
    ("naive_async", "naive_async", None, "Naive Async"),
    ("postcheck_occ", "postcheck_occ", None, "PostCheck-OCC"),
    ("field_occ_rules", "field_occ_rules", None, "Field-Versions + Rules"),
    ("bbox_lease", "bbox_lease", None, "BBox-Lease"),
    ("fixed_1hop", "predicanvas", 1, "Fixed 1-Hop"),
    ("fixed_2hop", "predicanvas", 2, "Fixed 2-Hop"),
    ("predicanvas", "predicanvas", None, "PrediCanvas (Read-Tracked)"),
]

LATENCIES_MS = [0, 250, 1000, 2500, 5000]

_HERE = Path(__file__).resolve().parent
OUT_DIR = (_HERE.parent / "outputs") if _HERE.name == "benchmarks" else (_HERE / "outputs")
FIG_DIR = OUT_DIR / "figures"


def _make_chain_scene(length: int = 6) -> CanvasState:
  """Linear pipeline n0 -e0-> n1 -> ... -> n_{length-1}."""
  s = CanvasState()
  for i in range(length):
    y = 440 if i < length - 2 else 110
    s.apply_op(
        CanvasOp(
            "add_node",
            f"n{i}",
            "human",
            {"kind": "process", "label": f"Stage {i}", "x": 30 + i * 170, "y": y},
        )
    )
  for i in range(length - 1):
    s.apply_op(CanvasOp("add_edge", f"e{i}", "human", {"src": f"n{i}", "dst": f"n{i+1}"}))
  return s


def _build_local_planner_cases() -> list[dict]:
  """Suite 1A (n=100): Planner A (Local Direct-Upstream Relayout), counterfactual-oracle labeled."""
  rng = random.Random(101)
  cases: list[dict] = []

  def _make_plans(snap: CanvasState, targets: list[str]) -> dict[int | None, object]:
    p_dyn = plan_local_flowchart_relayout(snap, target_node_ids=targets, hops_override=None)
    plans = {None: p_dyn}
    for h in (1, 2, 3):
      plans[h] = plan_local_flowchart_relayout(snap, target_node_ids=targets, hops_override=h)
    return plans

  def _replan_raw(targets: list[str]) -> Callable[[CanvasState], list]:
    return lambda st: plan_local_flowchart_relayout(st, target_node_ids=targets).ops

  # A. 20 Orthogonal Compatible edits (recolor, relabel, floating note, outgoing tail edge, unrelated MAX_CARDS)
  for idx in range(20):
    v = idx % 5
    snap = _make_chain_scene(4)
    targets = ["n1", "n2", "n3"]
    if v == 0:
      op = CanvasOp("recolor_node", "n2", "human", {"color": "#fde68a"})
    elif v == 1:
      op = CanvasOp("relabel_node", "n3", "human", {"label": f"Renamed_{idx}"})
    elif v == 2:
      op = CanvasOp("add_node", f"note_{idx}", "human", {"kind": "note", "label": "Side note", "x": 650, "y": 290})
    elif v == 3:
      snap.apply_op(CanvasOp("add_node", "tail_ext", "human", {"kind": "note", "label": "Sink", "x": 850, "y": 110}))
      op = CanvasOp("add_edge", f"e_tail_{idx}", "human", {"src": "n3", "dst": "tail_ext"})
    else:
      snap.apply_op(CanvasOp("add_zone", "z_other", "human", {"kind": "MAX_CARDS", "label": "Other", "x": 20, "y": 260, "w": 260, "h": 140, "max_cards": 1}))
      snap.apply_op(CanvasOp("add_node", "znode", "human", {"kind": "card", "label": "Z1", "x": 40, "y": 290}))
      snap.apply_op(CanvasOp("add_node", "ext", "human", {"kind": "card", "label": "Ext", "x": 40, "y": 520}))
      targets = ["n2", "n3"]
      op = CanvasOp("move_node", "ext", "human", {"x": 140, "y": 290})

    plans = _make_plans(snap, targets)
    ev = HumanEditEvent(op=op, touched_box=derive_event_box(snap, op))
    spec = derive_counterfactual_spec(snap, [op], plans[None].ops, _replan_raw(targets), "compatible")
    cases.append({"snap": snap, "plans": plans, "events": [ev], "spec": spec})

  # B. 20 Deep-Upstream Noise (2-4 hop edits on Planner A -> counterfactual compatible; tests Fixed 2/3-hop false alarms!)
  for idx in range(20):
    snap = _make_chain_scene(6)
    targets = ["n4", "n5"]
    if idx % 3 == 0:
      op = CanvasOp("delete_edge", "e0", "human")  # 4-hop away
    elif idx % 3 == 1:
      op = CanvasOp("delete_edge", "e1", "human")  # 3-hop away
    else:
      op = CanvasOp("delete_edge", "e2", "human")  # 2-hop away (not direct incoming to n4!)
    plans = _make_plans(snap, targets)
    ev = HumanEditEvent(op=op, touched_box=derive_event_box(snap, op))
    spec = derive_counterfactual_spec(snap, [op], plans[None].ops, _replan_raw(targets), "deep_unread_noise")
    cases.append({"snap": snap, "plans": plans, "events": [ev], "spec": spec})

  # C. 20 Breaking Rule + Direct Upstream + Phantom Incoming Edges (exposes Field-OCC+Rules misses)
  for idx in range(20):
    v = idx % 4
    if v == 0:
      # Direct 1-hop upstream edge deletion (missed by Field-OCC+Rules!)
      snap = _make_chain_scene(4)
      targets = ["n2", "n3"]
      op = CanvasOp("delete_edge", "e1", "human")
    elif v == 1:
      # Direct non-target upstream node moved right -> changes base_x (missed by Field-OCC+Rules!)
      snap = _make_chain_scene(4)
      targets = ["n2", "n3"]
      op = CanvasOp("move_node", "n1", "human", {"x": snap.nodes["n1"].x + 140.0, "y": snap.nodes["n1"].y})
    elif v == 2:
      # Phantom incoming edge from distant node added into target n2 (missed by Field-OCC+Rules & direct checks!)
      snap = _make_chain_scene(4)
      snap.apply_op(CanvasOp("add_node", "side_x", "human", {"kind": "process", "label": "Side", "x": 580, "y": 440}))
      targets = ["n2", "n3"]
      op = CanvasOp("add_edge", "e_phantom", "human", {"src": "side_x", "dst": "n2"})
    else:
      # Concurrent LOCK_REGION over target
      snap = _make_chain_scene(4)
      targets = ["n2", "n3"]
      op = CanvasOp("add_zone", "z_lock", "human", {"kind": "LOCK_REGION", "label": "Freeze", "x": 350, "y": 90, "w": 200, "h": 120})
    plans = _make_plans(snap, targets)
    ev = HumanEditEvent(op=op, touched_box=derive_event_box(snap, op))
    spec = derive_counterfactual_spec(snap, [op], plans[None].ops, _replan_raw(targets), "direct_or_rule_break")
    cases.append({"snap": snap, "plans": plans, "events": [ev], "spec": spec})

  # D. 40 Randomized 1-2 Edit Mutations (counterfactual oracle labeled)
  for idx in range(40):
    snap = _make_chain_scene(6)
    snap.apply_op(CanvasOp("add_node", "ext_anchor", "human", {"kind": "process", "label": "Ext", "x": 650, "y": 440}))
    targets = ["n3", "n4", "n5"]
    plans = _make_plans(snap, targets)
    events = []
    human_ops = []
    for m in range(rng.randint(1, 2)):
      p = rng.random()
      tgt = rng.choice(["n0", "n1", "n2", "n3", "n4", "n5"])
      if p < 0.25:
        op = CanvasOp("recolor_node", tgt, "human", {"color": "#fde68a"})
      elif p < 0.42:
        op = CanvasOp("relabel_node", tgt, "human", {"label": f"F_{idx}_{m}"})
      elif p < 0.62:
        shift_x = rng.choice([-45, 95])
        op = CanvasOp("move_node", tgt, "human", {"x": snap.nodes[tgt].x + shift_x, "y": snap.nodes[tgt].y + 20})
      elif p < 0.80:
        op = CanvasOp("delete_edge", rng.choice(["e0", "e1", "e2", "e3", "e4"]), "human")
      elif p < 0.90:
        op = CanvasOp("add_edge", f"ep_{idx}_{m}", "human", {"src": "ext_anchor", "dst": rng.choice(["n0", "n3", "n4"])})
      else:
        op = CanvasOp("add_zone", f"flk_{idx}_{m}", "human", {"kind": "LOCK_REGION", "label": "Lock", "x": 520, "y": 90, "w": 200, "h": 110})
      events.append(HumanEditEvent(op=op, touched_box=derive_event_box(snap, op)))
      human_ops.append(op)
    spec = derive_counterfactual_spec(snap, human_ops, plans[None].ops, _replan_raw(targets), "fuzzed_local")
    cases.append({"snap": snap, "plans": plans, "events": events, "spec": spec})

  return cases


def _build_global_topo_cases() -> list[dict]:
  """Suite 1B (n=100): Planner B (Global Transitive Topological Relayout), zero retuning!"""
  rng = random.Random(202)
  cases: list[dict] = []

  def _make_plans(snap: CanvasState, targets: list[str]) -> dict[int | None, object]:
    p_dyn = plan_global_topo_relayout(snap, target_node_ids=targets, hops_override=None)
    plans = {None: p_dyn}
    for h in (1, 2, 3):
      plans[h] = plan_global_topo_relayout(snap, target_node_ids=targets, hops_override=h)
    return plans

  def _replan_raw(targets: list[str]) -> Callable[[CanvasState], list]:
    return lambda st: plan_global_topo_relayout(st, target_node_ids=targets).ops

  # A. 20 Orthogonal Compatible edits (recolors/relabels across ANY node, isolated branches, unrelated zone)
  for idx in range(20):
    v = idx % 4
    snap = _make_chain_scene(6)
    targets = ["n4", "n5"]
    if v == 0:
      op = CanvasOp("recolor_node", rng.choice(["n0", "n2", "n4", "n5"]), "human", {"color": "#bfdbfe"})
    elif v == 1:
      op = CanvasOp("relabel_node", rng.choice(["n0", "n1", "n3", "n5"]), "human", {"label": f"Tag_{idx}"})
    elif v == 2:
      op = CanvasOp("add_node", f"iso_{idx}", "human", {"kind": "note", "label": "Side Idea", "x": 120, "y": 290})
    else:
      snap.apply_op(CanvasOp("add_zone", "z_unrel", "human", {"kind": "MAX_CARDS", "label": "Side", "x": 20, "y": 250, "w": 240, "h": 130, "max_cards": 1}))
      snap.apply_op(CanvasOp("add_node", "zn1", "human", {"kind": "card", "label": "Z1", "x": 40, "y": 280}))
      snap.apply_op(CanvasOp("add_node", "zext", "human", {"kind": "card", "label": "Z2", "x": 40, "y": 540}))
      op = CanvasOp("move_node", "zext", "human", {"x": 130, "y": 280})
    plans = _make_plans(snap, targets)
    ev = HumanEditEvent(op=op, touched_box=derive_event_box(snap, op))
    spec = derive_counterfactual_spec(snap, [op], plans[None].ops, _replan_raw(targets), "compatible")
    cases.append({"snap": snap, "plans": plans, "events": [ev], "spec": spec})

  # B. 20 Deep Transitive DAG Breaks (2-hop, 3-hop, 4-hop ancestor deletions -> changes global rank!)
  for idx in range(20):
    snap = _make_chain_scene(6)
    targets = ["n4", "n5"]
    if idx < 7:
      op = CanvasOp("delete_edge", "e2", "human")  # 2-hop
    elif idx < 14:
      op = CanvasOp("delete_edge", "e1", "human") if idx % 2 == 0 else CanvasOp("delete_node", "n1", "human")  # 3-hop
    else:
      op = CanvasOp("delete_edge", "e0", "human") if idx % 2 == 0 else CanvasOp("delete_node", "n0", "human")  # 4-hop
    plans = _make_plans(snap, targets)
    ev = HumanEditEvent(op=op, touched_box=derive_event_box(snap, op))
    spec = derive_counterfactual_spec(snap, [op], plans[None].ops, _replan_raw(targets), "deep_dag_break")
    cases.append({"snap": snap, "plans": plans, "events": [ev], "spec": spec})

  # C. 15 Direct / Phantom Cross-Branch Rank Shifts & Rule Locks
  for idx in range(15):
    v = idx % 3
    snap = _make_chain_scene(6)
    targets = ["n4", "n5"]
    if v == 0:
      # Add deeper 6-node auxiliary branch feeding n3 -> pushes n4 rank higher!
      snap.apply_op(CanvasOp("add_node", "aux0", "human", {"kind": "process", "label": "Aux0", "x": 30, "y": 290}))
      snap.apply_op(CanvasOp("add_node", "aux1", "human", {"kind": "process", "label": "Aux1", "x": 200, "y": 290}))
      snap.apply_op(CanvasOp("add_node", "aux2", "human", {"kind": "process", "label": "Aux2", "x": 370, "y": 290}))
      snap.apply_op(CanvasOp("add_node", "aux3", "human", {"kind": "process", "label": "Aux3", "x": 540, "y": 290}))
      snap.apply_op(CanvasOp("add_edge", "ax0", "human", {"src": "aux0", "dst": "aux1"}))
      snap.apply_op(CanvasOp("add_edge", "ax1", "human", {"src": "aux1", "dst": "aux2"}))
      snap.apply_op(CanvasOp("add_edge", "ax2", "human", {"src": "aux2", "dst": "aux3"}))
      # Linking aux3 (rank 3) -> n2 (currently rank 2) bumps n2->4, n3->5, n4->6!
      op = CanvasOp("add_edge", "ax_link", "human", {"src": "aux3", "dst": "n2"})
    elif v == 1:
      op = CanvasOp("delete_edge", "e3", "human")  # 1-hop incoming to n4
    else:
      op = CanvasOp("add_zone", "zk_g", "human", {"kind": "LOCK_REGION", "label": "Freeze", "x": 680, "y": 90, "w": 200, "h": 120})
    plans = _make_plans(snap, targets)
    ev = HumanEditEvent(op=op, touched_box=derive_event_box(snap, op))
    spec = derive_counterfactual_spec(snap, [op], plans[None].ops, _replan_raw(targets), "phantom_or_rule_break")
    cases.append({"snap": snap, "plans": plans, "events": [ev], "spec": spec})

  # D. 45 Randomized 1-2 Edit Mutations (counterfactual oracle labeled)
  for idx in range(45):
    snap = _make_chain_scene(6)
    snap.apply_op(CanvasOp("add_node", "side0", "human", {"kind": "process", "label": "S0", "x": 30, "y": 290}))
    snap.apply_op(CanvasOp("add_node", "side1", "human", {"kind": "process", "label": "S1", "x": 200, "y": 290}))
    snap.apply_op(CanvasOp("add_node", "side2", "human", {"kind": "process", "label": "S2", "x": 370, "y": 290}))
    snap.apply_op(CanvasOp("add_edge", "se0", "human", {"src": "side0", "dst": "side1"}))
    snap.apply_op(CanvasOp("add_edge", "se1", "human", {"src": "side1", "dst": "side2"}))
    targets = ["n4", "n5"]
    plans = _make_plans(snap, targets)
    events = []
    human_ops = []
    for m in range(rng.randint(1, 2)):
      p = rng.random()
      tgt = rng.choice(["n0", "n1", "n2", "n3", "n4", "n5"])
      if p < 0.28:
        op = CanvasOp("recolor_node", tgt, "human", {"color": "#fde68a"})
      elif p < 0.45:
        op = CanvasOp("relabel_node", tgt, "human", {"label": f"G_{idx}_{m}"})
      elif p < 0.62:
        op = CanvasOp("move_node", tgt, "human", {"x": snap.nodes[tgt].x + 35, "y": snap.nodes[tgt].y + 20})
      elif p < 0.80:
        op = CanvasOp("delete_edge", rng.choice(["e0", "e1", "e2", "e3", "e4"]), "human")
      elif p < 0.90:
        op = CanvasOp("add_edge", f"gp_{idx}_{m}", "human", {"src": "side2", "dst": rng.choice(["n0", "n2", "n5"])})
      else:
        op = CanvasOp("add_zone", f"glk_{idx}_{m}", "human", {"kind": "LOCK_REGION", "label": "Lock", "x": 680, "y": 90, "w": 200, "h": 110})
      events.append(HumanEditEvent(op=op, touched_box=derive_event_box(snap, op)))
      human_ops.append(op)
    spec = derive_counterfactual_spec(snap, human_ops, plans[None].ops, _replan_raw(targets), "fuzzed_global")
    cases.append({"snap": snap, "plans": plans, "events": events, "spec": spec})

  return cases


def _score_suite1(cases: list[dict]) -> tuple[dict, dict]:
  """Run all policies on a Suite 1 dataset and also isolate the exact delta over Field-OCC+Rules."""
  summary = {}
  field_missed_indices: set[int] = set()
  pred_missed_indices: set[int] = set()
  field_missed_by_cause: dict[str, int] = {}

  for key, pol, hop_override, display_name in SUITE1_CONFIGS:
    tp = fp = fn = tn = 0
    silent_breaks = 0
    false_flags = 0

    for idx, c in enumerate(cases):
      snap = c["snap"]
      prop = c["plans"][hop_override]
      spec: GroundTruthTrapSpec = c["spec"]

      live = snap.clone()
      if pol == "turn_based":
        pre_commit = live.clone()
        out = commit_proposal(live, prop, pol, [], snap)
        # Concurrent edits are blocked under turn_based (no concurrent divergence); check own board invariants only
        v_tb, cl_tb = audit_canvas_invariants(pre_commit, live, out.committed_ops, [])
        if v_tb or cl_tb:
          silent_breaks += 1
        continue

      human_ops = [ev.op for ev in c["events"]]
      for op in human_ops:
        live.apply_op(op)
      pre_commit = live.clone()
      out = commit_proposal(live, prop, pol, c["events"], snap)
      flagged, silent, _ = evaluate_policy_counterfactual(
          spec, pre_commit, live, human_ops, out.committed_ops, out.status
      )

      if spec.expected_breaking:
        if flagged and not silent:
          tp += 1
        else:
          fn += 1
          if silent:
            silent_breaks += 1
          if key == "field_occ_rules":
            field_missed_indices.add(idx)
            field_missed_by_cause[spec.break_cause] = field_missed_by_cause.get(spec.break_cause, 0) + 1
          if key == "predicanvas":
            pred_missed_indices.add(idx)
      else:
        if flagged:
          fp += 1
          false_flags += 1
        elif silent:
          fn += 1
          silent_breaks += 1
        else:
          tn += 1

    n_compat = sum(1 for c in cases if not c["spec"].expected_breaking)
    if pol == "turn_based":
      summary[key] = {
          "label": display_name,
          "tp": None,
          "fp": None,
          "fn": None,
          "tn": None,
          "precision": None,
          "recall": None,
          "f1": None,
          "false_flag_rate": None,
          "silent_break_rate": round(silent_breaks / len(cases), 3),
          "blocked_pct": 100.0,
      }
      continue

    prec = tp / (tp + fp) if (tp + fp) > 0 else 0.0
    rec = tp / (tp + fn) if (tp + fn) > 0 else 0.0
    f1 = (2 * prec * rec / (prec + rec)) if (prec + rec) > 0 else 0.0
    summary[key] = {
        "label": display_name,
        "tp": tp,
        "fp": fp,
        "fn": fn,
        "tn": tn,
        "precision": round(prec, 3),
        "recall": round(rec, 3),
        "f1": round(f1, 3),
        "false_flag_rate": round(false_flags / max(1, n_compat), 3),
        "silent_break_rate": round(silent_breaks / len(cases), 3),
        "blocked_pct": 0.0,
    }

  edge_analysis = {
      "total_cases": len(cases),
      "counterfactual_breaking": sum(1 for c in cases if c["spec"].expected_breaking),
      "counterfactual_compatible": sum(1 for c in cases if not c["spec"].expected_breaking),
      "field_occ_missed_count": len(field_missed_indices),
      "predicanvas_caught_of_those": len(field_missed_indices - pred_missed_indices),
      "predicanvas_missed_count": len(pred_missed_indices),
      "field_missed_by_cause": field_missed_by_cause,
  }
  return summary, edge_analysis


# ---------------------------------------------------------------------------
# Suite 2: Latency Sweep Across Both Planners (0-5000ms)
# ---------------------------------------------------------------------------

def _generate_flowchart_trace(rng: random.Random, latency_ms: int) -> tuple[CanvasState, list[HumanEditEvent]]:
  snap = _make_chain_scene(6)
  snap.apply_op(
      CanvasOp("add_zone", "z_pipe", "human", {"kind": "NO_OVERLAP", "label": "Pipeline", "x": 20, "y": 40, "w": 1160, "h": 340})
  )
  events: list[HumanEditEvent] = []
  t = 400.0
  step = 0
  while t < latency_ms:
    choice = rng.random()
    target = f"n{rng.randint(0, 5)}"
    if choice < 0.36:
      op = CanvasOp("recolor_node", target, "human", {"color": "#fde68a"})
    elif choice < 0.64:
      nx = snap.nodes[target].x + rng.choice([-45, 45])
      ny = snap.nodes[target].y + rng.choice([-35, 35])
      op = CanvasOp("move_node", target, "human", {"x": nx, "y": ny})
    elif choice < 0.80:
      op = CanvasOp("add_node", f"h_obs_{step}", "human", {"kind": "note", "label": "Note", "x": 720.0, "y": 110.0 + step * 95.0})
    else:
      op = CanvasOp("delete_edge", f"e{rng.randint(0, 4)}", "human")
    events.append(HumanEditEvent(op=op, touched_box=derive_event_box(snap, op), timestamp_ms=t))
    t += rng.uniform(750.0, 1250.0)
    step += 1
  return snap, events


def run_latency_sweep(planner_mode: str = "global_topo") -> dict:
  results: dict[str, dict[str, dict]] = {k: {} for k, _, _, _ in LATENCY_CONFIGS}
  targets = ["n4", "n5"] if planner_mode == "global_topo" else ["n2", "n3", "n4", "n5"]
  plan_fn = plan_global_topo_relayout if planner_mode == "global_topo" else plan_local_flowchart_relayout

  for lat in LATENCIES_MS:
    for key, pol, hop_override, display_name in LATENCY_CONFIGS:
      rng = random.Random(1000 + lat + (50 if planner_mode == "global_topo" else 0))
      clobbers = []
      blocked_ratios = []
      aborts = []
      repairs = []
      silent_breaks = []
      goal_attainments = []

      for _ in range(20):
        snap, events = _generate_flowchart_trace(rng, lat)
        proposal = plan_fn(snap, target_node_ids=targets, hops_override=hop_override)
        raw_base = plan_fn(snap, target_node_ids=targets, hops_override=None)

        live = snap.clone()
        human_ops = []
        if pol == "turn_based":
          blocked_ratios.append(1.0 if lat > 0 else 0.0)
          pre_commit = live.clone()
          out = commit_proposal(live, proposal, pol, [], snap)
          replan_diff = False
        else:
          blocked_ratios.append(0.0)
          human_ops = [ev.op for ev in events]
          for op in human_ops:
            live.apply_op(op)
          pre_commit = live.clone()
          out = commit_proposal(live, proposal, pol, events, snap)
          replan_ops = plan_fn(pre_commit, target_node_ids=targets).ops
          from oracle import canonical_ops_signature
          replan_diff = canonical_ops_signature(replan_ops) != canonical_ops_signature(raw_base.ops)

        v_list, clob_list = audit_canvas_invariants(pre_commit, live, out.committed_ops, human_ops)
        stale_commit = replan_diff and out.status == "applied"
        is_bad = bool(v_list or clob_list or stale_commit)

        intended = len(proposal.ops)
        att = (
            len(out.committed_ops) / intended
            if intended > 0 and out.status != "aborted" and not is_bad
            else 0.0
        )

        clobbers.append(1.0 if clob_list else 0.0)
        aborts.append(1.0 if out.status == "aborted" else 0.0)
        repairs.append(1.0 if out.repaired else 0.0)
        silent_breaks.append(1.0 if is_bad else 0.0)
        goal_attainments.append(min(1.0, att))

      results[key][str(lat)] = {
          "label": display_name,
          "human_blocked_pct": round(statistics.mean(blocked_ratios) * 100.0, 1),
          "human_edit_survival_pct": round((1.0 - statistics.mean(clobbers)) * 100.0, 1),
          "wasted_replan_pct": round(statistics.mean(aborts) * 100.0, 1),
          "local_repair_pct": round(statistics.mean(repairs) * 100.0, 1),
          "goal_attainment_pct": round(statistics.mean(goal_attainments) * 100.0, 1),
          "silent_break_rate": round(statistics.mean(silent_breaks), 3),
      }
  return results


# ---------------------------------------------------------------------------
# Suite 3: Rule-Bound Card Sorting (Including Field-Versions + Post-Rules)
# ---------------------------------------------------------------------------

REGIME_NAMES = {
    0: "compatible_recolor",
    1: "disjoint_max_cards_fill",
    2: "in_zone_collision_spare_cap",
    3: "locked_region_drop",
}


def run_card_sorting_suite() -> tuple[dict, list[dict]]:
  configs: list[tuple[str, PolicyName, str]] = [
      ("turn_based", "turn_based", "Turn-Based"),
      ("naive_async", "naive_async", "Naive Async"),
      ("version_check", "version_check", "Version-Check OCC"),
      ("postcheck_occ", "postcheck_occ", "PostCheck-OCC"),
      ("field_occ_rules", "field_occ_rules", "Field-Versions + Rules"),
      ("bbox_lease", "bbox_lease", "BBox-Lease"),
      ("predicanvas", "predicanvas", "PrediCanvas (Read-Tracked)"),
  ]
  summary: dict[str, dict] = {}
  representative_traces: list[dict] = []

  for key, pol, display_name in configs:
    violations_list = []
    goal_list = []
    status_counts = {"applied": 0, "repaired_applied": 0, "partial": 0, "aborted": 0}
    blocked_ms_list = []

    for trial in range(40):
      lat = LATENCIES_MS[1 + (trial % 4)]
      kind = trial % 4
      max_cap = 4 if kind == 2 else 3

      snap = CanvasState()
      snap.apply_op(CanvasOp("add_zone", "z_bucket", "human", {"kind": "MAX_CARDS", "label": "Priority", "x": 360, "y": 40, "w": 524, "h": 340, "max_cards": max_cap}))
      snap.apply_op(CanvasOp("add_zone", "z_no_ov", "human", {"kind": "NO_OVERLAP", "label": "Clean", "x": 345, "y": 30, "w": 554, "h": 360}))
      snap.apply_op(CanvasOp("add_node", "c0", "human", {"kind": "card", "label": "Anchor", "x": 385, "y": 90}))
      for i in range(1, 5):
        snap.apply_op(CanvasOp("add_node", f"c{i}", "human", {"kind": "card", "label": f"Card {i}", "x": 40, "y": 50 + i * 85}))

      proposal = plan_card_sorting(snap, card_ids=["c1", "c2"], target_zone_id="z_bucket")

      events: list[HumanEditEvent] = []
      if kind == 0:
        op = CanvasOp("recolor_node", "c1", "human", {"color": "#fef08a"})
      elif kind == 1:
        op = CanvasOp("move_node", "c4", "human", {"x": 710, "y": 250})
      elif kind == 2:
        slot_x = proposal.ops[1].params["x"] if len(proposal.ops) > 1 else 544.0
        slot_y = proposal.ops[1].params["y"] if len(proposal.ops) > 1 else 100.0
        op = CanvasOp("add_node", "h_new", "human", {"kind": "card", "label": "Urgent", "x": slot_x, "y": slot_y})
      else:
        op = CanvasOp("add_zone", "z_user_lock", "human", {"kind": "LOCK_REGION", "label": "Keep", "x": 20, "y": 195, "w": 190, "h": 115})
      events.append(HumanEditEvent(op=op, touched_box=derive_event_box(snap, op), timestamp_ms=220))

      live = snap.clone()
      human_ops = []
      if pol == "turn_based":
        blocked_ms_list.append(float(lat))
        pre_commit = live.clone()
        out = commit_proposal(live, proposal, pol, [], snap)
      else:
        blocked_ms_list.append(0.0)
        human_ops = [ev.op for ev in events]
        for h_op in human_ops:
          live.apply_op(h_op)
        pre_commit = live.clone()
        out = commit_proposal(live, proposal, pol, events, snap)

      audit = evaluate_card_sorting_goal(
          final_state=live,
          target_zone_id="z_bucket",
          requested_card_ids=["c1", "c2"],
          human_ops=human_ops,
          committed_ops=out.committed_ops,
          live_before_commit=pre_commit,
      )
      st_key = out.status if out.status in status_counts else "aborted"
      status_counts[st_key] += 1
      violations_list.append(len(audit.violations))
      goal_list.append(audit.goal_attainment * 100.0)

      if key == "predicanvas" and trial < 4:
        representative_traces.append({
            "regime": REGIME_NAMES[kind],
            "max_cards": max_cap,
            "pre_commit_in_zone": sorted(m.id for m in pre_commit.nodes_in_zone(pre_commit.zones["z_bucket"])),
            "human_concurrent_ops": [op.to_dict() for op in human_ops],
            "outcome_status": out.status,
            "c1_final_xy": [live.nodes["c1"].x, live.nodes["c1"].y],
            "c2_final_xy": [live.nodes["c2"].x, live.nodes["c2"].y],
            "oracle_goal_attainment_pct": audit.goal_attainment * 100.0,
            "oracle_violations": audit.violations,
        })

    summary[key] = {
        "label": display_name,
        "goal_attainment_pct": round(statistics.mean(goal_list), 1),
        "violations_per_commit": round(statistics.mean(violations_list), 3),
        "applied_pct": round(status_counts["applied"] / 40.0 * 100.0, 1),
        "repaired_pct": round(status_counts["repaired_applied"] / 40.0 * 100.0, 1),
        "partial_pct": round(status_counts["partial"] / 40.0 * 100.0, 1),
        "aborted_pct": round(status_counts["aborted"] / 40.0 * 100.0, 1),
        "avg_human_blocked_ms": round(statistics.mean(blocked_ms_list), 1),
    }
  return summary, representative_traces


# ---------------------------------------------------------------------------
# Suite 4: Dynamic ROI Context Bytes (Dual Planners Across Board Sizes N=6..48)
# ---------------------------------------------------------------------------

def run_dual_planner_roi_eval() -> list[dict]:
  rows = []
  for planner_name, fn in (("Local (1-hop reads)", plan_local_flowchart_relayout), ("Global Topo (all ancestors)", plan_global_topo_relayout)):
    for total_nodes in (6, 12, 24, 48):
      snap = CanvasState()
      for i in range(6):
        snap.apply_op(CanvasOp("add_node", f"n{i}", "human", {"kind": "process", "label": f"Stage {i}", "x": 60 + i * 175, "y": 90}))
      for i in range(5):
        snap.apply_op(CanvasOp("add_edge", f"e{i}", "human", {"src": f"n{i}", "dst": f"n{i+1}"}))
      for j in range(max(0, total_nodes - 6)):
        snap.apply_op(CanvasOp("add_node", f"bg_{j}", "human", {"kind": "card", "label": f"Bg {j}", "x": 60 + (j % 6) * 180, "y": 300 + (j // 6) * 110}))

      prop_dyn = fn(snap, target_node_ids=["n4", "n5"], hops_override=None)
      st_dyn = compute_context_reduction_stats(snap, prop_dyn)
      prop_2h = fn(snap, target_node_ids=["n4", "n5"], hops_override=2)
      st_2h = compute_context_reduction_stats(snap, prop_2h)
      rows.append({
          "planner": planner_name,
          "total_nodes": total_nodes,
          "read_tracked_nodes": len(prop_dyn.read_set["node_ids"]),
          "read_tracked_edges": len(prop_dyn.read_set["edge_ids"]),
          "read_tracked_saved_pct": st_dyn["reduction_pct"],
          "fixed_2hop_nodes": len(prop_2h.read_set["node_ids"]),
          "fixed_2hop_saved_pct": st_2h["reduction_pct"],
      })
  return rows


# ---------------------------------------------------------------------------
# Suite 5: Read-Set Elicitation Comparison for Opaque / LLM-Style Planners
# ---------------------------------------------------------------------------

def run_elicitation_study(global_cases: list[dict], subset_n: int = 50) -> list[dict]:
  """Compare elicitation mechanisms on Suite 1B Global Topo subset (n=50):
  1. Instrumented Read-Tracking (TrackedCanvasView): 0 extra calls
  2. Black-Box Perturbation Probing (unbounded & budget=6 calls): works on opaque LLMs
  3. Heuristic Fixed 2-Hop Proxy: 0 extra calls
  4. Direct-Target Field-Versions + Post-Rules: 0 extra calls
  """
  sub = global_cases[:subset_n]
  rows = []

  configs = [
      ("Instrumented Read-Tracking", "tracked"),
      ("Black-Box Perturb (Full Probe)", "perturb_full"),
      ("Black-Box Perturb (Budget=6)", "perturb_6"),
      ("Fixed 2-Hop Heuristic", "fixed_2"),
      ("Field-Versions + Rules (Direct Targets)", "field_occ_rules"),
  ]

  for name, mode in configs:
    tp = fp = fn = tn = 0
    silent_breaks = 0
    probes_counts: list[int] = []

    for c in sub:
      snap: CanvasState = c["snap"]
      spec: GroundTruthTrapSpec = c["spec"]
      targets = ["n4", "n5"]

      if mode == "tracked":
        prop = c["plans"][None]
        pol: PolicyName = "predicanvas"
        probes_counts.append(0)
      elif mode in {"perturb_full", "perturb_6"}:
        budget = None if mode == "perturb_full" else 6
        prop, pinfo = discover_read_set_via_perturbation(
            snap,
            lambda st: plan_global_topo_relayout(st, target_node_ids=targets),
            max_probes=budget,
        )
        pol = "predicanvas"
        probes_counts.append(pinfo["probes_run"])
      elif mode == "fixed_2":
        prop = c["plans"][2]
        pol = "predicanvas"
        probes_counts.append(0)
      else:
        prop = c["plans"][None]
        pol = "field_occ_rules"
        probes_counts.append(0)

      live = snap.clone()
      human_ops = [ev.op for ev in c["events"]]
      for op in human_ops:
        live.apply_op(op)
      pre_commit = live.clone()
      out = commit_proposal(live, prop, pol, c["events"], snap)
      flagged, silent, _ = evaluate_policy_counterfactual(
          spec, pre_commit, live, human_ops, out.committed_ops, out.status
      )
      if spec.expected_breaking:
        if flagged and not silent:
          tp += 1
        else:
          fn += 1
          if silent:
            silent_breaks += 1
      else:
        if flagged:
          fp += 1
        elif silent:
          fn += 1
          silent_breaks += 1
        else:
          tn += 1

    prec = tp / (tp + fp) if (tp + fp) > 0 else 0.0
    rec = tp / (tp + fn) if (tp + fn) > 0 else 0.0
    f1 = (2 * prec * rec / (prec + rec)) if (prec + rec) > 0 else 0.0
    n_compat = sum(1 for c in sub if not c["spec"].expected_breaking)
    rows.append({
        "mechanism": name,
        "avg_extra_probes": round(statistics.mean(probes_counts), 1),
        "precision": round(prec, 3),
        "recall": round(rec, 3),
        "f1": round(f1, 3),
        "false_flag_rate": round(fp / max(1, n_compat), 3),
        "silent_break_rate": round(silent_breaks / len(sub), 3),
    })
  return rows


# ---------------------------------------------------------------------------
# Plotting
# ---------------------------------------------------------------------------

def generate_figures(s1a: dict, s1b: dict, sweep_g: dict, sorting: dict) -> None:
  FIG_DIR.mkdir(parents=True, exist_ok=True)
  plt.rcParams.update({"font.size": 9.5, "axes.grid": True, "grid.alpha": 0.25})

  # Figure 1: Dual-Planner F1 Comparison (Fixed hops fail one planner or the other; Read-Tracked wins both!)
  keys = ["version_check", "postcheck_occ", "field_occ_rules", "bbox_lease", "fixed_1hop", "fixed_2hop", "fixed_3hop", "predicanvas"]
  names = ["Ver.\nOCC", "PostChk\nOCC", "Field+\nRules", "BBox\nLease", "Fixed\n1-Hop", "Fixed\n2-Hop", "Fixed\n3-Hop", "Read-\nTracked"]
  f1_a = [(s1a[k]["f1"] or 0.0) * 100 for k in keys]
  f1_b = [(s1b[k]["f1"] or 0.0) * 100 for k in keys]

  fig, ax = plt.subplots(figsize=(10.6, 4.4))
  x = range(len(keys))
  w = 0.36
  b1 = ax.bar([i - w / 2 for i in x], f1_a, width=w, label="Planner A: Local Direct Relayout (F1 % ↑)", color="#3b82f6")
  b2 = ax.bar([i + w / 2 for i in x], f1_b, width=w, label="Planner B: Global Topological DAG Relayout (F1 % ↑)", color="#16a34a")
  for bars in (b1, b2):
    for bar in bars:
      h = bar.get_height()
      ax.text(bar.get_x() + bar.get_width() / 2, h + 1.4, f"{h:.0f}", ha="center", va="bottom", fontsize=7.8)
  ax.set_xticks(list(x))
  ax.set_xticklabels(names)
  ax.set_ylim(0, 124)
  ax.set_ylabel("Invalidation F1 (%)")
  ax.set_title("Dual-Planner Adaptation Without Tuning (Counterfactual Oracle, n=100 per Planner)")
  ax.legend(frameon=True, fontsize=8.8, loc="upper left")
  fig.tight_layout()
  fig.savefig(FIG_DIR / "fig1_invalidation_traps.png", dpi=220)
  plt.close(fig)

  # Figure 2: Global Topo Latency Sweep
  fig, (ax0, ax1, ax2) = plt.subplots(1, 3, figsize=(13.4, 4.1))
  colors = {
      "turn_based": "#64748b",
      "naive_async": "#ef4444",
      "postcheck_occ": "#0ea5e9",
      "field_occ_rules": "#f59e0b",
      "bbox_lease": "#8b5cf6",
      "fixed_1hop": "#94a3b8",
      "fixed_2hop": "#0d9488",
      "predicanvas": "#16a34a",
  }
  styles = {
      "turn_based": "--",
      "naive_async": "-",
      "postcheck_occ": "--",
      "field_occ_rules": "-.",
      "bbox_lease": ":",
      "fixed_1hop": ":",
      "fixed_2hop": "--",
      "predicanvas": "-",
  }
  for key, _, _, disp in LATENCY_CONFIGS:
    xs = LATENCIES_MS
    ax0.plot(xs, [sweep_g[key][str(l)]["human_blocked_pct"] for l in xs], marker="d", linestyle=styles[key], label=disp, color=colors[key], linewidth=1.7)
    ax1.plot(xs, [sweep_g[key][str(l)]["goal_attainment_pct"] for l in xs], marker="o", linestyle=styles[key], label=disp, color=colors[key], linewidth=1.7)
    ax2.plot(xs, [sweep_g[key][str(l)]["silent_break_rate"] * 100 for l in xs], marker="s", linestyle=styles[key], label=disp, color=colors[key], linewidth=1.7)
  ax0.set_title("Human Blocked Window (%)")
  ax0.set_xlabel("Latency (ms)")
  ax0.set_ylim(-5, 110)
  ax0.legend(fontsize=6.5)
  ax1.set_title("Goal Attainment (% Safe)")
  ax1.set_xlabel("Latency (ms)")
  ax1.set_ylim(-5, 110)
  ax1.legend(fontsize=6.5)
  ax2.set_title("Silent Stale / Break Rate (%)")
  ax2.set_xlabel("Latency (ms)")
  ax2.legend(fontsize=6.5)
  fig.tight_layout()
  fig.savefig(FIG_DIR / "fig2_latency_sweep.png", dpi=220)
  plt.close(fig)

  # Figure 3: Card Sorting
  s3_keys = list(sorting.keys())
  s3_names = ["Turn-\nBased", "Naive\nAsync", "Version\nOCC", "PostChk\nOCC", "Field+\nRules", "BBox\nLease", "Read-\nTracked"]
  goal = [sorting[k]["goal_attainment_pct"] for k in s3_keys]
  viol = [sorting[k]["violations_per_commit"] * 100 for k in s3_keys]
  fig, ax = plt.subplots(figsize=(9.6, 4.3))
  x = range(len(s3_keys))
  b1 = ax.bar([i - 0.18 for i in x], goal, width=0.34, label="Goal Attainment (% inside Priority Zone ↑)", color="#16a34a")
  b2 = ax.bar([i + 0.18 for i in x], viol, width=0.34, label="Oracle Violations / 100 Commits (↓)", color="#ef4444")
  for bars in (b1, b2):
    for bar in bars:
      h = bar.get_height()
      ax.text(bar.get_x() + bar.get_width() / 2, h + 1.8, f"{h:.0f}", ha="center", va="bottom", fontsize=8)
  ax.set_xticks(list(x))
  ax.set_xticklabels(s3_names)
  ax.set_ylim(0, 145)
  ax.set_ylabel("Percentage / Violations per 100")
  ax.set_title("Suite 3: Rule-Bound Card Sorting (Including Field+Rules Baseline, n=40)")
  ax.legend(fontsize=8.5, loc="upper right")
  fig.tight_layout()
  fig.savefig(FIG_DIR / "fig3_card_sorting_tradeoffs.png", dpi=220)
  plt.close(fig)


def main() -> None:
  OUT_DIR.mkdir(parents=True, exist_ok=True)
  t0 = time.perf_counter()

  local_cases = _build_local_planner_cases()
  global_cases = _build_global_topo_cases()
  s1a, edge_a = _score_suite1(local_cases)
  s1b, edge_b = _score_suite1(global_cases)

  sweep_local = run_latency_sweep("local")
  sweep_global = run_latency_sweep("global_topo")
  sorting, s3_traces = run_card_sorting_suite()
  roi_rows = run_dual_planner_roi_eval()
  elicit_rows = run_elicitation_study(global_cases, subset_n=50)

  generate_figures(s1a, s1b, sweep_global, sorting)
  elapsed = round(time.perf_counter() - t0, 2)

  payload = {
      "version": "CanvasCollabBench-v3-ReadTracked",
      "elapsed_sec": elapsed,
      "suite1a_local_relayout": s1a,
      "suite1a_edge_vs_field_rules": edge_a,
      "suite1b_global_topo_relayout": s1b,
      "suite1b_edge_vs_field_rules": edge_b,
      "suite2_local_latency_sweep": sweep_local,
      "suite2_global_latency_sweep": sweep_global,
      "suite3_card_sorting": sorting,
      "suite3_traces": s3_traces,
      "suite4_dual_roi": roi_rows,
      "suite5_elicitation": elicit_rows,
  }
  (OUT_DIR / "benchmark_results.json").write_text(json.dumps(payload, indent=2), encoding="utf-8")

  def _f(v: float | None) -> str:
    return "N/A" if v is None else f"{v:.3f}"

  def _fp(v: float | None) -> str:
    return "N/A" if v is None else f"{v*100:.1f}%"

  lines = [
      "# CanvasCollabBench v3: Read-Tracked Concurrency Results (Counterfactual Oracle)",
      "",
      f"Run time: `{elapsed}s` | Ground-truth labels derived solely via counterfactual replan + invariants in `oracle.py`.",
      "",
      "## Suite 1A: Planner A — Local Direct-Upstream Relayout (n=100)",
      f"Counterfactual labels: {edge_a['counterfactual_breaking']} breaking, {edge_a['counterfactual_compatible']} compatible | Field+Rules missed: {edge_a['field_occ_missed_count']} ({edge_a['predicanvas_caught_of_those']}/{edge_a['field_occ_missed_count']} caught by Read-Tracked; breakdown={edge_a['field_missed_by_cause']})",
      "| Policy | Precision | Recall | F1 | False-Flag | Silent-Break |",
      "|---|---:|---:|---:|---:|---:|",
  ]
  for key, _, _, disp in SUITE1_CONFIGS:
    r = s1a[key]
    lines.append(f"| {disp} | {_f(r['precision'])} | {_f(r['recall'])} | {_f(r['f1'])} | {_fp(r['false_flag_rate'])} | {r['silent_break_rate']*100:.1f}% |")

  lines.extend([
      "",
      "## Suite 1B: Planner B — Full Transitive Topological Relayout (n=100, Zero Retuning)",
      f"Counterfactual labels: {edge_b['counterfactual_breaking']} breaking, {edge_b['counterfactual_compatible']} compatible | Field+Rules missed: {edge_b['field_occ_missed_count']} ({edge_b['predicanvas_caught_of_those']}/{edge_b['field_occ_missed_count']} caught by Read-Tracked; breakdown={edge_b['field_missed_by_cause']})",
      "| Policy | Precision | Recall | F1 | False-Flag | Silent-Break |",
      "|---|---:|---:|---:|---:|---:|",
  ])
  for key, _, _, disp in SUITE1_CONFIGS:
    r = s1b[key]
    lines.append(f"| {disp} | {_f(r['precision'])} | {_f(r['recall'])} | {_f(r['f1'])} | {_fp(r['false_flag_rate'])} | {r['silent_break_rate']*100:.1f}% |")

  lines.extend([
      "",
      "## Suite 2B: Global Topological Relayout at 2500ms Latency",
      "| Policy | Blocked % | Survival % | Goal Attainment % | Wasted Re-Plan % | Silent Break % |",
      "|---|---:|---:|---:|---:|---:|",
  ])
  for key, _, _, disp in LATENCY_CONFIGS:
    r = sweep_global[key]["2500"]
    lines.append(f"| {disp} | {r['human_blocked_pct']:.1f}% | {r['human_edit_survival_pct']:.1f}% | {r['goal_attainment_pct']:.1f}% | {r['wasted_replan_pct']:.1f}% | {r['silent_break_rate']*100:.1f}% |")

  lines.extend([
      "",
      "## Suite 3: Rule-Bound Card Sorting (No Eviction, n=40/policy)",
      "| Policy | Goal Attainment % | Violations/Commit | Applied % | Repaired % | Partial % | Aborted % | Avg Blocked (ms) |",
      "|---|---:|---:|---:|---:|---:|---:|---:|",
  ])
  for key, r in sorting.items():
    lines.append(f"| {r['label']} | {r['goal_attainment_pct']:.1f}% | {r['violations_per_commit']:.3f} | {r['applied_pct']:.1f}% | {r['repaired_pct']:.1f}% | {r['partial_pct']:.1f}% | {r['aborted_pct']:.1f}% | {r['avg_human_blocked_ms']:.1f} |")

  lines.extend([
      "",
      "## Suite 4: Dynamic Read-Tracked ROI Payload vs. Fixed 2-Hop",
      "| Planner | Board Nodes | Tracked Nodes | Tracked Edges | Read-Tracked Saved % | Fixed 2-Hop Saved % |",
      "|---|---:|---:|---:|---:|---:|",
  ])
  for row in roi_rows:
    lines.append(f"| {row['planner']} | {row['total_nodes']} | {row['read_tracked_nodes']} | {row['read_tracked_edges']} | {row['read_tracked_saved_pct']:.1f}% | {row['fixed_2hop_saved_pct']:.1f}% |")

  lines.extend([
      "",
      "## Suite 5: Read-Set Elicitation Tradeoffs on Global Topo Subset (n=50)",
      "| Mechanism | Extra Probes | Precision | Recall | F1 | False-Flag | Silent-Break |",
      "|---|---:|---:|---:|---:|---:|---:|",
  ])
  for row in elicit_rows:
    lines.append(f"| {row['mechanism']} | {row['avg_extra_probes']:.1f} | {row['precision']:.3f} | {row['recall']:.3f} | {row['f1']:.3f} | {row['false_flag_rate']*100:.1f}% | {row['silent_break_rate']*100:.1f}% |")

  (OUT_DIR / "benchmark_summary.md").write_text("\n".join(lines), encoding="utf-8")
  print("\n".join(lines))


if __name__ == "__main__":
  main()
