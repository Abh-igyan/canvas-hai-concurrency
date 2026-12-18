"""FastAPI + WebSocket server for the interactive PrediCanvas collaborative workspace."""

from __future__ import annotations

import asyncio
from pathlib import Path
import time
from typing import Any

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from .concurrency import (
    CommitOutcome,
    HumanEditEvent,
    PolicyName,
    commit_proposal,
)
from .planner import (
    PlannerMode,
    compute_context_reduction_stats,
    plan_card_sorting,
    plan_from_prompt,
)
from .predicates import AgentProposal
from .scene import BBox, CanvasOp, CanvasState

STATIC_DIR = Path(__file__).resolve().parent / "static"

app = FastAPI(title="PrediCanvas Interactive Server")


def build_flowchart_preset() -> CanvasState:
  s = CanvasState()
  s.apply_op(
      CanvasOp(
          "add_zone",
          "z_lock",
          "human",
          {
              "kind": "LOCK_REGION",
              "label": "LOCK_REGION: Approved API Core",
              "x": 28,
              "y": 42,
              "w": 205,
              "h": 152,
          },
      )
  )
  s.apply_op(
      CanvasOp(
          "add_zone",
          "z_no_overlap",
          "human",
          {
              "kind": "NO_OVERLAP",
              "label": "NO_OVERLAP: Pipeline Stage",
              "x": 255,
              "y": 42,
              "w": 650,
              "h": 370,
          },
      )
  )
  s.apply_op(
      CanvasOp(
          "add_node",
          "n1",
          "human",
          {"kind": "process", "label": "Auth Gateway", "x": 55, "y": 88, "color": "#fef3c7"},
      )
  )
  s.apply_op(
      CanvasOp(
          "add_node",
          "n2",
          "human",
          {"kind": "process", "label": "Scene Parser", "x": 310, "y": 210, "color": "#e0f2fe"},
      )
  )
  s.apply_op(
      CanvasOp(
          "add_node",
          "n3",
          "human",
          {"kind": "decision", "label": "Predicate Gate", "x": 490, "y": 88, "color": "#ede9fe"},
      )
  )
  s.apply_op(
      CanvasOp(
          "add_node",
          "n4",
          "human",
          {"kind": "process", "label": "Canvas Commit", "x": 635, "y": 240, "color": "#dcfce7"},
      )
  )
  s.apply_op(CanvasOp("add_edge", "e1", "human", {"src": "n1", "dst": "n2", "label": "stream"}))
  s.apply_op(CanvasOp("add_edge", "e2", "human", {"src": "n2", "dst": "n3", "label": "graph"}))
  s.apply_op(CanvasOp("add_edge", "e3", "human", {"src": "n3", "dst": "n4", "label": "valid"}))
  return s


def build_sorting_preset() -> CanvasState:
  s = CanvasState()
  s.apply_op(
      CanvasOp(
          "add_zone",
          "z_top",
          "human",
          {
              "kind": "MAX_CARDS",
              "label": "MAX_CARDS<=3: Priority Cluster",
              "x": 358,
              "y": 70,
              "w": 524,
              "h": 330,
              "max_cards": 3,
          },
      )
  )
  s.apply_op(
      CanvasOp(
          "add_zone",
          "z_clean",
          "human",
          {
              "kind": "NO_OVERLAP",
              "label": "NO_OVERLAP: Board Area",
              "x": 340,
              "y": 28,
              "w": 560,
              "h": 392,
          },
      )
  )
  s.apply_op(CanvasOp("add_node", "c1", "human", {"kind": "card", "label": "Spatial Leases", "x": 385, "y": 95, "color": "#dbeafe"}))
  s.apply_op(CanvasOp("add_node", "c2", "human", {"kind": "card", "label": "Rule Chips", "x": 45, "y": 75, "color": "#fef3c7"}))
  s.apply_op(CanvasOp("add_node", "c3", "human", {"kind": "card", "label": "Ghost Diffs", "x": 45, "y": 175, "color": "#fce7f3"}))
  s.apply_op(CanvasOp("add_node", "c4", "human", {"kind": "card", "label": "ROI Cropper", "x": 45, "y": 275, "color": "#dcfce7"}))
  return s


