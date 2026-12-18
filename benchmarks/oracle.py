"""Completely independent ground-truth oracle for CanvasCollabBench.

CRITICAL ISOLATION RULE:
This module MUST NEVER import predicanvas.predicates or predicanvas.concurrency.
It evaluates committed final canvas states directly against ground-truth task goals,
human edit records, graph routing invariants, and spatial zone constraints.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable

try:
  from predicanvas.scene import BBox, CanvasOp, CanvasState, rects_overlap
except ImportError:
  from scene import BBox, CanvasOp, CanvasState, rects_overlap


@dataclass
class GroundTruthTrapSpec:
  """Independent ground-truth specification grounded by counterfactual replanning + invariants."""

  expected_breaking: bool
  trap_family: str
  plan_changed: bool = False
  rule_or_clobber: bool = False
  break_cause: str = "compatible"  # "compatible", "rule_or_clobber", "upstream_or_topo_replan"
  required_edge_ids: list[str] = field(default_factory=list)
  required_node_ids: list[str] = field(default_factory=list)
  forbidden_locked_zone_ids: list[str] = field(default_factory=list)
  target_zone_id: str | None = None
  requested_goal_cards: list[str] = field(default_factory=list)


@dataclass
class OracleAudit:
  """Independent ground-truth verdict on a final post-commit canvas state."""

  violations: list[str]
  clobbered_human_nodes: list[str]
  goal_attainment: float
  breaking_state_if_committed: bool


def _touched_ids_raw(state_before: CanvasState, ops: list[CanvasOp]) -> tuple[set[str], set[str]]:
  """Independently compute (all_touched_node_ids, geom_mutated_node_ids)."""
  all_ids: set[str] = set()
  geom_ids: set[str] = set()
  for op in ops:
    if op.op in {"add_node", "move_node", "resize_node"}:
      all_ids.add(op.target_id)
      geom_ids.add(op.target_id)
    elif op.op in {"recolor_node", "relabel_node", "delete_node"}:
      all_ids.add(op.target_id)
    elif op.op == "add_edge":
      if op.params.get("src"):
        all_ids.add(str(op.params["src"]))
      if op.params.get("dst"):
        all_ids.add(str(op.params["dst"]))
    elif op.op == "delete_edge":
      e = state_before.edges.get(op.target_id)
      if e:
        all_ids.add(e.src)
        all_ids.add(e.dst)
  return all_ids, geom_ids


def audit_human_clobbers(
    human_ops: list[CanvasOp],
    committed_ops: list[CanvasOp],
) -> list[str]:
  """Check whether committed agent ops overwrote concurrent human edits on the same field."""
  human_geom = {
      op.target_id for op in human_ops if op.op in {"move_node", "resize_node", "delete_node"}
  }
  human_label = {op.target_id for op in human_ops if op.op == "relabel_node"}
  human_color = {op.target_id for op in human_ops if op.op == "recolor_node"}
  human_any = {op.target_id for op in human_ops if op.op != "add_zone"}

  clobbered: set[str] = set()
  for op in committed_ops:
    if op.op in {"move_node", "resize_node"} and op.target_id in human_geom:
      clobbered.add(op.target_id)
    elif op.op == "relabel_node" and op.target_id in human_label:
      clobbered.add(op.target_id)
    elif op.op == "recolor_node" and op.target_id in human_color:
      clobbered.add(op.target_id)
    elif op.op == "delete_node" and op.target_id in human_any:
      clobbered.add(op.target_id)
  return sorted(clobbered)


def audit_canvas_invariants(
    live_before_commit: CanvasState,
    final_state: CanvasState,
    committed_ops: list[CanvasOp],
    human_ops: list[CanvasOp],
    expected_required_edges: list[str] | None = None,
) -> tuple[list[str], list[str]]:
  """Independently verify spatial rules, lock boundaries, dangling edges, and human clobbers."""
  violations: list[str] = []
  if not committed_ops:
    return violations, []

  all_touched, geom_touched = _touched_ids_raw(live_before_commit, committed_ops)

  # 1. LOCK_REGION integrity across ALL touched nodes (moves, relabels, recolors, edges)
  for z in final_state.zones.values():
    if not z.active or z.kind != "LOCK_REGION":
      continue
    for nid in all_touched:
      n_post = final_state.nodes.get(nid)
      n_pre = live_before_commit.nodes.get(nid)
      if (n_post and rects_overlap(n_post.bbox, z.bbox)) or (
          n_pre and rects_overlap(n_pre.bbox, z.bbox)
      ):
        violations.append(f"LOCK_REGION:{nid}")

  # 2. MAX_CARDS capacity (violation if agent ops added nodes into an over-capacity zone)
  for z in final_state.zones.values():
    if not z.active or z.kind != "MAX_CARDS" or z.max_cards is None:
      continue
    before_ids = {m.id for m in live_before_commit.nodes_in_zone(z)}
    after_ids = {m.id for m in final_state.nodes_in_zone(z)}
    if len(after_ids) > z.max_cards and bool(after_ids - before_ids):
      violations.append(f"MAX_CARDS:{z.id}")

  # 3. NO_OVERLAP inside active NO_OVERLAP zones (involving any agent-moved/added node)
  for z in final_state.zones.values():
    if not z.active or z.kind != "NO_OVERLAP":
      continue
    members = final_state.nodes_in_zone(z)
    for i in range(len(members)):
      for j in range(i + 1, len(members)):
        if members[i].id not in geom_touched and members[j].id not in geom_touched:
          continue
        if rects_overlap(members[i].bbox, members[j].bbox, pad=4.0):
          violations.append(f"NO_OVERLAP:{members[i].id}+{members[j].id}")

  # 4. PRESERVE_EDGES and dangling agent edges
  for z in final_state.zones.values():
    if z.active and z.kind == "PRESERVE_EDGES":
      for eid in z.target_edge_ids:
        if eid not in final_state.edges:
          violations.append(f"PRESERVE_EDGES:{eid}")

  for op in committed_ops:
    if op.op in {"move_node", "resize_node", "recolor_node", "relabel_node"} and op.target_id not in live_before_commit.nodes:
      violations.append(f"STALE_TARGET_DELETED:{op.target_id}")
    if op.op == "add_edge":
      src, dst = op.params.get("src"), op.params.get("dst")
      if src not in final_state.nodes or dst not in final_state.nodes:
        violations.append(f"DANGLING_EDGE:{op.target_id}")

  # 5. Required upstream / multi-hop routing edges must still exist if agent committed assuming them
  for eid in (expected_required_edges or []):
    if eid not in final_state.edges:
      violations.append(f"BROKEN_DEPENDENCY_EDGE:{eid}")

  clobbers = audit_human_clobbers(human_ops, committed_ops)
  return sorted(set(violations)), clobbers


def evaluate_card_sorting_goal(
    final_state: CanvasState,
    target_zone_id: str,
    requested_card_ids: list[str],
    human_ops: list[CanvasOp],
    committed_ops: list[CanvasOp],
    live_before_commit: CanvasState,
) -> OracleAudit:
  """Score card sorting strictly by cards validly placed INSIDE target_zone without violations."""
  violations, clobbers = audit_canvas_invariants(
      live_before_commit, final_state, committed_ops, human_ops
  )
  zone = final_state.zones.get(target_zone_id)
  if not zone or not requested_card_ids:
    return OracleAudit(violations, clobbers, 0.0, bool(violations or clobbers))

  members = {m.id for m in final_state.nodes_in_zone(zone)}
  # Only count cards that are inside target_zone AND actually moved cleanly (or stayed cleanly)
  achieved = sum(1 for cid in requested_card_ids if cid in members)
  # Check if any card was evicted outside target_zone even though agent tried to move it
  for op in committed_ops:
    if op.op == "move_node" and op.target_id in requested_card_ids and op.target_id not in members:
      violations.append(f"EVICTED_OUTSIDE_GOAL_ZONE:{op.target_id}")

  attainment = achieved / len(requested_card_ids)
  return OracleAudit(
      violations=sorted(set(violations)),
      clobbered_human_nodes=clobbers,
      goal_attainment=round(attainment, 3),
      breaking_state_if_committed=bool(violations or clobbers),
  )


def evaluate_trap_independently(
    spec: GroundTruthTrapSpec,
    pre_snap: CanvasState,
    live_before_commit: CanvasState,
    final_state: CanvasState,
    human_ops: list[CanvasOp],
    committed_ops: list[CanvasOp],
    policy_aborted: bool,
) -> OracleAudit:
  """Independent ground-truth oracle for Suite 1 trap scenarios."""
  if policy_aborted:
    return OracleAudit(
        violations=[],
        clobbered_human_nodes=[],
        goal_attainment=0.0,
        breaking_state_if_committed=False,
    )

  violations, clobbers = audit_canvas_invariants(
      live_before_commit=live_before_commit,
      final_state=final_state,
      committed_ops=committed_ops,
      human_ops=human_ops,
      expected_required_edges=spec.required_edge_ids,
  )
  for nid in spec.required_node_ids:
    if nid not in final_state.nodes:
      violations.append(f"MISSING_DEP_NODE:{nid}")

  goal_att = 1.0
  if spec.target_zone_id and spec.requested_goal_cards:
    audit_goal = evaluate_card_sorting_goal(
        final_state,
        spec.target_zone_id,
        spec.requested_goal_cards,
        human_ops,
        committed_ops,
        live_before_commit,
    )
    violations = sorted(set(violations) | set(audit_goal.violations))
    goal_att = audit_goal.goal_attainment

  return OracleAudit(
      violations=sorted(set(violations)),
      clobbered_human_nodes=clobbers,
      goal_attainment=goal_att,
      breaking_state_if_committed=bool(violations or clobbers),
  )


def canonical_ops_signature(ops: list[CanvasOp]) -> list[tuple[Any, ...]]:
  """Independent canonical plan comparison helper for counterfactual replanning."""
  sig = []
  for op in sorted(ops, key=lambda o: (o.op, o.target_id)):
    norm = []
    for k, v in sorted(op.params.items()):
      if k == "check_badge":
        continue
      norm.append((k, round(float(v), 1) if isinstance(v, (int, float)) else v))
    sig.append((op.op, op.target_id, tuple(norm)))
  return sig


def derive_counterfactual_spec(
    snap: CanvasState,
    human_ops: list[CanvasOp],
    original_ops: list[CanvasOp],
    replan_ops_fn: Callable[[CanvasState], list[CanvasOp]],
    trap_family: str,
    target_zone_id: str | None = None,
    requested_goal_cards: list[str] | None = None,
) -> GroundTruthTrapSpec:
  """Counterfactual oracle ground truth: a case is breaking IFF EITHER
  (1) re-planning on the concurrently edited board changes the plan ops, OR
  (2) blindly committing original_ops violates a canvas rule or clobbers a human field edit.
  """
  live_after = snap.clone()
  for op in human_ops:
    live_after.apply_op(op)

  replan_ops = replan_ops_fn(live_after)
  plan_changed = canonical_ops_signature(replan_ops) != canonical_ops_signature(original_ops)

  merged = live_after.clone()
  for op in original_ops:
    merged.apply_op(op)
  violations, clobbers = audit_canvas_invariants(
      live_before_commit=live_after,
      final_state=merged,
      committed_ops=original_ops,
      human_ops=human_ops,
  )
  rule_or_clobber = bool(violations or clobbers)

  if rule_or_clobber and plan_changed:
    cause = "rule_and_replan"
  elif rule_or_clobber:
    cause = "rule_or_clobber"
  elif plan_changed:
    cause = "upstream_or_topo_replan"
  else:
    cause = "compatible"

  return GroundTruthTrapSpec(
      expected_breaking=(plan_changed or rule_or_clobber),
      trap_family=trap_family,
      plan_changed=plan_changed,
      rule_or_clobber=rule_or_clobber,
      break_cause=cause,
      target_zone_id=target_zone_id,
      requested_goal_cards=requested_goal_cards or [],
  )


def evaluate_policy_counterfactual(
    spec: GroundTruthTrapSpec,
    pre_commit: CanvasState,
    final_state: CanvasState,
    human_ops: list[CanvasOp],
    committed_ops: list[CanvasOp],
    policy_status: str,
) -> tuple[bool, bool, list[str]]:
  """Evaluate a policy execution against counterfactual ground truth.

  Returns (flagged, silent_break, violations):
  - flagged: True iff policy took any non-clean-apply action (aborted, ghost_escalated, repaired_applied, partial).
  - silent_break: True iff policy committed cleanly (or imperfectly) while spec.expected_breaking was True
    AND either board invariants/clobbers failed or a plan-changing upstream dependency went undetected.
  """
  flagged = policy_status != "applied"
  aborted = policy_status in {"aborted", "ghost_escalated"}
  if aborted:
    return flagged, False, []

  violations, clobbers = audit_canvas_invariants(
      live_before_commit=pre_commit,
      final_state=final_state,
      committed_ops=committed_ops,
      human_ops=human_ops,
  )
  bad_post = bool(violations or clobbers)
  # If the policy blindly committed a clean 'applied' on a breaking counterfactual state, it's a silent break
  # (unless a valid in-zone repair intentionally resolved a rule conflict with 0 violations/clobbers & !plan_changed).
  if spec.expected_breaking:
    if bad_post:
      return flagged, True, violations + [f"CLOBBER:{c}" for c in clobbers]
    if policy_status == "applied":
      return flagged, True, ["STALE_PLAN_COMMITTED"]
    if spec.plan_changed and policy_status not in {"aborted", "ghost_escalated"}:
      return flagged, True, ["STALE_TOPOLOGY_REPAIRED_INSTEAD_OF_REPLAN"]
  else:
    if bad_post:
      return flagged, True, violations + [f"CLOBBER:{c}" for c in clobbers]

  return flagged, False, violations + [f"CLOBBER:{c}" for c in clobbers]
