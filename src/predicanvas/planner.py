"""Shared canvas planners using dynamic read-set tracking (STM-style) and fixed-hop baselines."""

from __future__ import annotations

from collections import deque
from typing import Any, Callable, Literal

try:
  from .predicates import (
      AgentProposal,
      AttributeMaskPredicate,
      TopologyPredicate,
  )
  from .scene import (
      BBox,
      CanvasOp,
      CanvasState,
      ReadLog,
      TrackedCanvasView,
      expand_graph_read_set,
      rects_overlap,
      serialize_full_scene,
      serialize_read_log_roi,
      serialize_roi_graph,
  )
except ImportError:
  from predicates import (
      AgentProposal,
      AttributeMaskPredicate,
      TopologyPredicate,
  )
  from scene import (
      BBox,
      CanvasOp,
      CanvasState,
      ReadLog,
      TrackedCanvasView,
      expand_graph_read_set,
      rects_overlap,
      serialize_full_scene,
      serialize_read_log_roi,
      serialize_roi_graph,
  )

PlannerMode = Literal["local", "global_topo"]


def _plan_signature(ops: list[CanvasOp]) -> list[tuple[Any, ...]]:
  """Canonical comparable plan signature used by perturbation probing & tests."""
  sig = []
  for op in sorted(ops, key=lambda o: (o.op, o.target_id)):
    norm_params = []
    for k, v in sorted(op.params.items()):
      if k == "check_badge":
        continue
      norm_params.append((k, round(float(v), 1) if isinstance(v, (int, float)) else v))
    sig.append((op.op, op.target_id, tuple(norm_params)))
  return sig


def _compile_read_tracked_proposal(
    snapshot: CanvasState,
    view: TrackedCanvasView,
    proposal_id: str,
    summary: str,
    direct_targets: list[str],
    ops: list[CanvasOp],
    dep_fields: dict[str, list[str]] | None = None,
    direct_edge_ids: list[str] | None = None,
    ambiguous: bool = False,
    target_zone_id: str | None = None,
    enforce_read_topology: bool = True,
) -> AgentProposal:
  """Compile ONLY the fields, nodes, and directed edges logged in view.log into predicates."""
  rs = view.to_read_set_dict()
  dep_map = dict(dep_fields or {})
  for nid in direct_targets:
    if nid in snapshot.nodes and nid not in dep_map:
      dep_map[nid] = sorted(view.log.node_fields_read.get(nid, {"geometry"}))

  rs["direct_target_ids"] = list(direct_targets)
  rs["direct_dep_fields"] = dep_map
  rs["direct_edge_versions"] = {
      eid: snapshot.edges[eid].version
      for eid in (direct_edge_ids or [])
      if eid in snapshot.edges
  }

  pre_preds: list[AttributeMaskPredicate | TopologyPredicate] = []
  # For target_zone card sorting, non-target occupancy collisions inside zones are repairable via
  # try_local_repair rather than hard-aborted on individual occupant geometry reads.
  mask_nodes = (
      sorted(direct_targets)
      if not enforce_read_topology
      else sorted(set(direct_targets) | set(view.log.node_fields_read.keys()))
  )
  for nid in mask_nodes:
    if nid not in snapshot.nodes:
      continue
    fields = set(dep_map.get(nid, [])) | (
        view.log.node_fields_read.get(nid, set()) if enforce_read_topology else set()
    )
    if not fields:
      fields = {"geometry"}
    expected_fv = {
        f: snapshot.nodes[nid].field_versions.get(f, 1) for f in sorted(fields)
    }
    pre_preds.append(
        AttributeMaskPredicate(node_id=nid, expected_field_versions=expected_fv)
    )

  if enforce_read_topology:
    req_nodes = sorted(
        nid for nid in (view.log.node_exists_checked | set(direct_targets)) if nid in snapshot.nodes
    )
    req_edges = sorted(set(view.log.edges_read.keys()) | set(direct_edge_ids or []))
    if (
        req_nodes
        or req_edges
        or view.log.incoming_edge_queries
        or view.log.outgoing_edge_queries
        or view.log.incident_edge_queries
    ):
      pre_preds.append(
          TopologyPredicate(
              required_node_ids=req_nodes,
              required_edge_ids=req_edges,
              expected_incoming_edges=dict(view.log.incoming_edge_queries),
              expected_outgoing_edges=dict(view.log.outgoing_edge_queries),
              expected_incident_edges=dict(view.log.incident_edge_queries),
          )
      )
  else:
    req_nodes = [nid for nid in direct_targets if nid in snapshot.nodes]
    if req_nodes:
      pre_preds.append(TopologyPredicate(required_node_ids=req_nodes))

  roi_bytes = len(serialize_read_log_roi(snapshot, view.log))
  return AgentProposal(
      proposal_id=proposal_id,
      summary=summary,
      ops=ops,
      read_set=rs,
      pre_predicates=pre_preds,
      reversible=True,
      ambiguous=ambiguous,
      snapshot_version=snapshot.global_version,
      context_bytes=roi_bytes,
      target_zone_id=target_zone_id,
  )


