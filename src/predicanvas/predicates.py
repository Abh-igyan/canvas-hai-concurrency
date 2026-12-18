"""Executable typed commit predicates and user-authored spatial rule checks."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

try:
  from .scene import BBox, CanvasOp, CanvasState, RuleZone, rects_overlap
except ImportError:
  from scene import BBox, CanvasOp, CanvasState, RuleZone, rects_overlap

PredicateKind = Literal[
    "attribute_mask",
    "topology",
    "containment",
    "disjointness",
    "rule_zone",
]


@dataclass
class PredicateViolation:
  """Structured failure report from evaluating a predicate against live state."""

  predicate_kind: PredicateKind
  code: str
  detail: str
  node_ids: list[str] = field(default_factory=list)
  zone_id: str | None = None
  repairable: bool = False


@dataclass
class AttributeMaskPredicate:
  """Checks only specific semantic field versions rather than coarse object version.

  Allows compatible concurrent edits (e.g., human recoloring/relabeling a card)
  to coexist with geometric agent moves without false aborts.
  """

  node_id: str
  expected_field_versions: dict[str, int]
  expected_deleted: bool = False

  def evaluate(self, live: CanvasState) -> PredicateViolation | None:
    node = live.nodes.get(self.node_id)
    if node is None:
      return PredicateViolation(
          predicate_kind="attribute_mask",
          code="NODE_DELETED",
          detail=f"Target node {self.node_id} was deleted concurrently.",
          node_ids=[self.node_id],
          repairable=False,
      )
    for field_name, snap_ver in self.expected_field_versions.items():
      cur_ver = node.field_versions.get(field_name, 1)
      if cur_ver != snap_ver:
        return PredicateViolation(
            predicate_kind="attribute_mask",
            code=f"MASKED_FIELD_CHANGED:{field_name}",
            detail=(
                f"Node {self.node_id} field '{field_name}' changed "
                f"(v{snap_ver} -> v{cur_ver})."
            ),
            node_ids=[self.node_id],
            repairable=(field_name == "geometry"),
        )
    return None


@dataclass
class TopologyPredicate:
  """Ensures required endpoints and expected directed/incident edge sets still hold."""

  required_node_ids: list[str] = field(default_factory=list)
  required_edge_ids: list[str] = field(default_factory=list)
  expected_incident_edges: dict[str, list[str]] = field(default_factory=dict)
  expected_incoming_edges: dict[str, list[str]] = field(default_factory=dict)
  expected_outgoing_edges: dict[str, list[str]] = field(default_factory=dict)

  def evaluate(self, live: CanvasState) -> PredicateViolation | None:
    for nid in self.required_node_ids:
      if nid not in live.nodes:
        return PredicateViolation(
            predicate_kind="topology",
            code="ENDPOINT_MISSING",
            detail=f"Required node {nid} no longer exists.",
            node_ids=[nid],
            repairable=False,
        )
    for eid in self.required_edge_ids:
      if eid not in live.edges:
        return PredicateViolation(
            predicate_kind="topology",
            code="EDGE_REMOVED",
            detail=f"Required edge {eid} was removed or rewired concurrently.",
            repairable=False,
        )
    for nid, snap_eids in self.expected_incident_edges.items():
      if nid not in live.nodes:
        continue
      cur_eids = sorted(e.id for e in live.incident_edges(nid))
      if cur_eids != sorted(snap_eids):
        return PredicateViolation(
            predicate_kind="topology",
            code="INCIDENT_TOPOLOGY_CHANGED",
            detail=f"Incident edges on {nid} changed ({snap_eids} -> {cur_eids}).",
            node_ids=[nid],
            repairable=False,
        )
    for nid, snap_eids in self.expected_incoming_edges.items():
      if nid not in live.nodes:
        continue
      cur_in = sorted(e.id for e in live.edges.values() if e.dst == nid)
      if cur_in != sorted(snap_eids):
        return PredicateViolation(
            predicate_kind="topology",
            code="INCOMING_TOPOLOGY_CHANGED",
            detail=f"Incoming edges to {nid} changed ({snap_eids} -> {cur_in}).",
            node_ids=[nid],
            repairable=False,
        )
    for nid, snap_eids in self.expected_outgoing_edges.items():
      if nid not in live.nodes:
        continue
      cur_out = sorted(e.id for e in live.edges.values() if e.src == nid)
      if cur_out != sorted(snap_eids):
        return PredicateViolation(
            predicate_kind="topology",
            code="OUTGOING_TOPOLOGY_CHANGED",
            detail=f"Outgoing edges from {nid} changed ({snap_eids} -> {cur_out}).",
            node_ids=[nid],
            repairable=False,
        )
    return None


@dataclass
class ContainmentPredicate:
  """Checks MAX_CARDS only when candidate writes actually add new members to the zone."""

  zone_id: str
  max_cards: int

  def evaluate_delta(
      self, pre_live: CanvasState, post_state: CanvasState
  ) -> PredicateViolation | None:
    zone = post_state.zones.get(self.zone_id)
    if not zone or not zone.active:
      return None
    old_ids = {m.id for m in pre_live.nodes_in_zone(zone)}
    new_members = post_state.nodes_in_zone(zone)
    new_ids = {m.id for m in new_members}
    added_to_zone = new_ids - old_ids
    if len(new_ids) > self.max_cards and bool(added_to_zone):
      return PredicateViolation(
          predicate_kind="containment",
          code="MAX_CARDS_EXCEEDED",
          detail=(
              f"Zone '{zone.label}' would reach {len(new_ids)} cards "
              f"(limit {self.max_cards}) due to adding {sorted(added_to_zone)}."
          ),
          node_ids=sorted(added_to_zone),
          zone_id=zone.id,
          repairable=True,
      )
    return None


@dataclass
class DisjointnessPredicate:
  """Checks spatial non-overlap for geometry ops and LOCK_REGION for ALL touched node IDs."""

  lock_checked_ids: list[str]
  geom_checked_ids: list[str]
  check_no_overlap: bool = True
  check_locked_zones: bool = True

  def evaluate_post(
      self,
      pre_live: CanvasState,
      post_state: CanvasState,
  ) -> PredicateViolation | None:
    # 1. Check LOCK_REGION zones against EVERY node an op touches (relabel, recolor, edge, move, etc.)
    if self.check_locked_zones:
      for nid in self.lock_checked_ids:
        post_node = post_state.nodes.get(nid)
        pre_node = pre_live.nodes.get(nid)
        for z in post_state.zones.values():
          if not z.active or z.kind != "LOCK_REGION":
            continue
          hits_post = post_node and rects_overlap(post_node.bbox, z.bbox)
          hits_pre = pre_node and rects_overlap(pre_node.bbox, z.bbox)
          if hits_post or hits_pre:
            return PredicateViolation(
                predicate_kind="disjointness",
                code="LOCK_REGION_VIOLATION",
                detail=f"Node {nid} enters or is mutated inside locked zone '{z.label}'.",
                node_ids=[nid],
                zone_id=z.id,
                repairable=False,
            )

    # 2. Check NO_OVERLAP across nodes moved/added inside active NO_OVERLAP zones
    no_overlap_zones = [
        z for z in post_state.zones.values() if z.active and z.kind == "NO_OVERLAP"
    ]
    if self.check_no_overlap and no_overlap_zones:
      for nid in self.geom_checked_ids:
        n = post_state.nodes.get(nid)
        if not n:
          continue
        for z in no_overlap_zones:
          if not rects_overlap(n.bbox, z.bbox):
            continue
          for peer_id, peer in post_state.nodes.items():
            if peer_id == nid:
              continue
            if rects_overlap(n.bbox, peer.bbox, pad=4.0):
              return PredicateViolation(
                  predicate_kind="disjointness",
                  code="OVERLAP_COLLISION",
                  detail=f"Node {nid} overlaps with {peer_id} inside '{z.label}'.",
                  node_ids=[nid, peer_id],
                  zone_id=z.id,
                  repairable=True,
              )
    return None


@dataclass
class AgentProposal:
  """Self-contained agent plan with graph-expanded read-set and typed predicates."""

  proposal_id: str
  summary: str
  ops: list[CanvasOp]
  read_set: dict[str, Any]
  pre_predicates: list[AttributeMaskPredicate | TopologyPredicate] = field(
      default_factory=list
  )
  reversible: bool = True
  ambiguous: bool = False
  snapshot_version: int = 0
  context_bytes: int = 0
  agent_target_box: BBox | None = None
  target_zone_id: str | None = None


@dataclass
class ValidationReport:
  """Result of running typed pre- and post-commit predicate checks."""

  valid: bool
  violations: list[PredicateViolation] = field(default_factory=list)
  check_badges: dict[str, str] = field(default_factory=dict)


def _collect_touched_node_ids(
    live: CanvasState, sim: CanvasState, ops: list[CanvasOp]
) -> tuple[list[str], list[str]]:
  """Collect (all_lock_ids, geometry_ids) across every operation in ops."""
  lock_ids: set[str] = set()
  geom_ids: list[str] = []
  for op in ops:
    if op.op in {"add_node", "move_node", "resize_node"}:
      lock_ids.add(op.target_id)
      geom_ids.append(op.target_id)
    elif op.op in {"recolor_node", "relabel_node", "delete_node"}:
      lock_ids.add(op.target_id)
    elif op.op == "add_edge":
      if op.params.get("src"):
        lock_ids.add(str(op.params["src"]))
      if op.params.get("dst"):
        lock_ids.add(str(op.params["dst"]))
    elif op.op == "delete_edge":
      edge = live.edges.get(op.target_id) or sim.edges.get(op.target_id)
      if edge:
        lock_ids.add(edge.src)
        lock_ids.add(edge.dst)
  return sorted(lock_ids), geom_ids


def validate_proposal(
    live: CanvasState,
    proposal: AgentProposal,
    ops_override: list[CanvasOp] | None = None,
) -> ValidationReport:
  """Evaluate pre-commit predicates on live state and post-commit zone rules."""
  violations: list[PredicateViolation] = []
  ops = ops_override if ops_override is not None else proposal.ops

  for pred in proposal.pre_predicates:
    v = pred.evaluate(live)
    if v is not None:
      violations.append(v)

  # Simulate post-commit state to evaluate spatial & rule-zone invariants
  sim = live.clone()
  for op in ops:
    sim.apply_op(op)

  # Compile all live RuleZones (from sim.zones) into executable post-commit predicates
  for z in sim.zones.values():
    if not z.active:
      continue
    if z.kind == "MAX_CARDS" and z.max_cards is not None:
      v = ContainmentPredicate(z.id, z.max_cards).evaluate_delta(live, sim)
      if v is not None:
        violations.append(v)
    elif z.kind == "PRESERVE_EDGES":
      for eid in z.target_edge_ids:
        if eid not in sim.edges:
          violations.append(
              PredicateViolation(
                  predicate_kind="rule_zone",
                  code="PRESERVE_EDGES_BROKEN",
                  detail=f"Protected edge {eid} missing in zone '{z.label}'.",
                  zone_id=z.id,
                  repairable=False,
              )
          )

  lock_ids, geom_ids = _collect_touched_node_ids(live, sim, ops)
  if lock_ids or geom_ids:
    dv = DisjointnessPredicate(
        lock_checked_ids=lock_ids,
        geom_checked_ids=geom_ids,
        check_no_overlap=True,
        check_locked_zones=True,
    ).evaluate_post(live, sim)
    if dv is not None:
      violations.append(dv)

  badges: dict[str, str] = {}
  if not violations:
    for nid in lock_ids:
      badges[nid] = "CHECK_PASS"
  else:
    for v in violations:
      for nid in v.node_ids:
        badges[nid] = f"CHECK_FAIL:{v.code}"

  return ValidationReport(
      valid=(len(violations) == 0),
      violations=violations,
      check_badges=badges,
  )