class WorkspaceSession:
  """Mutable workspace state + active in-flight agent tracking."""

  def __init__(self) -> None:
    self.state: CanvasState = build_flowchart_preset()
    self.undo_stack: list[CanvasState] = []
    self.commit_log: list[dict[str, Any]] = []
    self.pending_ghost: dict[str, Any] | None = None
    self.pending_proposal: AgentProposal | None = None
    self.in_flight_events: list[HumanEditEvent] = []
    self.agent_busy: bool = False
    self.turn_based_locked: bool = False
    self.total_blocked_ms: float = 0.0
    self.clients: set[WebSocket] = set()
    self.last_roi_stats: dict[str, Any] = {
        "full_scene_bytes": 0,
        "roi_graph_bytes": 0,
        "reduction_pct": 0.0,
    }

  def snapshot_payload(self) -> dict[str, Any]:
    return {
        "type": "state_sync",
        "canvas": self.state.to_dict(),
        "agent_busy": self.agent_busy,
        "turn_based_locked": self.turn_based_locked,
        "total_blocked_ms": round(self.total_blocked_ms, 1),
        "pending_ghost": self.pending_ghost,
        "commit_log": self.commit_log[-25:],
        "roi_stats": self.last_roi_stats,
        "can_undo": len(self.undo_stack) > 0,
    }

  async def broadcast(self, msg: dict[str, Any]) -> None:
    dead = []
    for ws in list(self.clients):
      try:
        await ws.send_json(msg)
      except Exception:
        dead.append(ws)
    for ws in dead:
      self.clients.discard(ws)


session = WorkspaceSession()


class OpRequest(BaseModel):
  op: str
  target_id: str
  actor: str = "human"
  params: dict[str, Any] = {}


class AgentRunRequest(BaseModel):
  instruction: str = "Tidy flowchart layout cleanly"
  selected_ids: list[str] = []
  policy: PolicyName = "predicanvas"
  planner_mode: PlannerMode = "local"
  latency_ms: int = 2200
  ambiguous: bool = False


class GhostResolveRequest(BaseModel):
  action: str  # "approve_ambiguous" | "discard" | "relax_rule"
  zone_id: str | None = None
  delta: int = 1


@app.get("/favicon.ico", include_in_schema=False)
async def favicon():
  from fastapi.responses import Response
  return Response(status_code=204)


@app.get("/", response_class=HTMLResponse)
async def get_index() -> str:
  return (STATIC_DIR / "index.html").read_text(encoding="utf-8")


@app.get("/api/state")
async def get_state() -> dict[str, Any]:
  return session.snapshot_payload()


@app.post("/api/preset/{name}")
async def load_preset(name: str) -> dict[str, Any]:
  if name == "sorting":
    session.state = build_sorting_preset()
  elif name == "empty":
    session.state = CanvasState()
  else:
    session.state = build_flowchart_preset()
  session.undo_stack.clear()
  session.pending_ghost = None
  session.pending_proposal = None
  session.commit_log.clear()
  session.total_blocked_ms = 0.0
  session.agent_busy = False
  session.turn_based_locked = False
  payload = session.snapshot_payload()
  await session.broadcast(payload)
  return payload


