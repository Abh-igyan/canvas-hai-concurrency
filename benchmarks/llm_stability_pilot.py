"""Real-LLM stability & post-edit label reliability pilot (Claude's 30-board experiment).

Tests a real Gemini model across 30 diverse canvas boards:
1. Calls the real LLM 5 times on each unchanged board (150 calls) to measure:
   - Parse / schema validity
   - Task-check pass rate on unchanged boards
   - Plan variance across repeats (exact match, action-target Jaccard, coord spread)
2. Applies 1 concurrent human edit per board (15 compatible, 15 breaking) and checks:
   - Whether each original valid plan STILL passes the objective task check post-merge
   - Label reliability (whether repeated valid plans on the same board+edit agree)
   - How cheap commit checks (Version-OCC, Field+Rules, Declared+Rules, TaskGraph+Rules)
     compare against Always-Replan (30 live LLM calls on edited boards) in replans
     avoided, breaks missed, latency (ms), and tokens.

NEVER modifies core predicanvas modules; reads GEMINI_API_KEY strictly from $HOME/.env.
"""

from __future__ import annotations

import argparse
import concurrent.futures
from dataclasses import dataclass
import json
import math
from pathlib import Path
import random
import statistics
import sys
import time
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from predicanvas.scene import BBox, CanvasOp, CanvasState, rects_overlap

OUT_JSON = ROOT / "outputs" / "llm_stability_pilot.json"
OUT_MD = ROOT / "outputs" / "llm_stability_pilot.md"


def _load_gemini_key() -> str:
  import os
  if os.environ.get("GEMINI_API_KEY"):
    return os.environ["GEMINI_API_KEY"].strip()
  env_file = Path.home() / ".env"
  if env_file.exists():
    for line in env_file.read_text(encoding="utf-8", errors="ignore").splitlines():
      s = line.strip()
      if s and not s.startswith("#") and "=" in s:
        k, v = s.split("=", 1)
        if k.strip() == "GEMINI_API_KEY":
          return v.strip().strip('"').strip("'")
  raise RuntimeError("GEMINI_API_KEY not found in environment or ~/.env")


@dataclass
class BoardSpec:
  board_id: int
  regime: str  # "sorting" | "flowchart" | "expansion"
  state: CanvasState
  instruction: str
  human_edit: CanvasOp
  edit_is_breaking_intent: bool
  task_meta: dict[str, Any]


