"""Unit and integration tests for PrediCanvas predicates, repair, and FastAPI server."""

from fastapi.testclient import TestClient

from predicanvas.concurrency import HumanEditEvent, commit_proposal, derive_event_box
from predicanvas.planner import (
    _compile_read_tracked_proposal,
    compute_context_reduction_stats,
    discover_read_set_via_perturbation,
    plan_card_sorting,
    plan_flowchart_relayout,
    plan_global_topo_relayout,
    plan_local_flowchart_relayout,
)
from predicanvas.predicates import validate_proposal
from predicanvas.scene import BBox, CanvasOp, CanvasState, TrackedCanvasView
from predicanvas.server import app


def _make_flowchart_state() -> CanvasState:
  s = CanvasState()
  s.apply_op(CanvasOp("add_node", "n1", "human", {"kind": "process", "label": "Ingest", "x": 40, "y": 460}))
  s.apply_op(CanvasOp("add_node", "n2", "human", {"kind": "process", "label": "Parse", "x": 280, "y": 110}))
  s.apply_op(CanvasOp("add_node", "n3", "human", {"kind": "process", "label": "Render", "x": 520, "y": 110}))
  s.apply_op(CanvasOp("add_edge", "e1", "human", {"src": "n1", "dst": "n2"}))
  s.apply_op(CanvasOp("add_edge", "e2", "human", {"src": "n2", "dst": "n3"}))
  return s


def test_overlapping_but_compatible_recolor_succeeds_in_predicanvas():
  snap = _make_flowchart_state()
  proposal = plan_flowchart_relayout(snap, target_node_ids=["n1", "n2", "n3"])

  recolor = CanvasOp("recolor_node", "n2", "human", {"color": "#fde68a"})
  events = [HumanEditEvent(op=recolor, touched_box=derive_event_box(snap, recolor))]

  for occ_pol in ("version_check", "postcheck_occ", "bbox_lease"):
    live = snap.clone()
    live.apply_op(recolor)
    assert commit_proposal(live, proposal, occ_pol, events, snap).status == "aborted"

  live_pred = snap.clone()
  live_pred.apply_op(recolor)
  out = commit_proposal(live_pred, proposal, "predicanvas", events, snap)
  assert out.status == "applied"
  assert live_pred.nodes["n2"].color == "#fde68a"
  assert live_pred.nodes["n2"].x == 310.0


def test_lock_region_blocks_relabel_recolor_and_edges():
  snap = CanvasState()
  snap.apply_op(CanvasOp("add_zone", "z_lock", "human", {"kind": "LOCK_REGION", "label": "Frozen", "x": 20, "y": 20, "w": 220, "h": 150}))
  snap.apply_op(CanvasOp("add_node", "n1", "human", {"kind": "process", "label": "Core", "x": 50, "y": 50}))
  snap.apply_op(CanvasOp("add_node", "n2", "human", {"kind": "process", "label": "Outer", "x": 340, "y": 50}))

  for op in (
      CanvasOp("relabel_node", "n1", "agent", {"label": "Hacked"}),
      CanvasOp("recolor_node", "n1", "agent", {"color": "#000000"}),
      CanvasOp("add_edge", "e_bad", "agent", {"src": "n1", "dst": "n2"}),
  ):
    view = TrackedCanvasView(snap)
    view.read_field("n1", "label")
    prop = _compile_read_tracked_proposal(snap, view, "p", "test", ["n1"], [op], dep_fields={"n1": ["label"]})
    rep = validate_proposal(snap, prop)
    assert not rep.valid
    assert any(v.code == "LOCK_REGION_VIOLATION" for v in rep.violations)


