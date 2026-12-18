"""Concurrency control policies for concurrent human-agent canvas editing.

Note: This module implements commit routing and policy enforcement ONLY.
Benchmark ground-truth scoring lives in an independent oracle module with zero
imports from predicates.py or concurrency.py.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

try:
  from .predicates import (
      AgentProposal,
      ValidationReport,
      validate_proposal,
  )
  from .scene import BBox, CanvasOp, CanvasState, rects_overlap
except ImportError:
  from predicates import (
      AgentProposal,
      ValidationReport,
      validate_proposal,
  )
  from scene import BBox, CanvasOp, CanvasState, rects_overlap

PolicyName = Literal[
    "turn_based",
    "naive_async",
    "version_check",
    "postcheck_occ",
    "field_occ_rules",
    "bbox_lease",
    "predicanvas",
]


@dataclass
class HumanEditEvent:
  """Concurrent human edit occurring while an agent proposal is in flight."""

  op: CanvasOp
  touched_box: BBox | None = None
  timestamp_ms: float = 0.0


@dataclass
class CommitOutcome:
  """Outcome recorded at commit time (no self-grading)."""

  policy: PolicyName
  status: Literal[
      "applied",
      "repaired_applied",
      "partial",
      "ghost_escalated",
      "aborted",
  ]
  committed_ops: list[CanvasOp] = field(default_factory=list)
  skipped_ops: list[CanvasOp] = field(default_factory=list)
  reason: str = ""
  check_badges: dict[str, str] = field(default_factory=dict)
  repaired: bool = False


def derive_event_box(pre_state: CanvasState, op: CanvasOp) -> BBox | None:
  """Derive a fair spatial footprint directly from the operation itself."""
  if op.op in {"add_zone", "update_zone"}:
    p = op.params
    if "x" in p and "y" in p and "w" in p and "h" in p:
      return BBox(float(p["x"]), float(p["y"]), float(p["w"]), float(p["h"]))
    z = pre_state.zones.get(op.target_id)
    return z.bbox if z else None

  if op.op in {"add_edge", "delete_edge"}:
    edge = pre_state.edges.get(op.target_id)
    src_id = op.params.get("src") or (edge.src if edge else None)
    dst_id = op.params.get("dst") or (edge.dst if edge else None)
    if src_id in pre_state.nodes and dst_id in pre_state.nodes:
      sx, sy = pre_state.nodes[src_id].bbox.center
      dx, dy = pre_state.nodes[dst_id].bbox.center
      return BBox(min(sx, dx), min(sy, dy), max(8.0, abs(dx - sx)), max(8.0, abs(dy - sy)))
    return None

  boxes: list[BBox] = []
  if op.target_id in pre_state.nodes:
    boxes.append(pre_state.nodes[op.target_id].bbox)
  p = op.params
  if "x" in p and "y" in p:
    w = float(p.get("w", pre_state.nodes[op.target_id].w if op.target_id in pre_state.nodes else 150.0))
    h = float(p.get("h", pre_state.nodes[op.target_id].h if op.target_id in pre_state.nodes else 76.0))
    boxes.append(BBox(float(p["x"]), float(p["y"]), w, h))
  if not boxes:
    return None
  x1 = min(b.x for b in boxes)
  y1 = min(b.y for b in boxes)
  x2 = max(b.x2 for b in boxes)
  y2 = max(b.y2 for b in boxes)
  return BBox(x1, y1, x2 - x1, y2 - y1)


def compute_proposal_boxes(state: CanvasState, proposal: AgentProposal) -> list[BBox]:
  """Compute 2D bounding boxes of target nodes + destination rects for BBoxLease."""
  boxes: list[BBox] = []
  if proposal.agent_target_box is not None:
    boxes.append(proposal.agent_target_box)
  for nid in proposal.read_set.get("direct_target_ids", proposal.read_set.get("node_ids", [])):
    if nid in state.nodes:
      boxes.append(state.nodes[nid].bbox)
  for op in proposal.ops:
    if op.target_id in state.nodes:
      boxes.append(state.nodes[op.target_id].bbox)
    p = op.params
    if "x" in p and "y" in p:
      w = float(p.get("w", state.nodes[op.target_id].w if op.target_id in state.nodes else 150.0))
      h = float(p.get("h", state.nodes[op.target_id].h if op.target_id in state.nodes else 76.0))
      boxes.append(BBox(float(p["x"]), float(p["y"]), w, h))
  return boxes


def _slot_candidates_in_zone(zone_bbox: BBox, w: float, h: float) -> list[tuple[float, float]]:
  """Generate non-evicting grid coordinates strictly inside the target zone."""
  pts: list[tuple[float, float]] = []
  cols = max(1, int((zone_bbox.w - 28.0) // (w + 16.0)))
  rows = max(1, int((zone_bbox.h - 48.0) // (h + 14.0)))
  for r in range(rows):
    for c in range(cols):
      tx = zone_bbox.x + 18.0 + c * (w + 16.0)
      ty = zone_bbox.y + 40.0 + r * (h + 14.0)
      cand = BBox(tx, ty, w, h)
      if zone_bbox.contains_box(cand):
        pts.append((tx, ty))
  return pts


def try_local_repair(
    live: CanvasState,
    proposal: AgentProposal,
    report: ValidationReport,
) -> tuple[list[CanvasOp], list[CanvasOp], ValidationReport, bool] | None:
  """Intent-preserving local repair without evicting outside the requested target zone.

  Returns (accepted_ops, skipped_ops, validation_report, is_partial) or None if nothing fits.
  """
  if not report.violations:
    return None
  # Hard global failures (deleted node, topology break, lock violation) cannot auto-repair
  hard_codes = {
      "NODE_DELETED",
      "ENDPOINT_MISSING",
      "EDGE_REMOVED",
      "INCIDENT_TOPOLOGY_CHANGED",
      "INCOMING_TOPOLOGY_CHANGED",
      "OUTGOING_TOPOLOGY_CHANGED",
      "LOCK_REGION_VIOLATION",
      "PRESERVE_EDGES_BROKEN",
  }
  if any(v.code in hard_codes for v in report.violations):
    return None

  human_moved_ids = {
      nid
      for v in report.violations
      if v.code == "MASKED_FIELD_CHANGED:geometry"
      for nid in v.node_ids
  }
  target_zone = (
      live.zones.get(proposal.target_zone_id)
      if proposal.target_zone_id
      else None
  )

  repaired_ops: list[CanvasOp] = []
  skipped_ops: list[CanvasOp] = []
  sim = live.clone()

  for op in proposal.ops:
    if op.op == "move_node" and op.target_id in human_moved_ids:
      skipped_ops.append(op)
      continue

    if op.op not in {"move_node", "add_node"}:
      if op.op == "add_edge":
        src, dst = op.params.get("src"), op.params.get("dst")
        if src not in sim.nodes or dst not in sim.nodes:
          skipped_ops.append(op)
          continue
      repaired_ops.append(op)
      sim.apply_op(op)
      continue

    base_x = float(op.params["x"])
    base_y = float(op.params["y"])
    w = float(
        op.params.get(
            "w",
            sim.nodes[op.target_id].w if op.target_id in sim.nodes else 150.0,
        )
    )
    h = float(
        op.params.get(
            "h",
            sim.nodes[op.target_id].h if op.target_id in sim.nodes else 76.0,
        )
    )

    if target_zone is not None:
      # NEVER evict outside the target zone; search strictly inside target_zone.bbox!
      candidate_coords = [(base_x, base_y)] + _slot_candidates_in_zone(
          target_zone.bbox, w, h
      )
    else:
      candidate_coords = [(base_x, base_y)]
      for step in (1, 2, 3):
        d = step * 92.0
        dx = step * 168.0
        candidate_coords.extend([
            (max(20.0, base_x), max(20.0, base_y + d)),
            (max(20.0, base_x + dx), max(20.0, base_y)),
            (max(20.0, base_x), max(20.0, base_y - d)),
            (max(20.0, base_x - dx), max(20.0, base_y)),
        ])

    found_op = None
    for cx_pos, cy_pos in candidate_coords:
      cand_box = BBox(cx_pos, cy_pos, w, h)
      if target_zone is not None and not target_zone.bbox.contains_box(cand_box):
        continue

      # Never move into/within a LOCK_REGION
      pre_n = sim.nodes.get(op.target_id)
      hits_lock = any(
          z.active
          and z.kind == "LOCK_REGION"
          and (
              rects_overlap(cand_box, z.bbox)
              or (pre_n and rects_overlap(pre_n.bbox, z.bbox))
          )
          for z in sim.zones.values()
      )
      if hits_lock:
        continue

      # Check NO_OVERLAP inside active NO_OVERLAP zones (or target zone)
      trial_sim = sim.clone()
      cand_params = dict(op.params)
      cand_params["x"] = cx_pos
      cand_params["y"] = cy_pos
      cand_op = CanvasOp(
          op=op.op, target_id=op.target_id, actor=op.actor, params=cand_params
      )
      trial_sim.apply_op(cand_op)

      no_ov_zones = [
          z for z in trial_sim.zones.values()
          if z.active and z.kind == "NO_OVERLAP" and rects_overlap(cand_box, z.bbox)
      ]
      if no_ov_zones and any(
          pid != op.target_id and rects_overlap(cand_box, p.bbox, pad=4.0)
          for pid, p in trial_sim.nodes.items()
      ):
        continue

      # Check MAX_CARDS delta: fail only if placing this node overfills a zone
      exceeds_zone = False
      for z in trial_sim.zones.values():
        if z.active and z.kind == "MAX_CARDS" and z.max_cards is not None:
          old_m = {m.id for m in sim.nodes_in_zone(z)}
          new_m = {m.id for m in trial_sim.nodes_in_zone(z)}
          if len(new_m) > z.max_cards and bool(new_m - old_m):
            exceeds_zone = True
            break
      if exceeds_zone:
        continue

      found_op = cand_op
      sim = trial_sim
      break

    if found_op is not None:
      repaired_ops.append(found_op)
    else:
      # Leave unplaceable op untouched in its original place instead of evicting!
      skipped_ops.append(op)

  if not repaired_ops:
    return None

  # Validate remaining repaired_ops without predicates on skipped human-moved nodes
  skipped_targets = {o.target_id for o in skipped_ops}
  filtered_proposal = AgentProposal(
      proposal_id=proposal.proposal_id,
      summary=proposal.summary,
      ops=repaired_ops,
      read_set=proposal.read_set,
      pre_predicates=[
          p
          for p in proposal.pre_predicates
          if not (hasattr(p, "node_id") and getattr(p, "node_id") in skipped_targets)
      ],
      reversible=proposal.reversible,
      ambiguous=proposal.ambiguous,
      snapshot_version=proposal.snapshot_version,
      context_bytes=proposal.context_bytes,
      target_zone_id=proposal.target_zone_id,
  )
  new_report = validate_proposal(live, filtered_proposal, ops_override=repaired_ops)
  if not new_report.valid:
    return None

  # It is partial if any requested card could not be placed in target_zone
  is_partial = bool(skipped_ops) and (
      proposal.target_zone_id is not None or any(o.target_id not in human_moved_ids for o in skipped_ops)
  )
  badge_val = "CHECK_PARTIAL" if is_partial else "CHECK_REPAIRED"
  new_report.check_badges = {k: badge_val for k in new_report.check_badges}
  return repaired_ops, skipped_ops, new_report, is_partial


def _post_merge_zones_valid(pre_live: CanvasState, ops: list[CanvasOp]) -> tuple[bool, str]:
  """Independent post-merge zone-rule check for the PostCheck-OCC baseline."""
  sim = pre_live.clone()
  lock_ids: set[str] = set()
  geom_ids: set[str] = set()
  for op in ops:
    if op.op in {"add_node", "move_node", "resize_node"}:
      lock_ids.add(op.target_id)
      geom_ids.add(op.target_id)
    elif op.op in {"recolor_node", "relabel_node", "delete_node"}:
      lock_ids.add(op.target_id)
    elif op.op == "add_edge":
      lock_ids.update(str(x) for x in (op.params.get("src"), op.params.get("dst")) if x)
    elif op.op == "delete_edge":
      e = pre_live.edges.get(op.target_id)
      if e:
        lock_ids.update((e.src, e.dst))
    sim.apply_op(op)

  for z in sim.zones.values():
    if not z.active:
      continue
    if z.kind == "MAX_CARDS" and z.max_cards is not None:
      old_ids = {m.id for m in pre_live.nodes_in_zone(z)}
      new_ids = {m.id for m in sim.nodes_in_zone(z)}
      if len(new_ids) > z.max_cards and bool(new_ids - old_ids):
        return False, f"MAX_CARDS:{z.id}"
    elif z.kind == "PRESERVE_EDGES":
      for eid in z.target_edge_ids:
        if eid not in sim.edges:
          return False, f"PRESERVE_EDGES:{eid}"
    elif z.kind == "LOCK_REGION":
      for nid in lock_ids:
        pn = sim.nodes.get(nid)
        on = pre_live.nodes.get(nid)
        if (pn and rects_overlap(pn.bbox, z.bbox)) or (on and rects_overlap(on.bbox, z.bbox)):
          return False, f"LOCK_REGION:{nid}"
    elif z.kind == "NO_OVERLAP":
      for nid in geom_ids:
        n = sim.nodes.get(nid)
        if not n or not rects_overlap(n.bbox, z.bbox):
          continue
        for pid, peer in sim.nodes.items():
          if pid != nid and rects_overlap(n.bbox, peer.bbox, pad=4.0):
            return False, f"NO_OVERLAP:{nid}+{pid}"
  return True, ""


def commit_proposal(
    live: CanvasState,
    proposal: AgentProposal,
    policy: PolicyName,
    concurrent_events: list[HumanEditEvent] | None = None,
    snapshot_state: CanvasState | None = None,
    interactive_ghost: bool = False,
) -> CommitOutcome:
  """Execute commit validation & state update under the requested policy."""
  events = concurrent_events or []

  def _apply_ops(
      ops: list[CanvasOp],
      status_val: Literal["applied", "repaired_applied", "partial"],
      reason: str,
      badges: dict[str, str],
      skipped: list[CanvasOp] | None = None,
      repaired_flag: bool = False,
  ) -> CommitOutcome:
    for op in ops:
      live.apply_op(op)
      if op.target_id in live.nodes and op.target_id in badges:
        live.nodes[op.target_id].check_badge = badges[op.target_id]
    return CommitOutcome(
        policy=policy,
        status=status_val,
        committed_ops=ops,
        skipped_ops=skipped or [],
        reason=reason,
        check_badges=badges,
        repaired=repaired_flag,
    )

  if policy == "turn_based":
    return _apply_ops(
        proposal.ops,
        "applied",
        "Turn-based sequential commit (human input blocked during inference).",
        {op.target_id: "CHECK_PASS" for op in proposal.ops},
    )

  if policy == "naive_async":
    return _apply_ops(
        proposal.ops,
        "applied",
        "Naive async direct commit (no concurrency checks).",
        {},
    )

  if policy in {"version_check", "postcheck_occ"}:
    direct_nodes = proposal.read_set.get(
        "direct_target_ids", proposal.read_set.get("node_ids", [])
    )
    snap_vers = proposal.read_set.get("node_versions", {})
    for nid in direct_nodes:
      cur = live.nodes.get(nid)
      if cur is None or cur.version != snap_vers.get(nid):
        return CommitOutcome(
            policy=policy,
            status="aborted",
            reason=f"{policy} OCC abort: node {nid} version changed.",
        )
    for eid, ever in proposal.read_set.get("direct_edge_versions", {}).items():
      cur_e = live.edges.get(eid)
      if cur_e is None or cur_e.version != ever:
        return CommitOutcome(
            policy=policy,
            status="aborted",
            reason=f"{policy} OCC abort: edge {eid} version changed.",
        )
    if policy == "postcheck_occ":
      ok, z_reason = _post_merge_zones_valid(live, proposal.ops)
      if not ok:
        return CommitOutcome(
            policy=policy,
            status="aborted",
            reason=f"PostCheck-OCC abort: post-merge rule violation ({z_reason}).",
        )
    return _apply_ops(
        proposal.ops,
        "applied",
        f"{policy} passed.",
        {op.target_id: "VER_OK" for op in proposal.ops},
    )

  if policy == "field_occ_rules":
    direct_fields = proposal.read_set.get("direct_dep_fields", {})
    direct_nodes = proposal.read_set.get("direct_target_ids", [])
    snap_fv = proposal.read_set.get("field_versions", {})
    for nid in direct_nodes:
      cur = live.nodes.get(nid)
      if cur is None:
        return CommitOutcome(
            policy=policy,
            status="aborted",
            reason=f"Field-OCC abort: target node {nid} deleted.",
        )
      fields_to_check = direct_fields.get(nid, ["geometry"])
      expected_node_fv = snap_fv.get(nid, {})
      for f in fields_to_check:
        if cur.field_versions.get(f, 1) != expected_node_fv.get(f, 1):
          return CommitOutcome(
              policy=policy,
              status="aborted",
              reason=f"Field-OCC abort: target node {nid}.{f} changed.",
          )
    for eid, ever in proposal.read_set.get("direct_edge_versions", {}).items():
      cur_e = live.edges.get(eid)
      if cur_e is None or cur_e.version != ever:
        return CommitOutcome(
            policy=policy,
            status="aborted",
            reason=f"Field-OCC abort: direct edge {eid} changed.",
        )
    for op in proposal.ops:
      if op.op == "add_edge":
        src, dst = op.params.get("src"), op.params.get("dst")
        if src not in live.nodes or dst not in live.nodes:
          return CommitOutcome(
              policy=policy,
              status="aborted",
              reason=f"Field-OCC abort: dangling edge {op.target_id}.",
          )
    ok, z_reason = _post_merge_zones_valid(live, proposal.ops)
    if not ok:
      return CommitOutcome(
          policy=policy,
          status="aborted",
          reason=f"Field-OCC+Rules abort: post-merge rule violation ({z_reason}).",
      )
    return _apply_ops(
        proposal.ops,
        "applied",
        "Field-Versions + Post-Rules passed.",
        {op.target_id: "VER_OK" for op in proposal.ops},
    )

  if policy == "bbox_lease":
    base_for_box = snapshot_state if snapshot_state is not None else live
    lease_boxes = compute_proposal_boxes(base_for_box, proposal)
    for lb in lease_boxes:
      padded = lb.pad(12.0)
      for ev in events:
        tbox = ev.touched_box if ev.touched_box is not None else derive_event_box(base_for_box, ev.op)
        if tbox is not None and rects_overlap(padded, tbox):
          return CommitOutcome(
              policy=policy,
              status="aborted",
              reason=f"BBoxLease abort: human edit {ev.op.target_id} overlapped 2D lease box.",
          )
    return _apply_ops(
        proposal.ops,
        "applied",
        "BBoxLease passed (no concurrent 2D overlap inside lease box).",
        {op.target_id: "BBOX_OK" for op in proposal.ops},
    )

  # policy == "predicanvas"
  report = validate_proposal(live, proposal)
  if report.valid:
    if proposal.ambiguous and interactive_ghost:
      return CommitOutcome(
          policy=policy,
          status="ghost_escalated",
          committed_ops=[],
          skipped_ops=proposal.ops,
          reason="Predicates passed; surfaced on Ghost Layer because proposal is marked ambiguous.",
          check_badges=report.check_badges,
      )
    return _apply_ops(
        proposal.ops,
        "applied",
        "All typed spatial & topology predicates passed; auto-applied reversible commit.",
        report.check_badges,
    )

  repaired = try_local_repair(live, proposal, report)
  if repaired is not None:
    rep_ops, skipped_ops, rep_report, is_partial = repaired
    if is_partial:
      skipped_ids = ", ".join(o.target_id for o in skipped_ops)
      return _apply_ops(
          rep_ops,
          "partial",
          f"Partially applied ({len(rep_ops)}/{len(proposal.ops)} ops); skipped [{skipped_ids}] due to concurrent zone capacity/conflict (left untouched).",
          rep_report.check_badges,
          skipped=skipped_ops,
          repaired_flag=True,
      )
    return _apply_ops(
        rep_ops,
        "repaired_applied",
        "Repaired benign spatial drift locally inside target region without re-calling planner.",
        rep_report.check_badges,
        skipped=skipped_ops,
        repaired_flag=True,
    )

  reasons = "; ".join(v.code for v in report.violations)
  if interactive_ghost:
    return CommitOutcome(
        policy=policy,
        status="ghost_escalated",
        committed_ops=[],
        skipped_ops=proposal.ops,
        reason=f"Plan invalidated ({reasons}); escalated to Ghost Layer instead of overwriting or evicting.",
        check_badges=report.check_badges,
    )
  return CommitOutcome(
      policy=policy,
      status="aborted",
      reason=f"Typed predicate abort: {reasons}",
      check_badges=report.check_badges,
  )