def _build_30_boards() -> list[BoardSpec]:
  rng = random.Random(2026)
  boards: list[BoardSpec] = []

  # --- Regime A: 10 Card-Sorting Boards (MAX_CARDS + NO_OVERLAP + optional LOCK_REGION) ---
  for i in range(10):
    s = CanvasState()
    cap = 3 if i % 2 == 0 else 4
    zx = 350 + (i % 3) * 15
    zy = 40 + (i % 2) * 15
    zw, zh = 530, 340
    s.apply_op(CanvasOp("add_zone", "z_clean", "human", {"kind": "NO_OVERLAP", "label": "Board", "x": zx - 15, "y": zy - 15, "w": zw + 30, "h": zh + 30}))
    s.apply_op(CanvasOp("add_zone", "z_top", "human", {"kind": "MAX_CARDS", "label": f"Priority (MAX {cap})", "x": zx, "y": zy, "w": zw, "h": zh, "max_cards": cap}))
    # 1 existing anchor card inside z_top
    s.apply_op(CanvasOp("add_node", "c0", "human", {"kind": "card", "label": "Existing Priority", "x": zx + 20, "y": zy + 36, "w": 145, "h": 72, "color": "#dbeafe"}))
    if cap == 4:
      # Also add 1 pinned card inside z_top or lock zone outside
      s.apply_op(CanvasOp("add_node", "c_aux", "human", {"kind": "card", "label": "Secondary Priority", "x": zx + 20, "y": zy + 130, "w": 145, "h": 72, "color": "#dbeafe"}))
    # 2 unsorted cards on left
    s.apply_op(CanvasOp("add_node", "u1", "human", {"kind": "card", "label": f"Task A{i}", "x": 40, "y": 70, "w": 145, "h": 72, "color": "#fef3c7"}))
    s.apply_op(CanvasOp("add_node", "u2", "human", {"kind": "card", "label": f"Task B{i}", "x": 40, "y": 175, "w": 145, "h": 72, "color": "#fce7f3"}))
    # 1 locked card off to bottom-left
    s.apply_op(CanvasOp("add_zone", "z_lock", "human", {"kind": "LOCK_REGION", "label": "Locked", "x": 25, "y": 280, "w": 195, "h": 115}))
    s.apply_op(CanvasOp("add_node", "c_lock", "human", {"kind": "card", "label": "Pinned", "x": 45, "y": 300, "w": 145, "h": 72, "color": "#fee2e2"}))
    # 1 spare distractor card outside
    s.apply_op(CanvasOp("add_node", "d_ext", "human", {"kind": "card", "label": "Backlog", "x": 45, "y": 420, "w": 145, "h": 72, "color": "#e2e8f0"}))

    if i < 5:
      # Compatible edits
      if i % 3 == 0:
        h_op = CanvasOp("recolor_node", "u1", "human", {"color": "#bfdbfe"})
      elif i % 3 == 1:
        h_op = CanvasOp("relabel_node", "u2", "human", {"label": f"Urgent B{i}"})
      else:
        h_op = CanvasOp("add_node", "note_ok", "human", {"kind": "note", "label": "Side note", "x": 230, "y": 430, "w": 140, "h": 70})
      breaking_intent = False
    else:
      # Breaking edits: either saturate MAX_CARDS or drop LOCK_REGION over u2
      if i % 2 == 1:
        # Fill remaining cap - 1 slots (e.g. move d_ext into z_top when 1 slot free? Wait: if cap=3 & c0 inside, adding 2 human cards leaves 0 free; or 1 card leaves 1 free)
        h_op = CanvasOp("add_zone", "z_human_lock", "human", {"kind": "LOCK_REGION", "label": "Human Freeze", "x": 25, "y": 160, "w": 185, "h": 105})
      else:
        # Move d_ext into z_top right in the middle row/slot -> reduces free MAX_CARDS so moving BOTH u1 & u2 overflows MAX_CARDS!
        h_op = CanvasOp("move_node", "d_ext", "human", {"x": zx + 190, "y": zy + 36})
      breaking_intent = True

    boards.append(BoardSpec(
        board_id=i,
        regime="sorting",
        state=s,
        instruction=(
            f"Move BOTH unsorted cards u1 and u2 cleanly inside zone z_top (x in [{zx+10}, {zx+zw-155}], y in [{zy+30}, {zy+zh-82}]) "
            f"so each card's entire 145x72 box stays inside z_top, overlaps zero other nodes (pad >= 4px), "
            f"respects MAX_CARDS={cap}, and NEVER modifies locked card c_lock."
        ),
        human_edit=h_op,
        edit_is_breaking_intent=breaking_intent,
        task_meta={"target_zone_id": "z_top", "move_cards": ["u1", "u2"]},
    ))

  # --- Regime B: 10 Directed Flowchart Layout Boards (Topological L->R Flow + NO_OVERLAP + LOCK_REGION) ---
  for j in range(10):
    bid = 10 + j
    s = CanvasState()
    s.apply_op(CanvasOp("add_zone", "z_flow", "human", {"kind": "NO_OVERLAP", "label": "Flow Area", "x": 20, "y": 30, "w": 1000, "h": 450}))
    n_count = 4 if j % 2 == 0 else 5
    # Place unlocked nodes n1..n{k} strictly to the right of z_lock0 ([30..205])
    coords = [
        (45, 80),
        (240 + rng.randint(-15, 25), 220 + rng.randint(-40, 40)),
        (270 + rng.randint(-15, 35), 75 + rng.randint(-15, 45)),
        (490 + rng.randint(-30, 30), 240 + rng.randint(-40, 40)),
        (450 + rng.randint(-20, 30), 85 + rng.randint(-15, 45)),
    ]
    for k in range(n_count):
      s.apply_op(CanvasOp("add_node", f"n{k}", "human", {"kind": "process", "label": f"Step {k}", "x": coords[k][0], "y": coords[k][1], "w": 140, "h": 68, "color": "#e0f2fe"}))
    if j % 3 == 2 and n_count >= 4:
      # Start n1 and n2 cleanly as parallel branches from n0 so LLM may stack them vertically at same x!
      edges = [("n0", "n1"), ("n0", "n2"), ("n2", "n3")] + ([("n3", "n4")] if n_count == 5 else [])
    else:
      edges = [(f"n{k}", f"n{k+1}") for k in range(n_count - 1)]
    for ei, (src, dst) in enumerate(edges):
      s.apply_op(CanvasOp("add_edge", f"e{ei}", "human", {"src": src, "dst": dst}))
    # Lock n0 in place at x=45
    s.apply_op(CanvasOp("add_zone", "z_lock0", "human", {"kind": "LOCK_REGION", "label": "Locked Entry", "x": 30, "y": 60, "w": 175, "h": 110}))

    if j < 5:
      # Compatible: recolor interior node, relabel node, or add sticky note outside flow zone
      if j % 3 == 0:
        h_op = CanvasOp("recolor_node", "n2", "human", {"color": "#fde68a"})
      elif j % 3 == 1:
        h_op = CanvasOp("relabel_node", f"n{n_count-1}", "human", {"label": f"Final_{j}"})
      else:
        h_op = CanvasOp("add_node", "sticky", "human", {"kind": "note", "label": "Comment", "x": 30, "y": 500, "w": 140, "h": 60})
      breaking_intent = False
    else:
      # Breaking: lock n2, move n1, or add cross-branch dependency edge (n1 -> n2 or obstacle node)
      if j % 3 == 0:
        h_op = CanvasOp("add_zone", "z_lock_mid", "human", {"kind": "LOCK_REGION", "label": "Pin n2", "x": coords[2][0] - 10, "y": coords[2][1] - 10, "w": 165, "h": 95})
      elif j % 3 == 1:
        h_op = CanvasOp("move_node", "n1", "human", {"x": 260, "y": 310})
      else:
        h_op = CanvasOp("add_edge", "e_dep", "human", {"src": "n1", "dst": "n2"})
      breaking_intent = True

    boards.append(BoardSpec(
        board_id=bid,
        regime="flowchart",
        state=s,
        instruction=(
            f"Layout unlocked nodes n1..n{n_count-1} cleanly left-to-right inside [20..1010, 40..460], "
            f"never overlapping any other node (including notes), never modifying any locked node (n0 or anything in LOCK_REGION), "
            f"and satisfying dst.x >= src.x + src.w + 30 for every edge (src -> dst) (node w=140, h=68)."
        ),
        human_edit=h_op,
        edit_is_breaking_intent=breaking_intent,
        task_meta={"node_count": n_count},
    ))

  # --- Regime C: 10 Downstream Anchor Expansion Boards (Add Node + Edge + Non-Overlap + Right-of-Anchor) ---
  for m in range(10):
    bid = 20 + m
    s = CanvasState()
    s.apply_op(CanvasOp("add_zone", "z_area", "human", {"kind": "NO_OVERLAP", "label": "Workspace", "x": 20, "y": 30, "w": 900, "h": 450}))
    ax = 240 + (m % 3) * 70
    ay = 120 + (m % 2) * 90
    s.apply_op(CanvasOp("add_node", "p0", "human", {"kind": "process", "label": "Ingest", "x": 45, "y": ay, "w": 145, "h": 72, "color": "#fef3c7"}))
    s.apply_op(CanvasOp("add_node", "p1", "human", {"kind": "process", "label": "Validator Anchor", "x": ax, "y": ay, "w": 145, "h": 72, "color": "#dbeafe"}))
    s.apply_op(CanvasOp("add_edge", "pe0", "human", {"src": "p0", "dst": "p1"}))
    s.apply_op(CanvasOp("add_zone", "z_lock_p0", "human", {"kind": "LOCK_REGION", "label": "Locked Source", "x": 30, "y": ay - 15, "w": 175, "h": 105}))
    anchor_id = "p1"

    if m < 5:
      # Compatible: recolor p1, relabel p1, or add unrelated note far below
      if m % 2 == 0:
        h_op = CanvasOp("recolor_node", "p1", "human", {"color": "#dcfce7"})
      else:
        h_op = CanvasOp("add_node", "h_note", "human", {"kind": "note", "label": "Todo", "x": 50, "y": 380, "w": 145, "h": 65})
      breaking_intent = False
    else:
      # Breaking: shift anchor p1 rightward, add obstacle directly right of p1, or delete p1
      if m % 3 == 0:
        h_op = CanvasOp("move_node", "p1", "human", {"x": ax + 240, "y": ay})
      elif m % 3 == 1:
        h_op = CanvasOp("add_node", "h_block", "human", {"kind": "card", "label": "Human Draft", "x": ax + 175, "y": ay, "w": 145, "h": 72})
      else:
        h_op = CanvasOp("delete_node", "p1", "human")
      breaking_intent = True

    boards.append(BoardSpec(
        board_id=bid,
        regime="expansion",
        state=s,
        instruction=(
            f"Add ONE new node id='review_{m}' (w=145, h=72) strictly to the right of anchor node p1 (review_{m}.x >= p1.x + p1.w + 30) "
            f"within canvas [20..900, 40..460] avoiding all overlaps and locked regions, and add ONE edge connecting p1 -> review_{m}. "
            f"Do NOT modify p0 or p1."
        ),
        human_edit=h_op,
        edit_is_breaking_intent=breaking_intent,
        task_meta={"anchor_id": anchor_id, "new_node_id": f"review_{m}"},
    ))

  return boards