def _compile_fixed_hop_proposal(
    snapshot: CanvasState,
    proposal_id: str,
    summary: str,
    direct_targets: list[str],
    ops: list[CanvasOp],
    hops: int,
    dep_fields: dict[str, list[str]] | None = None,
    direct_edge_ids: list[str] | None = None,
    ambiguous: bool = False,
    target_zone_id: str | None = None,
) -> AgentProposal:
  """Compile fixed k-hop graph expansion baseline (used only for baseline/ablation runs)."""
  cand_boxes: list[BBox] = []
  for op in ops:
    if "x" in op.params and "y" in op.params:
      w = float(op.params.get("w", snapshot.nodes[op.target_id].w if op.target_id in snapshot.nodes else 150.0))
      h = float(op.params.get("h", snapshot.nodes[op.target_id].h if op.target_id in snapshot.nodes else 76.0))
      cand_boxes.append(BBox(float(op.params["x"]), float(op.params["y"]), w, h))

  rs = expand_graph_read_set(snapshot, direct_targets, candidate_boxes=cand_boxes, hops=hops)
  rs["tracking_mode"] = f"fixed_{hops}hop"
  dep_map = {
      nid: dep_fields.get(nid, ["geometry"]) if dep_fields else ["geometry"]
      for nid in direct_targets
      if nid in snapshot.nodes
  }
  rs["direct_target_ids"] = list(direct_targets)
  rs["direct_dep_fields"] = dep_map
  rs["direct_edge_versions"] = {
      eid: snapshot.edges[eid].version
      for eid in (direct_edge_ids or [])
      if eid in snapshot.edges
  }

  pre_preds: list[AttributeMaskPredicate | TopologyPredicate] = []
  for nid, fields in dep_map.items():
    expected_fv = {f: snapshot.nodes[nid].field_versions.get(f, 1) for f in fields}
    pre_preds.append(AttributeMaskPredicate(node_id=nid, expected_field_versions=expected_fv))

  # Check incident topology on core BFS nodes (< hops distance)
  incident_map: dict[str, list[str]] = {}
  check_core = rs.get("core_node_ids", []) if hops >= 2 else direct_targets
  for nid in check_core:
    if nid in snapshot.nodes:
      incident_map[nid] = sorted(e.id for e in snapshot.incident_edges(nid))

  req_nodes = [nid for nid in rs["node_ids"] if nid in snapshot.nodes]
  req_edges = sorted(set(direct_edge_ids or []) | set(rs["edge_ids"]))
  if req_nodes or req_edges or incident_map:
    pre_preds.append(
        TopologyPredicate(
            required_node_ids=req_nodes,
            required_edge_ids=req_edges,
            expected_incident_edges=incident_map,
        )
    )

  roi_bytes = len(serialize_roi_graph(snapshot, direct_targets, candidate_boxes=cand_boxes, hops=hops))
  return AgentProposal(
      proposal_id=proposal_id,
      summary=summary,
      ops=ops,
      read_set=rs,
      pre_predicates=pre_preds,
      reversible=True,
      ambiguous=ambiguous,
      snapshot_version=snapshot.global_version,
      context_bytes=roi_bytes,
      target_zone_id=target_zone_id,
  )