@app.post("/api/op")
async def apply_human_op(req: OpRequest) -> dict[str, Any]:
  if session.turn_based_locked and req.actor == "human":
    session.total_blocked_ms += 250.0
    return {
        "blocked": True,
        "reason": "Turn-based policy blocks concurrent edits while agent thinks.",
        **session.snapshot_payload(),
    }

  touched_box: BBox | None = None
  if req.target_id in session.state.nodes:
    touched_box = session.state.nodes[req.target_id].bbox
  elif "x" in req.params and "y" in req.params:
    touched_box = BBox(
        float(req.params["x"]),
        float(req.params["y"]),
        float(req.params.get("w", 150.0)),
        float(req.params.get("h", 76.0)),
    )

  op = CanvasOp(
      op=req.op,  # type: ignore[arg-type]
      target_id=req.target_id,
      actor=req.actor,
      params=req.params,
  )
  applied = session.state.apply_op(op)
  if applied and req.target_id in session.state.nodes and "x" in req.params and "y" in req.params:
    # Include destination box too for spatial overlap checks
    n = session.state.nodes[req.target_id]
    touched_box = n.bbox

  if applied and session.agent_busy:
    session.in_flight_events.append(
        HumanEditEvent(op=op, touched_box=touched_box, timestamp_ms=time.time() * 1000.0)
    )

  payload = session.snapshot_payload()
  await session.broadcast(payload)
  return payload


@app.post("/api/agent/run")
async def run_agent(req: AgentRunRequest) -> dict[str, Any]:
  if session.agent_busy:
    return {"error": "Agent is already thinking.", **session.snapshot_payload()}

  snap = session.state.clone()
  proposal: AgentProposal = plan_from_prompt(
      snap,
      req.instruction,
      selected_ids=req.selected_ids or None,
      planner_mode=req.planner_mode,
  )
  if req.ambiguous:
    proposal.ambiguous = True

  session.last_roi_stats = compute_context_reduction_stats(snap, proposal)
  session.in_flight_events = []
  session.agent_busy = True
  session.turn_based_locked = req.policy == "turn_based"

  # Compute gaze target center for live agent cursor indicator
  gaze_xy = [380.0, 180.0]
  rs_nodes = proposal.read_set.get("node_ids", [])
  if rs_nodes and rs_nodes[0] in snap.nodes:
    cx, cy = snap.nodes[rs_nodes[0]].bbox.center
    gaze_xy = [cx, cy]

  await session.broadcast({
      "type": "agent_thinking",
      "policy": req.policy,
      "summary": proposal.summary,
      "read_set_nodes": rs_nodes,
      "gaze_xy": gaze_xy,
      "latency_ms": req.latency_ms,
      "turn_based_locked": session.turn_based_locked,
      "roi_stats": session.last_roi_stats,
  })

  t_start = time.perf_counter()
  await asyncio.sleep(max(0, req.latency_ms) / 1000.0)
  elapsed_ms = round((time.perf_counter() - t_start) * 1000.0, 1)
  if req.policy == "turn_based":
    session.total_blocked_ms += elapsed_ms

  pre_commit = session.state.clone()
  outcome: CommitOutcome = commit_proposal(
      live=session.state,
      proposal=proposal,
      policy=req.policy,
      concurrent_events=list(session.in_flight_events),
      snapshot_state=snap,
      interactive_ghost=True,
  )

  if outcome.status in {"applied", "repaired_applied", "partial"}:
    session.undo_stack.append(pre_commit)
    session.pending_ghost = None
    session.pending_proposal = None

  if outcome.status in {"ghost_escalated", "partial"}:
    ghost_ops = outcome.skipped_ops
    target_z = proposal.target_zone_id
    needed_delta = 1
    if target_z and target_z in session.state.zones:
      tz = session.state.zones[target_z]
      if tz.kind == "MAX_CARDS" and tz.max_cards is not None:
        cur_in = len(session.state.nodes_in_zone(tz))
        needed_delta = max(1, (cur_in + len(ghost_ops)) - tz.max_cards)
    session.pending_proposal = proposal
    session.pending_ghost = {
        "proposal_id": proposal.proposal_id,
        "summary": proposal.summary,
        "ops": [op.to_dict() for op in ghost_ops],
        "check_badges": outcome.check_badges,
        "reason": outcome.reason,
        "target_zone_id": target_z,
        "is_partial": outcome.status == "partial",
        "needed_delta": needed_delta,
        "ambiguous_only": bool(proposal.ambiguous and not target_z and outcome.status == "ghost_escalated"),
    }

  log_entry = {
      "time": time.strftime("%H:%M:%S"),
      "policy": req.policy,
      "status": outcome.status,
      "reason": outcome.reason,
      "elapsed_ms": elapsed_ms,
      "concurrent_human_edits": len(session.in_flight_events),
      "committed_count": len(outcome.committed_ops),
      "planned_count": len(proposal.ops),
      "repaired": outcome.repaired,
  }
  session.commit_log.append(log_entry)
  session.agent_busy = False
  session.turn_based_locked = False

  payload = {
      "outcome": log_entry,
      **session.snapshot_payload(),
  }
  await session.broadcast(payload)
  return payload