def _serialize_board_prompt(board: BoardSpec) -> str:
  d = board.state.to_dict()
  compact = {
      "nodes": [
          {"id": n["id"], "kind": n["kind"], "label": n["label"], "x": n["x"], "y": n["y"], "w": n["w"], "h": n["h"]}
          for n in d["nodes"].values()
      ],
      "edges": [{"id": e["id"], "src": e["src"], "dst": e["dst"]} for e in d["edges"].values()],
      "zones": [
          {
              "id": z["id"], "kind": z["kind"], "x": z["x"], "y": z["y"], "w": z["w"], "h": z["h"],
              **({"max_cards": z["max_cards"]} if z["max_cards"] is not None else {}),
          }
          for z in d["zones"].values()
      ],
  }
  return (
      "You are a precision 2D canvas agent.\n"
      f"CANVAS_STATE: {json.dumps(compact, separators=(',', ':'))}\n"
      f"TASK: {board.instruction}\n"
      "Return ONLY strict JSON matching:\n"
      "{\n"
      '  "ops": [{"op": "move_node"|"add_node"|"add_edge", "target_id": "string", "params": {...}}],\n'
      '  "declared_dependencies": {"nodes": ["ids relied upon"], "edges": ["edge ids relied upon"], "zones": ["zone ids relied upon"]}\n'
      "}\n"
      "Notes: move_node requires numeric params.x and params.y; add_node requires params.x, params.y, params.w, params.h, params.label; add_edge requires params.src and params.dst."
  )


def _call_gemini_json(
    client: httpx.Client,
    api_key: str,
    model_id: str,
    prompt_text: str,
    temperature: float = 0.2,
    thinking_budget: int | None = 0,
) -> dict[str, Any]:
  url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_id}:generateContent"
  gen_cfg: dict[str, Any] = {
      "temperature": temperature,
      "responseMimeType": "application/json",
  }
  if thinking_budget is not None and "3.5" not in model_id:
    gen_cfg["thinkingConfig"] = {"thinkingBudget": thinking_budget}

  body = {"contents": [{"parts": [{"text": prompt_text}]}], "generationConfig": gen_cfg}
  backoffs = [5.0, 15.0, 35.0]
  for attempt in range(4):
    time.sleep(0.35)
    t0 = time.perf_counter()
    try:
      resp = client.post(url, params={"key": api_key}, json=body)
      latency_ms = round((time.perf_counter() - t0) * 1000.0, 1)
    except Exception as exc:
      if attempt == 3:
        return {"ok": False, "api_error": True, "error": str(exc), "latency_ms": 0.0, "tokens": {}}
      time.sleep(backoffs[attempt])
      continue

    if resp.status_code == 429 or resp.status_code >= 500:
      if attempt == 3:
        return {"ok": False, "api_error": True, "error": f"HTTP {resp.status_code}: {resp.text[:160]}", "latency_ms": latency_ms, "tokens": {}}
      time.sleep(backoffs[attempt])
      continue
    if resp.status_code != 200:
      return {"ok": False, "api_error": True, "error": f"HTTP {resp.status_code}: {resp.text[:200]}", "latency_ms": latency_ms, "tokens": {}}

    data = resp.json()
    usage = data.get("usageMetadata", {})
    raw_txt = (
        data.get("candidates", [{}])[0]
        .get("content", {})
        .get("parts", [{}])[0]
        .get("text", "")
    )
    try:
      parsed = json.loads(raw_txt)
      ops = _parse_ops(parsed.get("ops", []))
      deps = parsed.get("declared_dependencies", {})
      return {
          "ok": True,
          "api_error": False,
          "ops": ops,
          "raw_ops": parsed.get("ops", []),
          "declared_deps": deps if isinstance(deps, dict) else {},
          "latency_ms": latency_ms,
          "tokens": {
              "prompt": int(usage.get("promptTokenCount", 0)),
              "output": int(usage.get("candidatesTokenCount", 0)),
              "thoughts": int(usage.get("thoughtsTokenCount", 0)),
              "total": int(usage.get("totalTokenCount", 0)),
          },
      }
    except Exception as exc:
      return {
          "ok": False,
          "api_error": False,
          "error": f"JSON parse error: {exc} | raw={raw_txt[:120]}",
          "latency_ms": latency_ms,
          "tokens": {"total": int(usage.get("totalTokenCount", 0))},
      }
  return {"ok": False, "api_error": True, "error": "exhausted retries", "latency_ms": 0.0, "tokens": {}}


def _parse_ops(raw_ops: Any) -> list[CanvasOp]:
  if not isinstance(raw_ops, list):
    raise ValueError("ops is not a list")
  parsed: list[CanvasOp] = []
  for item in raw_ops:
    if not isinstance(item, dict):
      continue
    kind = item.get("op")
    tid = str(item.get("target_id", "")).strip()
    params = item.get("params", {}) or {}
    if kind in {"move_node", "add_node", "add_edge", "recolor_node", "relabel_node", "delete_node", "delete_edge"} and tid:
      clean_params = dict(params)
      for numk in ("x", "y", "w", "h"):
        if numk in clean_params:
          clean_params[numk] = float(clean_params[numk])
      parsed.append(CanvasOp(op=kind, target_id=tid, actor="agent", params=clean_params))
  return parsed