def plan_local_flowchart_relayout(
    snapshot: CanvasState,
    target_node_ids: list[str] | None = None,
    proposal_id: str = "flow-local-relayout",
    hops_override: int | None = None,
) -> AgentProposal:
  """Planner A: Local relayout inspecting ONLY seeds + direct 1-hop incoming edges."""
  view = TrackedCanvasView(snapshot)
  seeds = [nid for nid in (target_node_ids or view.all_node_ids()) if view.has_node(nid)]
  if not seeds:
    return _compile_read_tracked_proposal(snapshot, view, proposal_id, "No-op relayout", [], [])

  seed_set = set(seeds)
  # Query ONLY direct incoming edges on seeds (never walks >=2 hops upstream)
  internal_edges: list[tuple[str, str, str]] = []
  direct_upstream_boxes: list[BBox] = []
  for s in seeds:
    for e in view.read_incoming_edges(s):
      if e.src in seed_set:
        internal_edges.append((e.id, e.src, e.dst))
      else:
        ub = view.read_bbox(e.src)
        if ub is not None:
          direct_upstream_boxes.append(ub)

  tier: dict[str, int] = {nid: 0 for nid in seeds}
  for _ in range(len(seeds)):
    for _, src, dst in internal_edges:
      tier[dst] = max(tier[dst], tier[src] + 1)

  by_tier: dict[int, list[str]] = {}
  for nid, t in tier.items():
    by_tier.setdefault(t, []).append(nid)

  base_x = (
      max(b.x2 + 70.0 for b in direct_upstream_boxes)
      if direct_upstream_boxes
      else 80.0
  )

  locked_zones = view.read_zones_of_kind("LOCK_REGION")
  ops: list[CanvasOp] = []
  for t, nids in sorted(by_tier.items()):
    for idx, nid in enumerate(sorted(nids)):
      nb = view.read_bbox(nid)
      if nb is None:
        continue
      if any(rects_overlap(nb, z.bbox) for z in locked_zones):
        continue
      ops.append(
          CanvasOp(
              op="move_node",
              target_id=nid,
              actor="agent",
              params={"x": base_x + t * 230.0, "y": 100.0 + idx * 120.0},
          )
      )

  direct_edge_ids = [eid for eid, _, _ in internal_edges]
  if hops_override is not None:
    return _compile_fixed_hop_proposal(
        snapshot,
        proposal_id,
        f"Local relayout ({len(ops)} nodes, fixed {hops_override}-hop)",
        seeds,
        ops,
        hops=hops_override,
        direct_edge_ids=direct_edge_ids,
    )
  return _compile_read_tracked_proposal(
      snapshot=snapshot,
      view=view,
      proposal_id=proposal_id,
      summary=f"Local relayout ({len(ops)} nodes, read-tracked)",
      direct_targets=seeds,
      ops=ops,
      direct_edge_ids=direct_edge_ids,
  )