def test_unrelated_full_max_cards_zone_does_not_abort_unrelated_edit():
  snap = CanvasState()
  snap.apply_op(CanvasOp("add_zone", "z_other", "human", {"kind": "MAX_CARDS", "label": "Other", "x": 400, "y": 40, "w": 300, "h": 240, "max_cards": 1}))
  snap.apply_op(CanvasOp("add_node", "c1", "human", {"kind": "card", "label": "C1", "x": 420, "y": 80}))
  snap.apply_op(CanvasOp("add_node", "c2", "human", {"kind": "card", "label": "C2", "x": 420, "y": 310}))
  snap.apply_op(CanvasOp("add_node", "t1", "human", {"kind": "process", "label": "Title", "x": 40, "y": 80}))

  ops = [CanvasOp("relabel_node", "t1", "agent", {"label": "New Title"})]
  view = TrackedCanvasView(snap)
  view.read_field("t1", "label")
  prop = _compile_read_tracked_proposal(snap, view, "p", "relabel", ["t1"], ops, dep_fields={"t1": ["label"]})

  # Human overfills z_other concurrently
  live = snap.clone()
  live.apply_op(CanvasOp("move_node", "c2", "human", {"x": 540, "y": 80}))
  out = commit_proposal(live, prop, "predicanvas", [], snap)
  assert out.status == "applied"
  assert live.nodes["t1"].label == "New Title"


def test_no_eviction_when_priority_zone_is_full():
  snap = CanvasState()
  snap.apply_op(CanvasOp("add_zone", "z1", "human", {"kind": "MAX_CARDS", "label": "Priority", "x": 400, "y": 50, "w": 550, "h": 340, "max_cards": 2}))
  snap.apply_op(CanvasOp("add_node", "c1", "human", {"kind": "card", "label": "A", "x": 420, "y": 90}))
  snap.apply_op(CanvasOp("add_node", "c2", "human", {"kind": "card", "label": "B", "x": 40, "y": 90}))
  snap.apply_op(CanvasOp("add_node", "c3", "human", {"kind": "card", "label": "C", "x": 40, "y": 240}))

  proposal = plan_card_sorting(snap, card_ids=["c2"], target_zone_id="z1")
  move_c3 = CanvasOp("move_node", "c3", "human", {"x": 780, "y": 280})
  events = [HumanEditEvent(op=move_c3, touched_box=derive_event_box(snap, move_c3))]

  live = snap.clone()
  live.apply_op(move_c3)
  res = commit_proposal(live, proposal, "predicanvas", events, snap, interactive_ghost=True)
  # Must escalate rather than evicting c2 into random empty space outside z1
  assert res.status == "ghost_escalated"
  assert len(res.committed_ops) == 0
  assert len(res.skipped_ops) == 1
  assert live.nodes["c2"].x == 40.0


def test_partial_apply_places_what_fits_and_leaves_overflow_untouched():
  snap = CanvasState()
  snap.apply_op(CanvasOp("add_zone", "z1", "human", {"kind": "MAX_CARDS", "label": "Priority", "x": 400, "y": 50, "w": 550, "h": 340, "max_cards": 3}))
  snap.apply_op(CanvasOp("add_node", "c0", "human", {"kind": "card", "label": "A", "x": 420, "y": 90}))
  snap.apply_op(CanvasOp("add_node", "c1", "human", {"kind": "card", "label": "B", "x": 40, "y": 90}))
  snap.apply_op(CanvasOp("add_node", "c2", "human", {"kind": "card", "label": "C", "x": 40, "y": 200}))
  snap.apply_op(CanvasOp("add_node", "c3", "human", {"kind": "card", "label": "D", "x": 40, "y": 310}))

  proposal = plan_card_sorting(snap, card_ids=["c1", "c2"], target_zone_id="z1")
  # Human fills 2nd slot -> only 1 slot remains in z1
  move_c3 = CanvasOp("move_node", "c3", "human", {"x": 750, "y": 260})
  events = [HumanEditEvent(op=move_c3, touched_box=derive_event_box(snap, move_c3))]

  live = snap.clone()
  live.apply_op(move_c3)
  res = commit_proposal(live, proposal, "predicanvas", events, snap, interactive_ghost=True)
  assert res.status == "partial"
  assert len(res.committed_ops) == 1
  assert len(res.skipped_ops) == 1
  # Skipped c2 remains untouched at x=40 (NOT evicted)
  assert live.nodes["c2"].x == 40.0