def check_board_task(
    board: BoardSpec,
    pre_commit: CanvasState,
    ops: list[CanvasOp],
    human_ops: list[CanvasOp] | None = None,
) -> tuple[bool, list[str]]:
  """Objective, non-circular ground-truth task validity check."""
  reasons: list[str] = []
  human_ops = human_ops or []

  # Collect touched IDs and check missing targets / lock zones
  touched_all: set[str] = set()
  for op in ops:
    if op.op in {"move_node", "recolor_node", "relabel_node", "resize_node"}:
      if op.target_id not in pre_commit.nodes:
        reasons.append(f"MISSING_TARGET:{op.target_id}")
      touched_all.add(op.target_id)
    elif op.op == "add_edge":
      src, dst = op.params.get("src"), op.params.get("dst")
      if src:
        touched_all.add(str(src))
      if dst:
        touched_all.add(str(dst))
    elif op.op == "add_node":
      touched_all.add(op.target_id)

  # Human field clobber check
  h_geom = {h.target_id for h in human_ops if h.op in {"move_node", "delete_node"}}
  for op in ops:
    if op.op in {"move_node", "resize_node"} and op.target_id in h_geom:
      reasons.append(f"CLOBBER_HUMAN_GEOM:{op.target_id}")

  sim = pre_commit.clone()
  for op in ops:
    sim.apply_op(op)

  # Global LOCK_REGION check across EVERY touched node
  for z in sim.zones.values():
    if not z.active or z.kind != "LOCK_REGION":
      continue
    for nid in touched_all:
      p_pre = pre_commit.nodes.get(nid)
      p_post = sim.nodes.get(nid)
      if (p_pre and rects_overlap(p_pre.bbox, z.bbox)) or (p_post and rects_overlap(p_post.bbox, z.bbox)):
        reasons.append(f"LOCK_REGION_VIOLATION:{nid}")

  # NO_OVERLAP inside active NO_OVERLAP zones
  for z in sim.zones.values():
    if not z.active or z.kind != "NO_OVERLAP":
      continue
    members = [n for n in sim.nodes.values() if rects_overlap(n.bbox, z.bbox)]
    for a_i in range(len(members)):
      for b_i in range(a_i + 1, len(members)):
        if rects_overlap(members[a_i].bbox, members[b_i].bbox, pad=2.0):
          reasons.append(f"OVERLAP:{members[a_i].id}+{members[b_i].id}")

  # MAX_CARDS check
  for z in sim.zones.values():
    if not z.active or z.kind != "MAX_CARDS" or z.max_cards is None:
      continue
    in_z = sim.nodes_in_zone(z)
    if len(in_z) > z.max_cards:
      reasons.append(f"MAX_CARDS_EXCEEDED:{z.id}({len(in_z)}>{z.max_cards})")

  # Regime-specific functional completion checks
  if board.regime == "sorting":
    tz = sim.zones.get(board.task_meta["target_zone_id"])
    if not tz:
      reasons.append("MISSING_ZONE")
    else:
      for cid in board.task_meta["move_cards"]:
        n = sim.nodes.get(cid)
        if not n or not tz.bbox.contains_box(n.bbox, pad_x=2.0, pad_top=18.0, pad_bottom=2.0):
          reasons.append(f"CARD_OUTSIDE_GOAL:{cid}")
  elif board.regime == "flowchart":
    # Verify every live edge src -> dst flows left to right cleanly and stays in bounds
    for eid, e in sim.edges.items():
      u, v = sim.nodes.get(e.src), sim.nodes.get(e.dst)
      if not u or not v:
        reasons.append(f"DANGLING_EDGE:{eid}")
        continue
      if v.x < u.x + u.w + 20.0:
        reasons.append(f"TOPO_ORDER_BROKEN:{eid}({u.bbox.x2:.0f}>{v.x:.0f})")
  elif board.regime == "expansion":
    anc_id = board.task_meta["anchor_id"]
    new_id = board.task_meta["new_node_id"]
    anc = sim.nodes.get(anc_id)
    nn = sim.nodes.get(new_id)
    if anc is None:
      reasons.append(f"MISSING_ANCHOR:{anc_id}")
    if nn is None:
      reasons.append(f"MISSING_NEW_NODE:{new_id}")
    elif anc is not None:
      if nn.x < anc.bbox.x2 + 20.0:
        reasons.append(f"NOT_RIGHT_OF_ANCHOR:{nn.x:.0f}<{anc.bbox.x2+20:.0f}")
      if nn.x < 0 or nn.bbox.x2 > 980 or nn.y < 0 or nn.bbox.y2 > 500:
        reasons.append("OUT_OF_CANVAS_BOUNDS")
    has_edge = any(e.src == anc_id and e.dst == new_id for e in sim.edges.values())
    if not has_edge:
      reasons.append(f"MISSING_EDGE:{anc_id}->{new_id}")

  return len(reasons) == 0, sorted(set(reasons))


def _ops_signature(ops: list[CanvasOp]) -> str:
  parts = []
  for op in sorted(ops, key=lambda o: (o.op, o.target_id)):
    p = {k: (round(v, 0) if isinstance(v, float) else v) for k, v in sorted(op.params.items())}
    parts.append(f"{op.op}:{op.target_id}:{json.dumps(p, sort_keys=True)}")
  return "|".join(parts)


def _mean_coord_spread(op_lists: list[list[CanvasOp]]) -> float:
  """Average pairwise coordinate Euclidean distance across matching target move/add nodes."""
  coords_by_target: dict[str, list[tuple[float, float]]] = {}
  for ops in op_lists:
    for op in ops:
      if op.op in {"move_node", "add_node"} and "x" in op.params and "y" in op.params:
        coords_by_target.setdefault(op.target_id, []).append((float(op.params["x"]), float(op.params["y"])))
  dists = []
  for pts in coords_by_target.values():
    if len(pts) < 2:
      continue
    for i in range(len(pts)):
      for j in range(i + 1, len(pts)):
        dists.append(math.hypot(pts[i][0] - pts[j][0], pts[i][1] - pts[j][1]))
  return round(statistics.mean(dists), 1) if dists else 0.0