def plan_global_topo_relayout(
    snapshot: CanvasState,
    target_node_ids: list[str] | None = None,
    proposal_id: str = "flow-global-topo",
    hops_override: int | None = None,
) -> AgentProposal:
  """Planner B: Full transitive topological DAG layout computing global longest-path rank.

  Walks incoming edges arbitrarily deep up the DAG from seeds; Read-Tracking captures the
  exact transitive ancestor subgraph with zero hop tuning.
  """
  view = TrackedCanvasView(snapshot)
  seeds = [nid for nid in (target_node_ids or view.all_node_ids()) if view.has_node(nid)]
  if not seeds:
    return _compile_read_tracked_proposal(snapshot, view, proposal_id, "No-op topo relayout", [], [])

  # Walk full upstream ancestor DAG through TrackedCanvasView
  visited: set[str] = set(seeds)
  queue: deque[str] = deque(seeds)
  dag_edges: dict[str, tuple[str, str]] = {}
  parents: dict[str, set[str]] = {}
  children: dict[str, set[str]] = {}

  while queue:
    cur = queue.popleft()
    for e in view.read_incoming_edges(cur):
      dag_edges[e.id] = (e.src, e.dst)
      parents.setdefault(e.dst, set()).add(e.src)
      children.setdefault(e.src, set()).add(e.dst)
      if e.src not in visited and view.has_node(e.src):
        visited.add(e.src)
        queue.append(e.src)

  # Compute global critical-path rank from roots over the full visited DAG
  global_rank: dict[str, int] = {nid: 0 for nid in visited}
  for _ in range(len(visited)):
    changed = False
    for eid, (src, dst) in dag_edges.items():
      if global_rank[dst] < global_rank[src] + 1:
        global_rank[dst] = global_rank[src] + 1
        changed = True
    if not changed:
      break

  by_rank: dict[int, list[str]] = {}
  for nid in seeds:
    by_rank.setdefault(global_rank[nid], []).append(nid)

  locked_zones = view.read_zones_of_kind("LOCK_REGION")
  ops: list[CanvasOp] = []
  for r, nids in sorted(by_rank.items()):
    for idx, nid in enumerate(sorted(nids)):
      nb = view.read_bbox(nid)
      if nb is None:
        continue
      if any(rects_overlap(nb, z.bbox) for z in locked_zones):
        continue
      ops.append(
          CanvasOp(
              op="move_node",
              target_id=nid,
              actor="agent",
              params={"x": 80.0 + r * 205.0, "y": 100.0 + idx * 120.0},
          )
      )

  seed_set = set(seeds)
  direct_edge_ids = [eid for eid, (s, d) in dag_edges.items() if s in seed_set and d in seed_set]
  if hops_override is not None:
    return _compile_fixed_hop_proposal(
        snapshot,
        proposal_id,
        f"Global DAG relayout ({len(ops)} nodes, fixed {hops_override}-hop)",
        seeds,
        ops,
        hops=hops_override,
        direct_edge_ids=direct_edge_ids,
    )
  return _compile_read_tracked_proposal(
      snapshot=snapshot,
      view=view,
      proposal_id=proposal_id,
      summary=f"Global DAG relayout ({len(ops)} nodes, read-tracked)",
      direct_targets=seeds,
      ops=ops,
      direct_edge_ids=direct_edge_ids,
  )


def plan_flowchart_relayout(
    snapshot: CanvasState,
    target_node_ids: list[str] | None = None,
    proposal_id: str = "flow-relayout",
    mode: PlannerMode = "local",
    hops_override: int | None = None,
    hops: int | None = None,
) -> AgentProposal:
  """Dispatch to Local or Global Topological relayout (supports legacy hops arg for ablations)."""
  effective_hops = hops_override if hops_override is not None else hops
  if mode == "global_topo":
    return plan_global_topo_relayout(
        snapshot, target_node_ids=target_node_ids, proposal_id=proposal_id, hops_override=effective_hops
    )
  return plan_local_flowchart_relayout(
      snapshot, target_node_ids=target_node_ids, proposal_id=proposal_id, hops_override=effective_hops
  )


def plan_card_sorting(
    snapshot: CanvasState,
    card_ids: list[str],
    target_zone_id: str,
    proposal_id: str = "card-sort",
    hops_override: int | None = None,
) -> AgentProposal:
  """Place unsorted cards inside target_zone respecting MAX_CARDS and full-box containment."""
  view = TrackedCanvasView(snapshot)
  zone = view.read_zone(target_zone_id)
  if not zone:
    return _compile_read_tracked_proposal(snapshot, view, proposal_id, "Missing zone", [], [], enforce_read_topology=False)

  existing = view.read_nodes_in_zone(target_zone_id)
  existing_ids = {n.id for n in existing}
  capacity_left = (
      max(0, zone.max_cards - len(existing))
      if zone.max_cards is not None
      else len(card_ids)
  )

  chosen_cards = [
      cid for cid in card_ids if view.has_node(cid) and cid not in existing_ids
  ][:capacity_left]

  occupied = [n.bbox for n in existing]
  ops: list[CanvasOp] = []
  col_x = zone.x + 18.0
  cur_y = zone.y + 38.0
  for cid in chosen_cards:
    cb = view.read_bbox(cid)
    if cb is None:
      continue
    placed = False
    for row in range(8):
      for col in range(3):
        tx = col_x + col * (cb.w + 18.0)
        ty = cur_y + row * (cb.h + 16.0)
        cand = BBox(tx, ty, cb.w, cb.h)
        if not zone.bbox.contains_box(cand):
          continue
        if any(rects_overlap(cand, ob, pad=4.0) for ob in occupied):
          continue
        ops.append(
            CanvasOp(
                op="move_node",
                target_id=cid,
                actor="agent",
                params={"x": tx, "y": ty, "group_id": zone.id},
            )
        )
        occupied.append(cand)
        placed = True
        break
      if placed:
        break

  if hops_override is not None:
    return _compile_fixed_hop_proposal(
        snapshot,
        proposal_id,
        f"Sort {len(ops)} card(s) into zone '{zone.label}'",
        chosen_cards,
        ops,
        hops=hops_override,
        target_zone_id=zone.id,
    )
  return _compile_read_tracked_proposal(
      snapshot=snapshot,
      view=view,
      proposal_id=proposal_id,
      summary=f"Sort {len(ops)} card(s) into zone '{zone.label}' (read-tracked)",
      direct_targets=chosen_cards,
      ops=ops,
      dep_fields={cid: ["geometry"] for cid in chosen_cards},
      target_zone_id=zone.id,
      enforce_read_topology=False,
  )