def test_in_zone_local_repair_with_spare_capacity():
  snap = CanvasState()
  snap.apply_op(CanvasOp("add_zone", "z_clean", "human", {"kind": "NO_OVERLAP", "label": "Clean", "x": 360, "y": 40, "w": 520, "h": 340}))
  snap.apply_op(CanvasOp("add_zone", "z_cap", "human", {"kind": "MAX_CARDS", "label": "Priority", "x": 365, "y": 45, "w": 510, "h": 330, "max_cards": 4}))
  snap.apply_op(CanvasOp("add_node", "c1", "human", {"kind": "card", "label": "Card 1", "x": 40, "y": 60}))
  snap.apply_op(CanvasOp("add_node", "h1", "human", {"kind": "card", "label": "Obstacle", "x": 40, "y": 260}))

  proposal = plan_card_sorting(snap, card_ids=["c1"], target_zone_id="z_cap")
  tx, ty = proposal.ops[0].params["x"], proposal.ops[0].params["y"]
  drag_h1 = CanvasOp("move_node", "h1", "human", {"x": tx, "y": ty})
  events = [HumanEditEvent(op=drag_h1, touched_box=derive_event_box(snap, drag_h1))]

  live = snap.clone()
  live.apply_op(drag_h1)
  res = commit_proposal(live, proposal, "predicanvas", events, snap)
  assert res.status == "repaired_applied"
  assert snap.zones["z_cap"].bbox.contains_point(*live.nodes["c1"].bbox.center)


def _make_deep_chain(n: int = 5) -> CanvasState:
  s = CanvasState()
  for i in range(n):
    s.apply_op(CanvasOp("add_node", f"n{i}", "human", {"kind": "process", "label": f"S{i}", "x": 30 + i * 170, "y": 440 if i < n - 2 else 110}))
  for i in range(n - 1):
    s.apply_op(CanvasOp("add_edge", f"e{i}", "human", {"src": f"n{i}", "dst": f"n{i+1}"}))
  return s


def test_read_tracking_adapts_across_local_and_global_topo_planners():
  snap = _make_deep_chain(5)
  for i in range(10):
    snap.apply_op(CanvasOp("add_node", f"bg_{i}", "human", {"kind": "note", "label": f"Bg {i}", "x": 900 + i * 20, "y": 500}))

  # Planner A (local): does NOT read 3-hop edge e0 -> deleting e0 must NOT trigger false alarm
  p_local = plan_local_flowchart_relayout(snap, target_node_ids=["n3", "n4"])
  assert "e0" not in p_local.read_set["edge_ids"]
  live_a = snap.clone()
  live_a.apply_op(CanvasOp("delete_edge", "e0", "human"))
  assert commit_proposal(live_a, p_local, "predicanvas", [], snap).status == "applied"
  assert compute_context_reduction_stats(snap, p_local)["reduction_pct"] > 50.0

  # Planner B (global_topo): walks all the way to n0 -> deleting e0 MUST abort cleanly without retuning!
  p_global = plan_global_topo_relayout(snap, target_node_ids=["n3", "n4"])
  assert "e0" in p_global.read_set["edge_ids"]
  live_b = snap.clone()
  live_b.apply_op(CanvasOp("delete_edge", "e0", "human"))
  assert commit_proposal(live_b, p_global, "predicanvas", [], snap).status == "aborted"