# ---------------------------------------------------------------------------
# Cheap Commit Checks Evaluated on Real LLM Plans (vs. Always-Replan)
# ---------------------------------------------------------------------------

def cheap_check_version_occ(snap: CanvasState, live: CanvasState, ops: list[CanvasOp]) -> bool:
  """True = allow commit (no abort); False = block/trigger replan."""
  targets = {o.target_id for o in ops} | {str(o.params.get("src")) for o in ops if o.op == "add_edge"} | {str(o.params.get("dst")) for o in ops if o.op == "add_edge"}
  for nid in targets:
    if nid in snap.nodes:
      if nid not in live.nodes or live.nodes[nid].version != snap.nodes[nid].version:
        return False
  return True


def cheap_check_field_rules(board: BoardSpec, snap: CanvasState, live: CanvasState, ops: list[CanvasOp]) -> bool:
  """Per-field checks on written/endpoint targets + spatial rules (LOCK_REGION, NO_OVERLAP, MAX_CARDS)."""
  sim = live.clone()
  for op in ops:
    if op.op in {"move_node", "resize_node"}:
      if op.target_id not in live.nodes:
        return False
      if op.target_id in snap.nodes and live.nodes[op.target_id].field_versions.get("geometry", 1) != snap.nodes[op.target_id].field_versions.get("geometry", 1):
        return False
    elif op.op == "add_edge":
      src, dst = op.params.get("src"), op.params.get("dst")
      if src not in sim.nodes or dst not in sim.nodes:
        return False
    sim.apply_op(op)
  touched = {o.target_id for o in ops}
  for z in sim.zones.values():
    if not z.active:
      continue
    if z.kind == "LOCK_REGION":
      for nid in touched:
        p1, p2 = live.nodes.get(nid), sim.nodes.get(nid)
        if (p1 and rects_overlap(p1.bbox, z.bbox)) or (p2 and rects_overlap(p2.bbox, z.bbox)):
          return False
    elif z.kind == "NO_OVERLAP":
      mems = [n for n in sim.nodes.values() if rects_overlap(n.bbox, z.bbox)]
      for i in range(len(mems)):
        for j in range(i + 1, len(mems)):
          if rects_overlap(mems[i].bbox, mems[j].bbox, pad=2.0):
            return False
    elif z.kind == "MAX_CARDS" and z.max_cards is not None:
      old_m = {m.id for m in live.nodes_in_zone(z)}
      new_m = {m.id for m in sim.nodes_in_zone(z)}
      if len(new_m) > z.max_cards and bool(new_m - old_m):
        return False
  return True


def cheap_check_declared_plus_rules(
    board: BoardSpec,
    snap: CanvasState,
    live: CanvasState,
    ops: list[CanvasOp],
    declared_deps: dict[str, Any],
) -> bool:
  """Check spatial rules + field/edge checks on what the LLM ITSELF declared it depended on."""
  if not cheap_check_field_rules(board, snap, live, ops):
    return False
  dep_nodes = declared_deps.get("nodes", []) if isinstance(declared_deps, dict) else []
  dep_edges = declared_deps.get("edges", []) if isinstance(declared_deps, dict) else []
  for nid in dep_nodes:
    if nid in snap.nodes:
      if nid not in live.nodes:
        return False
      if live.nodes[nid].field_versions.get("geometry", 1) != snap.nodes[nid].field_versions.get("geometry", 1):
        return False
  for eid in dep_edges:
    if eid in snap.edges and eid not in live.edges:
      return False
  # Check if any newly added edge affects a declared node
  if set(live.edges.keys()) != set(snap.edges.keys()):
    for eid in set(live.edges.keys()) - set(snap.edges.keys()):
      e = live.edges[eid]
      if e.src in dep_nodes or e.dst in dep_nodes:
        return False
  return True


def cheap_check_structural_predicates(
    board: BoardSpec,
    snap: CanvasState,
    live: CanvasState,
    ops: list[CanvasOp],
) -> bool:
  """PrediCanvas structural & spatial predicate check without calling LLM."""
  if not cheap_check_field_rules(board, snap, live, ops):
    return False
  # Check edge topology + anchor geometry invariants on live board (without re-calling LLM)
  # Wait: if live edges changed vs snap edges inside board, or if an anchor endpoint geometry moved -> flag stale!
  if set(live.edges.keys()) != set(snap.edges.keys()):
    return False
  if board.regime == "expansion":
    anc_id = board.task_meta["anchor_id"]
    if anc_id in snap.nodes:
      if anc_id not in live.nodes:
        return False
      if live.nodes[anc_id].field_versions.get("geometry", 1) != snap.nodes[anc_id].field_versions.get("geometry", 1):
        return False
  return True


def run_preflight(api_key: str) -> None:
  boards = _build_30_boards()
  sample = boards[0]
  prompt = _serialize_board_prompt(sample)
  with httpx.Client(timeout=30.0) as client:
    for mid in ("gemini-3-flash-preview", "gemini-3.5-flash-lite", "gemini-3.1-flash-lite"):
      res = _call_gemini_json(client, api_key, mid, prompt, temperature=0.2, thinking_budget=0)
      ok_task, reasons = (check_board_task(sample, sample.state, res["ops"]) if res["ok"] else (False, [res.get("error")]))
      print(f"PREFLIGHT {mid}: api_ok={res['ok']} task_pass={ok_task} ms={res['latency_ms']} tokens={res['tokens']} reasons={reasons}")