def discover_read_set_via_perturbation(
    snapshot: CanvasState,
    planner_fn: Callable[[CanvasState], AgentProposal],
    candidate_nodes: list[str] | None = None,
    candidate_edges: list[str] | None = None,
    max_probes: int | None = None,
) -> tuple[AgentProposal, dict[str, Any]]:
  """Black-box perturbation probing for opaque/LLM planners.

  Treats planner_fn as completely uninstrumented: mutates one geometry field or edge at a time
  up to max_probes (if supplied) and records exactly which perturbations altered the plan.
  Returns (proposal_with_discovered_predicates, probe_telemetry).
  """
  base = planner_fn(snapshot)
  base_sig = _plan_signature(base.ops)
  direct_targets = list(base.read_set.get("direct_target_ids", []))

  n_candidates = list(candidate_nodes if candidate_nodes is not None else snapshot.nodes.keys())
  e_candidates = list(candidate_edges if candidate_edges is not None else snapshot.edges.keys())
  # Prioritize elements near/feeding targets if max_probes is bounded
  probes_run = 0
  discovered_geom_nodes: set[str] = set(direct_targets)
  discovered_edges: set[str] = set(base.read_set.get("direct_edge_versions", {}).keys())

  for eid in e_candidates:
    if max_probes is not None and probes_run >= max_probes:
      break
    pert = snapshot.clone()
    pert.apply_op(CanvasOp("delete_edge", eid, "probe"))
    probes_run += 1
    if _plan_signature(planner_fn(pert).ops) != base_sig:
      discovered_edges.add(eid)

  for nid in n_candidates:
    if max_probes is not None and probes_run >= max_probes:
      break
    if nid in direct_targets:
      continue
    pert = snapshot.clone()
    n = pert.nodes[nid]
    pert.apply_op(CanvasOp("move_node", nid, "probe", {"x": n.x + 250.0, "y": n.y}))
    probes_run += 1
    if _plan_signature(planner_fn(pert).ops) != base_sig:
      discovered_geom_nodes.add(nid)

  pre_preds: list[AttributeMaskPredicate | TopologyPredicate] = []
  for nid in sorted(discovered_geom_nodes):
    if nid in snapshot.nodes:
      pre_preds.append(
          AttributeMaskPredicate(
              node_id=nid,
              expected_field_versions={"geometry": snapshot.nodes[nid].field_versions.get("geometry", 1)},
          )
      )
  if discovered_edges or discovered_geom_nodes:
    pre_preds.append(
        TopologyPredicate(
            required_node_ids=[n for n in sorted(discovered_geom_nodes) if n in snapshot.nodes],
            required_edge_ids=sorted(discovered_edges),
        )
    )

  probed = AgentProposal(
      proposal_id=f"{base.proposal_id}-probed",
      summary=base.summary + " [perturb-probed]",
      ops=base.ops,
      read_set=dict(base.read_set, tracking_mode="blackbox_perturbation"),
      pre_predicates=pre_preds,
      reversible=base.reversible,
      ambiguous=base.ambiguous,
      snapshot_version=base.snapshot_version,
      context_bytes=base.context_bytes,
      target_zone_id=base.target_zone_id,
  )
  return probed, {
      "probes_run": probes_run,
      "discovered_nodes": len(discovered_geom_nodes),
      "discovered_edges": len(discovered_edges),
  }