@app.post("/api/ghost/resolve")
async def resolve_ghost(req: GhostResolveRequest) -> dict[str, Any]:
  ghost = session.pending_ghost
  if not ghost:
    return session.snapshot_payload()

  if req.action == "approve_ambiguous" and session.pending_proposal is not None and ghost.get("ambiguous_only"):
    session.undo_stack.append(session.state.clone())
    out = commit_proposal(
        live=session.state,
        proposal=session.pending_proposal,
        policy="predicanvas",
        interactive_ghost=False,
    )
    session.commit_log.append({
        "time": time.strftime("%H:%M:%S"),
        "policy": "predicanvas",
        "status": out.status,
        "reason": f"Human approved ambiguous preview cleanly ({out.reason})",
        "committed_count": len(out.committed_ops),
        "planned_count": len(ghost["ops"]),
    })
  elif req.action == "relax_rule" and req.zone_id and req.zone_id in session.state.zones:
    # In-situ rule evolution: bump MAX_CARDS limit by user-approved delta, then re-plan & validate safely
    z = session.state.zones[req.zone_id]
    if z.kind == "MAX_CARDS" and z.max_cards is not None:
      z.max_cards += max(1, req.delta)
      z.label = f"MAX_CARDS<={z.max_cards}: {z.label.split(':', 1)[-1].strip()}"
      z.version += 1
    pending_cards = [
        op["target_id"]
        for op in ghost["ops"]
        if op.get("target_id") in session.state.nodes
    ]
    re_prop = plan_card_sorting(
        session.state,
        card_ids=pending_cards,
        target_zone_id=req.zone_id,
        proposal_id=f"evolved-{ghost['proposal_id']}",
    )
    session.undo_stack.append(session.state.clone())
    out = commit_proposal(
        live=session.state,
        proposal=re_prop,
        policy="predicanvas",
        interactive_ghost=False,
    )
    session.commit_log.append({
        "time": time.strftime("%H:%M:%S"),
        "policy": "predicanvas",
        "status": out.status,
        "reason": f"Expanded {req.zone_id} limit (+{max(1, req.delta)}) & placed {len(out.committed_ops)}/{len(pending_cards)} card(s) safely.",
        "committed_count": len(out.committed_ops),
        "planned_count": len(pending_cards),
    })
  else:
    session.commit_log.append({
        "time": time.strftime("%H:%M:%S"),
        "policy": "predicanvas",
        "status": "ghost_discarded",
        "reason": "Human discarded Ghost Preview; rules preserved.",
        "committed_count": 0,
        "planned_count": len(ghost["ops"]),
    })

  session.pending_ghost = None
  session.pending_proposal = None
  payload = session.snapshot_payload()
  await session.broadcast(payload)
  return payload


@app.post("/api/undo")
async def undo_last() -> dict[str, Any]:
  if session.undo_stack:
    session.state = session.undo_stack.pop()
    session.commit_log.append({
        "time": time.strftime("%H:%M:%S"),
        "policy": "human",
        "status": "undo",
        "reason": "Reverted last agent commit via Undo Toast.",
        "violations": [],
        "clobbered": [],
    })
  payload = session.snapshot_payload()
  await session.broadcast(payload)
  return payload


@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket) -> None:
  await ws.accept()
  session.clients.add(ws)
  try:
    await ws.send_json(session.snapshot_payload())
    while True:
      await ws.receive_text()
  except WebSocketDisconnect:
    session.clients.discard(ws)