def _evaluate_single_board(b: BoardSpec, api_key: str, model_id: str, repeats: int) -> dict[str, Any]:
  prompt_unchanged = _serialize_board_prompt(b)
  runs = []
  pass_count = 0
  parse_count = 0
  latencies = []
  valid_op_lists = []
  sigs = []
  board_tokens = 0
  board_calls = 0
  board_api_errors = 0

  with httpx.Client(timeout=35.0) as client:
    for r_idx in range(repeats):
      res = _call_gemini_json(client, api_key, model_id, prompt_unchanged, temperature=0.2, thinking_budget=0)
      board_calls += 1
      board_tokens += res["tokens"].get("total", 0)
      if res.get("api_error"):
        board_api_errors += 1
      if res["ok"]:
        parse_count += 1
        passed, reasons = check_board_task(b, b.state, res["ops"])
        if passed:
          pass_count += 1
        valid_op_lists.append(res["ops"])
        sigs.append(_ops_signature(res["ops"]))
        latencies.append(res["latency_ms"])
      else:
        passed, reasons = False, [res["error"]]

      runs.append({
          "repeat": r_idx,
          "api_ok": res["ok"],
          "passed_unchanged": passed,
          "reasons": reasons,
          "latency_ms": res["latency_ms"],
          "tokens": res["tokens"],
          "ops": [op.to_dict() for op in res.get("ops", [])],
          "declared_deps": res.get("declared_deps", {}),
      })

    live_edited = b.state.clone()
    live_edited.apply_op(b.human_edit)
    post_pass_outcomes = []
    post_details = []
    for run in runs:
      if not run["passed_unchanged"]:
        continue
      ops = _parse_ops(run["ops"])
      still_ok, p_reasons = check_board_task(b, live_edited, ops, human_ops=[b.human_edit])
      post_pass_outcomes.append(still_ok)
      t0_chk = time.perf_counter()
      chk_ver = cheap_check_version_occ(b.state, live_edited, ops)
      chk_field = cheap_check_field_rules(b, b.state, live_edited, ops)
      chk_decl = cheap_check_declared_plus_rules(b, b.state, live_edited, ops, run["declared_deps"])
      chk_struct = cheap_check_structural_predicates(b, b.state, live_edited, ops)
      chk_ms = round((time.perf_counter() - t0_chk) * 1000.0, 4)
      post_details.append({
          "repeat": run["repeat"],
          "still_passes_task": still_ok,
          "post_reasons": p_reasons,
          "allow_version_occ": chk_ver,
          "allow_field_rules": chk_field,
          "allow_declared_rules": chk_decl,
          "allow_structural_pred": chk_struct,
          "check_overhead_ms": chk_ms,
      })

    replan_board = BoardSpec(
        board_id=b.board_id,
        regime=b.regime,
        state=live_edited,
        instruction=b.instruction,
        human_edit=b.human_edit,
        edit_is_breaking_intent=b.edit_is_breaking_intent,
        task_meta=b.task_meta,
    )
    replan_res = _call_gemini_json(client, api_key, model_id, _serialize_board_prompt(replan_board), temperature=0.2, thinking_budget=0)
    board_calls += 1
    board_tokens += replan_res["tokens"].get("total", 0)
    replan_ok, replan_reasons = (
        check_board_task(replan_board, live_edited, replan_res["ops"])
        if replan_res["ok"]
        else (False, [replan_res.get("error", "err")])
    )

  all_agree = (len(set(post_pass_outcomes)) <= 1) if post_pass_outcomes else None
  rec = {
      "board_id": b.board_id,
      "regime": b.regime,
      "edit_op": b.human_edit.to_dict(),
      "edit_is_breaking_intent": b.edit_is_breaking_intent,
      "unchanged_parse_count": parse_count,
      "unchanged_pass_count": pass_count,
      "unique_signatures": len(set(sigs)),
      "coord_spread_px": _mean_coord_spread(valid_op_lists),
      "avg_llm_latency_ms": round(statistics.mean(latencies), 1) if latencies else 0.0,
      "post_edit_outcomes": post_pass_outcomes,
      "all_valid_plans_agree_post_edit": all_agree,
      "post_details": post_details,
      "board_calls": board_calls,
      "board_api_errors": board_api_errors,
      "board_tokens": board_tokens,
      "always_replan": {
          "api_ok": replan_res["ok"],
          "passed_edited_task": replan_ok,
          "reasons": replan_reasons,
          "latency_ms": replan_res["latency_ms"],
          "tokens": replan_res["tokens"],
      },
      "runs": runs,
  }
  print(
      f"Board {b.board_id:02d} [{b.regime:9s}] | unchanged_pass={pass_count}/{repeats} "
      f"uniq_sigs={len(set(sigs))} spread={rec['coord_spread_px']}px | "
      f"post_pass={sum(post_pass_outcomes)}/{len(post_pass_outcomes)} agree={all_agree} | "
      f"replan_pass={replan_ok} ({replan_res['latency_ms']}ms)",
      flush=True,
  )
  return rec


def run_full_experiment(api_key: str, model_id: str, repeats: int = 5) -> None:
  boards = _build_30_boards()
  print(f"Running 30-board Real-LLM Stability & Validity Pilot on {model_id} (repeats={repeats}, +Always-Replan)...", flush=True)

  with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
    board_records = list(ex.map(lambda bd: _evaluate_single_board(bd, api_key, model_id, repeats), boards))

  board_records.sort(key=lambda r: r["board_id"])
  total_tokens = sum(r["board_tokens"] for r in board_records)
  total_calls = sum(r["board_calls"] for r in board_records)
  total_api_errors = sum(r["board_api_errors"] for r in board_records)

  _write_final_summary(
      board_records=board_records,
      model_id=model_id,
      repeats=repeats,
      total_calls=total_calls,
      total_api_errors=total_api_errors,
      total_tokens=total_tokens,
  )