def test_field_occ_rules_vs_read_tracking_narrow_edge():
  snap = _make_deep_chain(4)
  prop = plan_local_flowchart_relayout(snap, target_node_ids=["n2", "n3"])

  # On compatible recolor on n2, BOTH Field-OCC+Rules and Read-Tracked succeed cleanly
  live_ok = snap.clone()
  live_ok.apply_op(CanvasOp("recolor_node", "n2", "human", {"color": "#fde68a"}))
  assert commit_proposal(live_ok, prop, "field_occ_rules", [], snap).status == "applied"

  # On upstream edge deletion e1 (n1->n2), Field-OCC+Rules misses it, while Read-Tracked catches it!
  live_brk = snap.clone()
  live_brk.apply_op(CanvasOp("delete_edge", "e1", "human"))
  assert commit_proposal(live_brk.clone(), prop, "field_occ_rules", [], snap).status == "applied"
  assert commit_proposal(live_brk.clone(), prop, "predicanvas", [], snap).status == "aborted"


def test_blackbox_perturbation_discovers_deep_edges():
  snap = _make_deep_chain(5)
  probed, info = discover_read_set_via_perturbation(
      snap,
      lambda st: plan_global_topo_relayout(st, target_node_ids=["n3", "n4"]),
  )
  assert info["probes_run"] > 0
  live = snap.clone()
  live.apply_op(CanvasOp("delete_edge", "e0", "human"))
  assert commit_proposal(live, probed, "predicanvas", [], snap).status == "aborted"


def test_sorting_ghost_boxes_fit_strictly_inside_priority_zone_and_expand_safely():
  import asyncio, httpx
  from predicanvas.server import app

  async def _run():
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
      st = (await client.post("/api/preset/sorting")).json()
      z_top = st["canvas"]["zones"]["z_top"]
      zb = BBox(z_top["x"], z_top["y"], z_top["w"], z_top["h"])

      task = asyncio.create_task(
          client.post("/api/agent/run", json={"instruction": "Sort cards into Priority Cluster", "policy": "predicanvas", "latency_ms": 200})
      )
      await asyncio.sleep(0.05)
      await client.post("/api/op", json={"op": "add_node", "target_id": "u_trap1", "params": {"kind": "card", "label": "Human Urgent 1", "x": 562, "y": 240, "color": "#fee2e2"}})
      await client.post("/api/op", json={"op": "add_node", "target_id": "u_trap2", "params": {"kind": "card", "label": "Human Urgent 2", "x": 385, "y": 240, "color": "#fee2e2"}})
      res = (await task).json()

      assert res["outcome"]["status"] == "ghost_escalated"
      assert res["outcome"]["committed_count"] == 0
      assert res["outcome"]["planned_count"] == 2
      assert res["pending_ghost"]["needed_delta"] == 2
      for op in res["pending_ghost"]["ops"]:
        gbox = BBox(op["params"]["x"], op["params"]["y"], 150.0, 76.0)
        assert zb.contains_box(gbox), f"Ghost box {gbox} extends outside {zb}"

      # Expand zone limit by +2 and safely commit both cards inside z_top
      res2 = (await client.post("/api/ghost/resolve", json={"action": "relax_rule", "zone_id": "z_top", "delta": 2})).json()
      assert res2["canvas"]["zones"]["z_top"]["max_cards"] == 5
      assert res2["commit_log"][-1]["committed_count"] == 2
      for cid in ("c2", "c3"):
        cn = res2["canvas"]["nodes"][cid]
        assert zb.contains_box(BBox(cn["x"], cn["y"], cn["w"], cn["h"]))

  asyncio.run(_run())


def test_fastapi_endpoints_end_to_end():
  client = TestClient(app)
  assert client.get("/").status_code == 200
  assert client.get("/favicon.ico").status_code == 204
  st = client.post("/api/preset/flowchart").json()
  assert "n1" in st["canvas"]["nodes"]

  res = client.post(
      "/api/agent/run",
      json={"instruction": "Tidy flowchart layout cleanly", "policy": "predicanvas", "latency_ms": 0},
  ).json()
  assert res["outcome"]["status"] in {"applied", "repaired_applied"}
  undo_res = client.post("/api/undo").json()
  assert undo_res["commit_log"][-1]["status"] == "undo"