def plan_from_prompt(
    snapshot: CanvasState,
    instruction: str,
    selected_ids: list[str] | None = None,
    planner_mode: PlannerMode = "local",
) -> AgentProposal:
  """Interactive live-canvas planner supporting card sorting, node synthesis, and dual relayouts."""
  low = instruction.lower().strip()
  seeds = [nid for nid in (selected_ids or []) if nid in snapshot.nodes]

  if any(w in low for w in ("sort", "cluster", "group", "organize")):
    sort_zones = [
        z for z in snapshot.zones.values()
        if z.active and z.kind in {"MAX_CARDS", "NO_OVERLAP"}
    ]
    if sort_zones:
      z = sort_zones[0]
      in_z = {n.id for n in snapshot.nodes_in_zone(z)}
      candidates = seeds if seeds else [
          nid for nid, n in snapshot.nodes.items()
          if nid not in in_z and n.kind in {"card", "note"}
      ]
      return plan_card_sorting(
          snapshot,
          card_ids=candidates,
          target_zone_id=z.id,
          proposal_id=f"live-sort-{snapshot.global_version}",
      )

  if any(w in low for w in ("add", "next", "branch", "critique", "expand", "step")):
    anchor_id = seeds[0] if seeds else (next(reversed(snapshot.nodes)) if snapshot.nodes else None)
    if anchor_id and anchor_id in snapshot.nodes:
      view = TrackedCanvasView(snapshot)
      ab = view.read_bbox(anchor_id)
      anchor = snapshot.nodes[anchor_id]
      assert ab is not None
      new_nid = f"agent_n{snapshot.global_version}"
      new_eid = f"agent_e{snapshot.global_version}"
      label = instruction.strip()[:36] or "Agent Step"
      ops = [
          CanvasOp(
              op="add_node",
              target_id=new_nid,
              actor="agent",
              params={
                  "kind": "process",
                  "label": f"AI: {label}",
                  "x": ab.x2 + 72.0,
                  "y": ab.y,
                  "w": 165.0,
                  "h": 76.0,
                  "color": "#dbeafe",
              },
          ),
          CanvasOp(
              op="add_edge",
              target_id=new_eid,
              actor="agent",
              params={"src": anchor_id, "dst": new_nid, "label": "next"},
          ),
      ]
      return _compile_read_tracked_proposal(
          snapshot=snapshot,
          view=view,
          proposal_id=f"live-expand-{snapshot.global_version}",
          summary=f"Add connected node after '{anchor.label}'",
          direct_targets=[anchor_id],
          ops=ops,
          dep_fields={anchor_id: ["geometry"]},
          ambiguous=("suggest" in low or "maybe" in low or "option" in low),
      )

  mode: PlannerMode = (
      "global_topo"
      if (planner_mode == "global_topo" or any(k in low for k in ("global", "topo", "dag", "rank")))
      else "local"
  )
  return plan_flowchart_relayout(
      snapshot,
      target_node_ids=seeds or None,
      proposal_id=f"live-relayout-{mode}-{snapshot.global_version}",
      mode=mode,
  )


def compute_context_reduction_stats(
    snapshot: CanvasState,
    proposal: AgentProposal,
) -> dict[str, Any]:
  """Compare full-scene serialized payload bytes against read-tracked ROI payload."""
  full_bytes = len(serialize_full_scene(snapshot))
  roi_bytes = proposal.context_bytes or full_bytes
  saved_pct = (
      round((1.0 - (roi_bytes / full_bytes)) * 100.0, 2)
      if full_bytes > 0
      else 0.0
  )
  return {
      "full_scene_bytes": full_bytes,
      "roi_graph_bytes": roi_bytes,
      "reduction_pct": saved_pct,
  }