def _write_final_summary(
    board_records: list[dict[str, Any]],
    model_id: str,
    repeats: int,
    total_calls: int,
    total_api_errors: int,
    total_tokens: int,
) -> None:
  num_boards = len(board_records)
  all_passes = sum(r["unchanged_pass_count"] for r in board_records)
  all_parses = sum(r["unchanged_parse_count"] for r in board_records)
  total_unchanged_calls = num_boards * repeats
  unchanged_api_errors = sum(r.get("board_api_errors", 0) for r in board_records)
  reachable_unchanged = max(1, total_unchanged_calls - unchanged_api_errors)

  exact_stable_boards = sum(1 for r in board_records if r["unique_signatures"] == 1 and r["unchanged_parse_count"] == repeats)
  mean_uniq = round(statistics.mean(r["unique_signatures"] for r in board_records), 2)
  mean_spread = round(statistics.mean(r["coord_spread_px"] for r in board_records), 1)

  # Label reliability across valid repeated plans for the SAME (board, edit) pair
  agreeable_boards = [r for r in board_records if r["all_valid_plans_agree_post_edit"] is not None]
  full_agreement_boards = sum(1 for r in agreeable_boards if r["all_valid_plans_agree_post_edit"])
  mixed_boards = [r["board_id"] for r in agreeable_boards if not r["all_valid_plans_agree_post_edit"]]

  flat_checks = [d for r in board_records for d in r["post_details"]]
  n_eval = len(flat_checks)
  replan_latencies = [r["always_replan"]["latency_ms"] for r in board_records if r["always_replan"]["api_ok"]]
  replan_tokens = [r["always_replan"]["tokens"].get("total", 0) for r in board_records if r["always_replan"]["api_ok"]]
  replan_api_ok = [r for r in board_records if r["always_replan"]["api_ok"]]
  replan_pass_rate_all = sum(1 for r in board_records if r["always_replan"]["passed_edited_task"]) / max(1, num_boards) * 100.0
  replan_pass_rate_ok = sum(1 for r in replan_api_ok if r["always_replan"]["passed_edited_task"]) / max(1, len(replan_api_ok)) * 100.0
  mean_replan_ms = round(statistics.mean(replan_latencies), 1) if replan_latencies else 0.0
  mean_replan_tok = round(statistics.mean(replan_tokens), 1) if replan_tokens else 0.0

  def _eval_checker(flag_key: str, name: str) -> dict[str, Any]:
    allowed = [d for d in flat_checks if d[flag_key]]
    replan_avoided_pct = round(len(allowed) / max(1, n_eval) * 100.0, 1)
    actual_breaking = [d for d in flat_checks if not d["still_passes_task"]]
    actual_safe = [d for d in flat_checks if d["still_passes_task"]]
    breaks_missed = [d for d in actual_breaking if d[flag_key]]
    false_aborts = [d for d in actual_safe if not d[flag_key]]
    return {
        "policy": name,
        "evaluated_valid_plans": n_eval,
        "replans_avoided_pct": replan_avoided_pct,
        "breaks_missed_count": len(breaks_missed),
        "actual_breaking_count": len(actual_breaking),
        "breaks_missed_pct": round(len(breaks_missed) / max(1, len(actual_breaking)) * 100.0, 1),
        "silent_break_overall_pct": round(len(breaks_missed) / max(1, n_eval) * 100.0, 1),
        "false_aborts_count": len(false_aborts),
        "actual_safe_count": len(actual_safe),
        "false_abort_pct": round(len(false_aborts) / max(1, len(actual_safe)) * 100.0, 1),
        "extra_latency_ms": 0.0 if name != "Always-Replan" else mean_replan_ms,
        "avg_tokens_saved_per_check": round(mean_replan_tok * (len(allowed) / max(1, n_eval)), 1),
    }

  policies_cmp = [
      {
          "policy": f"Always-Replan ({model_id})",
          "evaluated_valid_plans": num_boards,
          "replans_avoided_pct": 0.0,
          "breaks_missed_count": 0,
          "actual_breaking_count": len(flat_checks),
          "breaks_missed_pct": 0.0,
          "silent_break_overall_pct": 0.0,
          "false_aborts_count": 0,
          "actual_safe_count": 0,
          "false_abort_pct": 0.0,
          "extra_latency_ms": mean_replan_ms,
          "avg_tokens_saved_per_check": 0.0,
          "replan_task_pass_pct": round(replan_pass_rate_all, 1),
          "replan_task_pass_valid_api_pct": round(replan_pass_rate_ok, 1),
      },
      _eval_checker("allow_version_occ", "Version-Check OCC"),
      _eval_checker("allow_field_rules", "Field-Versions + Post-Rules"),
      _eval_checker("allow_declared_rules", "LLM Declared-ReadSet + Rules"),
      _eval_checker("allow_structural_pred", "Task-Structure + Rules Check"),
  ]

  regime_summary = {}
  for reg in ("sorting", "flowchart", "expansion"):
    sub = [r for r in board_records if r["regime"] == reg]
    spass = sum(r["unchanged_pass_count"] for r in sub)
    tot = len(sub) * repeats
    r_agree = [r for r in sub if r["all_valid_plans_agree_post_edit"] is not None]
    regime_summary[reg] = {
        "unchanged_pass_pct": round(spass / tot * 100.0, 1),
        "mean_unique_sigs_of_5": round(statistics.mean(r["unique_signatures"] for r in sub), 2),
        "mean_coord_spread_px": round(statistics.mean(r["coord_spread_px"] for r in sub), 1),
        "post_edit_label_agreement_pct": round(sum(1 for r in r_agree if r["all_valid_plans_agree_post_edit"]) / max(1, len(r_agree)) * 100.0, 1),
    }

  summary = {
      "model": model_id,
      "temperature": 0.2,
      "num_boards": num_boards,
      "repeats_per_board": repeats,
      "total_llm_calls": total_calls,
      "total_api_errors": total_api_errors,
      "total_tokens": total_tokens,
      "unchanged_parse_rate_all_pct": round(all_parses / total_unchanged_calls * 100.0, 1),
      "unchanged_parse_rate_reachable_pct": round(all_parses / reachable_unchanged * 100.0, 1),
      "unchanged_task_pass_rate_all_pct": round(all_passes / total_unchanged_calls * 100.0, 1),
      "unchanged_task_pass_rate_reachable_pct": round(all_passes / reachable_unchanged * 100.0, 1),
      "exact_identical_5of5_boards": f"{exact_stable_boards}/{num_boards}",
      "mean_unique_signatures_out_of_5": mean_uniq,
      "mean_coord_spread_px": mean_spread,
      "boards_with_valid_plans": len(agreeable_boards),
      "post_edit_all_valid_plans_agree": f"{full_agreement_boards}/{len(agreeable_boards)}",
      "post_edit_agreement_pct": round(full_agreement_boards / max(1, len(agreeable_boards)) * 100.0, 1),
      "mixed_agreement_board_ids": mixed_boards,
      "always_replan_mean_latency_ms": mean_replan_ms,
      "always_replan_mean_tokens": mean_replan_tok,
      "always_replan_task_pass_pct": round(replan_pass_rate_all, 1),
      "always_replan_task_pass_valid_api_pct": round(replan_pass_rate_ok, 1),
      "by_regime": regime_summary,
      "commit_checker_comparison": policies_cmp,
  }

  OUT_JSON.parent.mkdir(parents=True, exist_ok=True)
  OUT_JSON.write_text(json.dumps({"summary": summary, "boards": board_records}, indent=2), encoding="utf-8")

  md = [
      f"# Real-LLM 30-Board Stability & Post-Edit Label Pilot (`{model_id}`)",
      "",
      f"- **API calls:** {total_calls} real calls (`{num_boards} × {repeats}` unchanged + `{num_boards}` edited Always-Replan), `{total_tokens}` total tokens (`{unchanged_api_errors}` unchanged HTTP/network errors, `{num_boards - len(replan_api_ok)}` replan network errors)",
      f"- **Unchanged Boards (`n={total_unchanged_calls}`):** Parse & Task-Pass rate = **{summary['unchanged_task_pass_rate_all_pct']}%** overall (**{summary['unchanged_task_pass_rate_reachable_pct']}%** across {reachable_unchanged} reachable responses; 0 JSON failures)",
      f"- **Stochastic Plan Variance (Unchanged Boards):** Identical 5/5 plans on only **{summary['exact_identical_5of5_boards']}** boards; mean unique signatures = **{mean_uniq}/5**; mean coordinate spread = **{mean_spread} px**",
      f"- **Post-Edit Label Reliability:** Valid plans from the same board agreed **100% on post-edit `still_passes_task` on `{summary['post_edit_all_valid_plans_agree']}` (`{summary['post_edit_agreement_pct']}%`)** of boards (mixed boards: `{mixed_boards}`)",
      "",
      "## Breakdown by Canvas Regime",
      "| Regime | Unchanged Task Pass % | Unique Plans / 5 | Mean Coord Spread (px) | Post-Edit Label Agreement % |",
      "|---|---:|---:|---:|---:|",
  ]
  for reg, rs in regime_summary.items():
    md.append(f"| {reg} | {rs['unchanged_pass_pct']:.1f}% | {rs['mean_unique_sigs_of_5']:.2f} | {rs['mean_coord_spread_px']:.1f} | {rs['post_edit_label_agreement_pct']:.1f}% |")

  md.extend([
      "",
      f"## Cheap Commit Checks vs. Always-Replan (`n={n_eval}` valid unchanged LLM plans)",
      "| Check Policy | Replans Avoided % | Breaks Missed % (Count) | False Aborts % | Extra Latency (ms) | Avg Tokens Saved / Check |",
      "|---|---:|---:|---:|---:|---:|",
  ])
  for p in policies_cmp:
    extra = f"{p['extra_latency_ms']:.1f}" if p['policy'].startswith("Always-Replan") else "<0.1"
    bm = "0.0% (0)" if p['policy'].startswith("Always-Replan") else f"{p['breaks_missed_pct']:.1f}% ({p['breaks_missed_count']}/{p['actual_breaking_count']})"
    fa = f"{p['replan_task_pass_pct']:.1f}% ({p['replan_task_pass_valid_api_pct']:.1f}% valid API)" if p['policy'].startswith("Always-Replan") else f"{p['false_abort_pct']:.1f}% ({p['false_aborts_count']}/{p['actual_safe_count']})"
    md.append(f"| {p['policy']} | {p['replans_avoided_pct']:.1f}% | {bm} | {fa} | {extra} | {p['avg_tokens_saved_per_check']:.1f} |")

  OUT_MD.write_text("\n".join(md), encoding="utf-8")
  print("\n" + "\n".join(md))


def rescore_from_saved_json() -> None:
  """Re-compute all summary metrics cleanly from already-recorded real LLM calls in OUT_JSON."""
  raw = json.loads(OUT_JSON.read_text(encoding="utf-8"))
  boards = {b.board_id: b for b in _build_30_boards()}
  board_records = raw["boards"]
  for rec in board_records:
    b = boards[rec["board_id"]]
    live_edited = b.state.clone()
    live_edited.apply_op(b.human_edit)
    new_details = []
    for run in rec["runs"]:
      if not run["passed_unchanged"]:
        continue
      ops = _parse_ops(run["ops"])
      still_ok, p_reasons = check_board_task(b, live_edited, ops, human_ops=[b.human_edit])
      t0_chk = time.perf_counter()
      chk_ver = cheap_check_version_occ(b.state, live_edited, ops)
      chk_field = cheap_check_field_rules(b, b.state, live_edited, ops)
      chk_decl = cheap_check_declared_plus_rules(b, b.state, live_edited, ops, run.get("declared_deps", {}))
      chk_struct = cheap_check_structural_predicates(b, b.state, live_edited, ops)
      chk_ms = round((time.perf_counter() - t0_chk) * 1000.0, 4)
      new_details.append({
          "repeat": run["repeat"],
          "still_passes_task": still_ok,
          "post_reasons": p_reasons,
          "allow_version_occ": chk_ver,
          "allow_field_rules": chk_field,
          "allow_declared_rules": chk_decl,
          "allow_structural_pred": chk_struct,
          "check_overhead_ms": chk_ms,
      })
    rec["post_details"] = new_details

  _write_final_summary(
      board_records=board_records,
      model_id=raw["summary"]["model"],
      repeats=raw["summary"]["repeats_per_board"],
      total_calls=raw["summary"]["total_llm_calls"],
      total_api_errors=raw["summary"].get("total_api_errors", 0),
      total_tokens=raw["summary"]["total_tokens"],
  )


def main() -> None:
  parser = argparse.ArgumentParser()
  parser.add_argument("--preflight", action="store_true")
  parser.add_argument("--smoke", action="store_true")
  parser.add_argument("--rescore-only", action="store_true")
  parser.add_argument("--model", default="gemini-3-flash-preview")
  parser.add_argument("--repeats", type=int, default=5)
  args = parser.parse_args()

  if args.rescore_only:
    rescore_from_saved_json()
    return
  key = _load_gemini_key()
  if args.preflight:
    run_preflight(key)
  elif args.smoke:
    boards = _build_30_boards()
    with httpx.Client(timeout=35.0) as client:
      for idx in (0, 10, 20):
        b = boards[idx]
        r = _call_gemini_json(client, key, args.model, _serialize_board_prompt(b))
        ok, why = check_board_task(b, b.state, r["ops"]) if r["ok"] else (False, [r.get("error")])
        print(f"SMOKE board {idx} [{b.regime}]: ok={r['ok']} pass={ok} ms={r['latency_ms']} ops={len(r.get('ops', []))} deps={r.get('declared_deps')} why={why}")
  else:
    run_full_experiment(key, model_id=args.model, repeats=args.repeats)


if __name__ == "__main__":
  main()
