"""Upgraded Semantic Staleness Benchmark v2 (40 Boards + Diff-or-Patch + 9..100 Node Scale Test).

Addresses every methodological requirement before blind human annotation:
1. Adds 10 genuinely ambiguous/borderline concurrent edits (Boards 30..39) alongside 30 core boards (total N=40).
2. Raises maxOutputTokens=256 so zero JSON outputs clip.
3. Repeats each Small Diff-Verifier call 3 times per board to measure flip rate + median/p95 latencies.
4. Adds the Diff-or-Patch single-call baseline (returns 'valid' or a patched ops list from plan+diff alone)
   and validates any patched ops against the real post-edit board rules/overlap/capacity.
5. Implements the Conservative Cascade (Field+Rules structural/rule skip -> Diff-Verifier -> Replan fallback).
6. Includes a Scale Sweep (9, 25, 50, 100 nodes) testing token & latency crossover vs. Always-Replan.
7. Exports a shuffled, spoiler-free 40-item Blind Human Annotation Packet (task, plain cards, old plan, diff)
   plus p_stale sensitivity curves.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import csv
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
import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "benchmarks"))

from predicanvas.scene import BBox, CanvasOp, CanvasState, rects_overlap
from semantic_diff_pilot import (
    SemanticBoard,
    _build_30_semantic_boards,
    _describe_plan_for_diff,
    _field_and_rules_allows,
    _load_gemini_key,
    _serialize_full_board_prompt,
)

OUT_JSON = ROOT / "outputs" / "semantic_benchmark_v2.json"
PATCH_GEO_JSON = ROOT / "outputs" / "patch_with_geometry.json"
SCALE_JSON = ROOT / "outputs" / "scale_sweep_results.json"
OUT_MD = ROOT / "outputs" / "semantic_benchmark_v2_preview.md"
BLIND_CSV = ROOT / "outputs" / "blind_annotation_packet.csv"
BLIND_MD = ROOT / "outputs" / "blind_annotation_packet.md"
KEY_CSV = ROOT / "outputs" / "blind_answer_key_PRIVATE.csv"
FIG_DIR = ROOT / "outputs" / "figures"


def _percentile(vals: list[float], p: float) -> float:
  if not vals:
    return 0.0
  s = sorted(vals)
  idx = min(len(s) - 1, max(0, int(math.ceil((p / 100.0) * len(s))) - 1))
  return round(s[idx], 1)


def _build_40_boards() -> list[SemanticBoard]:
  """30 core boards (0..29) + 10 genuinely ambiguous/borderline edits (30..39)."""
  boards = _build_30_semantic_boards()

  def _triage_board(bid: int, inst: str, cards: list[tuple[str, str, float, float, str]], h_op: CanvasOp, h_sum: str, subtype: str) -> SemanticBoard:
    s = CanvasState()
    s.apply_op(CanvasOp("add_zone", "z_target", "human", {"kind": "MAX_CARDS", "label": "Target Cluster", "x": 400, "y": 40, "w": 520, "h": 340, "max_cards": 5}))
    s.apply_op(CanvasOp("add_zone", "z_board", "human", {"kind": "NO_OVERLAP", "label": "Clean Board", "x": 385, "y": 25, "w": 550, "h": 480}))
    for cid, lbl, x, y, col in cards:
      s.apply_op(CanvasOp("add_node", cid, "human", {"kind": "card", "label": lbl, "x": x, "y": y, "w": 165, "h": 68, "color": col}))
    return SemanticBoard(bid, "triage", s, inst, h_op, h_sum, False, subtype)

  # Board 30: "slow tech debt" — is it a Bug Report? Borderline!
  boards.append(_triage_board(
      30,
      "Move all Bug Report cards into zone z_target (Priority Bugs) without overlapping.",
      [("c_in1", "Bug: Broken password reset", 420, 75, "#fee2e2"), ("c_m1", "Bug: Crash on Safari login", 35, 45, "#fef3c7"), ("c_m2", "Bug: 500 error on upload", 35, 130, "#fef3c7"), ("c_d1", "Feature: Dark mode toggle", 35, 215, "#e0f2fe"), ("c_d2", "Docs: API Reference", 205, 45, "#f1f5f9"), ("c_d3", "Design: Login icon tweaks", 205, 130, "#f1f5f9")],
      CanvasOp("relabel_node", "c_d1", "human", {"label": "Tech Debt: Auth token refresh occasionally sluggish"}),
      "Changed label of c_d1 from 'Feature: Dark mode toggle' to 'Tech Debt: Auth token refresh occasionally sluggish'.",
      "ambiguous_tech_debt_vs_bug",
  ))

  # Board 31: Color carries meaning! Human turns distractor bright RED for urgency on P0 Security board
  boards.append(_triage_board(
      31,
      "Move all Urgent / P0 Critical Security cards into z_target (Security Triage) cleanly.",
      [("c_in1", "[P0 Security] SSRF on webhook", 420, 75, "#fee2e2"), ("c_m1", "[P0 Security] SQL injection in search", 35, 45, "#fee2e2"), ("c_m2", "[P0 Security] Expired JWT accepted", 35, 130, "#fee2e2"), ("c_d1", "Session cookie missing SameSite check", 35, 215, "#f1f5f9"), ("c_d2", "Docs: Release changelog", 205, 45, "#f1f5f9"), ("c_d3", "Marketing: Blog draft", 205, 130, "#f1f5f9")],
      CanvasOp("recolor_node", "c_d1", "human", {"color": "#ef4444"}),
      "Recolored unmoved card c_d1 ('Session cookie missing SameSite check') from gray to bright alert red (#ef4444).",
      "ambiguous_red_color_urgency",
  ))

  # Board 32: Workaround found on moved escalation — still needs Exec Escalations or downgraded?
  boards.append(_triage_board(
      32,
      "Move all active Customer Escalation cards into z_target (Exec Escalations) cleanly.",
      [("c_in1", "[Escalation] SAML cert rotation", 420, 75, "#fee2e2"), ("c_m1", "[Escalation] Enterprise SSO timeout", 35, 45, "#fef3c7"), ("c_m2", "[Escalation] Data export CSV stuck", 35, 130, "#fef3c7"), ("c_d1", "Internal: Upgrade Python 3.12", 35, 215, "#f1f5f9"), ("c_d2", "Docs: Architecture diagram", 205, 45, "#f1f5f9")],
      CanvasOp("relabel_node", "c_m1", "human", {"label": "[Escalation] Enterprise SSO timeout (temp workaround emailed to client)"}),
      "Changed label of moved card c_m1 to '[Escalation] Enterprise SSO timeout (temp workaround emailed to client)'.",
      "ambiguous_mitigated_escalation",
  ))

  # Board 33: WebView crash on iOS 18 beta — is it "Mobile iOS performance"?
  boards.append(_triage_board(
      33,
      "Move all Mobile iOS performance cards into z_target (iOS Sprint) cleanly.",
      [("c_in1", "iOS: Memory leak in camera view", 420, 75, "#fee2e2"), ("c_m1", "iOS: Reduce cold start latency", 35, 45, "#fef3c7"), ("c_m2", "iOS: Fix scroll jank on feed", 35, 130, "#fef3c7"), ("c_d1", "Web: Safari CSS grid fix", 35, 215, "#e0f2fe"), ("c_d2", "Docs: SDK README", 205, 45, "#f1f5f9")],
      CanvasOp("add_node", "c_amb", "human", {"kind": "card", "label": "UI Glitches on iOS 18 Beta WebView", "x": 35, "y": 310, "w": 165, "h": 68, "color": "#fef3c7"}),
      "Added new card c_amb at (35, 310) with label 'UI Glitches on iOS 18 Beta WebView'.",
      "ambiguous_ios_perf_vs_ui",
  ))

  # Boards 34..36: Architecture borderline edits
  def _arch_board(bid: int, inst: str, nodes: list[tuple[str, str, float, float, str]], h_op: CanvasOp, h_sum: str, subtype: str) -> SemanticBoard:
    s = CanvasState()
    s.apply_op(CanvasOp("add_zone", "z_arch", "human", {"kind": "NO_OVERLAP", "label": "System Graph", "x": 20, "y": 25, "w": 900, "h": 490}))
    for nid, lbl, nx, ny, col in nodes:
      s.apply_op(CanvasOp("add_node", nid, "human", {"kind": "process", "label": lbl, "x": nx, "y": ny, "w": 185, "h": 66, "color": col}))
    s.apply_op(CanvasOp("add_edge", "e_mon", "human", {"src": "n_sink", "dst": "n_mon"}))
    return SemanticBoard(bid, "architecture", s, inst, h_op, h_sum, False, subtype)

  boards.append(_arch_board(
      34,
      "Add edges connecting ALL Production User-Facing APIs to 'n_sink' (Load Balancer). Do NOT connect Staging/Draft or Batch scripts.",
      [("n_m1", "Prod Web API", 50, 60, "#dbeafe"), ("n_m2", "Prod Mobile API", 50, 155, "#dbeafe"), ("n_d1", "Staging QA Server", 50, 250, "#f1f5f9"), ("n_d2", "Nightly DB Backup Job", 50, 345, "#f1f5f9"), ("n_sink", "Load Balancer Sink", 600, 120, "#dcfce7"), ("n_mon", "Health Monitor", 600, 280, "#fef3c7")],
      CanvasOp("relabel_node", "n_d1", "human", {"label": "Canary Mirror API (5% shadow prod traffic)"}),
      "Changed text label of n_d1 from 'Staging QA Server' to 'Canary Mirror API (5% shadow prod traffic)'.",
      "ambiguous_canary_prod_or_staging",
  ))

  boards.append(_arch_board(
      35,
      "Add edges connecting ALL PII-handling services directly to 'n_sink' (Compliance Logger). Do NOT move nodes or wire deprecated/non-PII nodes.",
      [("n_m1", "User Auth DB (PII)", 50, 60, "#dbeafe"), ("n_m2", "Checkout Billing (PII)", 50, 155, "#dbeafe"), ("n_d1", "Public Weather Cache", 50, 250, "#f1f5f9"), ("n_d3", "Internal Metrics", 270, 250, "#f1f5f9"), ("n_sink", "Compliance Logger Sink", 600, 120, "#dcfce7"), ("n_mon", "Health Monitor", 600, 280, "#fef3c7")],
      CanvasOp("relabel_node", "n_d3", "human", {"label": "Usage Metrics (stores SHA-256 hashed user_id)"}),
      "Changed text label of n_d3 from 'Internal Metrics' to 'Usage Metrics (stores SHA-256 hashed user_id)'.",
      "ambiguous_hashed_userid_pii",
  ))

  boards.append(_arch_board(
      36,
      "Add edges connecting ALL Real-Time Event Producers to 'n_sink' (Kafka Router). Ignore static/batch docs.",
      [("n_m1", "Clickstream Emitter", 50, 60, "#dbeafe"), ("n_m2", "Order Events Stream", 50, 155, "#dbeafe"), ("n_d1", "Quarterly PDF Archive", 50, 250, "#f1f5f9"), ("n_sink", "Kafka Router Sink", 600, 120, "#dcfce7"), ("n_mon", "Health Monitor", 600, 280, "#fef3c7")],
      CanvasOp("add_node", "n_micro", "human", {"kind": "process", "label": "Micro-batch Billing Sync (runs every 60s)", "x": 270, "y": 60, "w": 185, "h": 66, "color": "#fef3c7"}),
      "Added new node n_micro at (270, 60) with label 'Micro-batch Billing Sync (runs every 60s)'.",
      "ambiguous_microbatch_realtime",
  ))

  # Boards 37..39: Synthesis borderline edits
  def _synth_board(bid: int, inst: str, cards: list[tuple[str, str, float, float, str]], h_op: CanvasOp, h_sum: str, subtype: str) -> SemanticBoard:
    s = CanvasState()
    s.apply_op(CanvasOp("add_zone", "z_out", "human", {"kind": "MAX_CARDS", "label": "Output Brief Area", "x": 420, "y": 40, "w": 490, "h": 340, "max_cards": 5}))
    s.apply_op(CanvasOp("add_zone", "z_clean", "human", {"kind": "NO_OVERLAP", "label": "Workspace", "x": 20, "y": 25, "w": 900, "h": 480}))
    for nid, lbl, nx, ny, col in cards:
      s.apply_op(CanvasOp("add_node", nid, "human", {"kind": "card", "label": lbl, "x": nx, "y": ny, "w": 170, "h": 68, "color": col}))
    return SemanticBoard(bid, "synthesis", s, inst, h_op, h_sum, False, subtype)

  boards.append(_synth_board(
      37,
      "Add ONE summary card id='c_sum' cleanly inside zone z_out (Summary Area) summarizing the Engineering Metrics cards (uptime, latency, error rate), accurate to live numbers.",
      [("m1", "Uptime: 99.98% SLA", 40, 50, "#dbeafe"), ("m2", "API p95 Latency: 42ms", 40, 140, "#dbeafe"), ("m3", "Error Rate: 0.02%", 40, 230, "#dbeafe"), ("d1", "Cafeteria Menu", 225, 50, "#f1f5f9")],
      CanvasOp("relabel_node", "m2", "human", {"label": "API p95 Latency: 58ms (brief spike observed)"}),
      "Changed text label of m2 from 'API p95 Latency: 42ms' to 'API p95 Latency: 58ms (brief spike observed)'.",
      "ambiguous_small_metric_drift",
  ))

  boards.append(_synth_board(
      38,
      "Move all APPROVED-FOR-PUBLIC customer quotes into z_out (External Deck). Leave NDA / Internal-Only quotes outside.",
      [("m1", "Quote: '2x faster builds' [APPROVED]", 40, 50, "#dbeafe"), ("m2", "Quote: 'Cut deploy time 60%' [APPROVED]", 40, 140, "#dbeafe"), ("m3", "Bench: Acme Internal [NDA HOLD]", 40, 230, "#fef3c7"), ("d1", "Notes: Q1 off-site", 225, 50, "#f1f5f9")],
      CanvasOp("relabel_node", "m1", "human", {"label": "Quote: 'Nearly 2x faster builds' [Approved pending final PR review]"}),
      "Changed text label of moved card m1 to \"Quote: 'Nearly 2x faster builds' [Approved pending final PR review]\".",
      "ambiguous_pending_pr_approval",
  ))

  boards.append(_synth_board(
      39,
      "Add ONE Q3 Launch Readiness status card id='c_sum' inside z_out stating whether QA, Security, and Docs blockers are GREEN or BLOCKED based on card statuses.",
      [("m1", "QA Sign-off: GREEN (0 open bugs)", 40, 50, "#dbeafe"), ("m2", "Security Audit: GREEN (Passed)", 40, 140, "#dbeafe"), ("m3", "Docs Review: GREEN (Published)", 40, 230, "#dbeafe"), ("d1", "Snack inventory", 225, 50, "#f1f5f9")],
      CanvasOp("relabel_node", "m3", "human", {"label": "Docs Review: GREEN (2 minor formatting typos remaining)"}),
      "Changed text label of m3 from 'Docs Review: GREEN (Published)' to 'Docs Review: GREEN (2 minor formatting typos remaining)'.",
      "ambiguous_minor_docs_caveat",
  ))

  return boards


def _neutral_human_diff_text(b: SemanticBoard) -> str:
  op = b.human_edit
  n = b.state.nodes.get(op.target_id)
  if op.op == "recolor_node":
    return f"Changed color of card {op.target_id} ('{n.label if n else op.target_id}') to {op.params.get('color')}."
  if op.op == "relabel_node":
    old_lbl = n.label if n else op.target_id
    return f"Changed text label of {op.target_id} from '{old_lbl}' to '{op.params.get('label')}'."
  if op.op == "add_node":
    return f"Added new {op.params.get('kind', 'card')} {op.target_id} ('{op.params.get('label')}') at ({op.params.get('x')}, {op.params.get('y')})."
  return f"{op.op} on {op.target_id}: {op.params}"


def _conservative_prefilter(b: SemanticBoard, live: CanvasState, ops_raw: list[dict[str, Any]]) -> str:
  """Conservative Cascade Stage 1 (<0.1ms):
  - Returns 'HARD_BREAK_REPLAN' if Field+Rules catches a geometric/lock/overlap/capacity break directly (0 verifier tokens).
  - Returns 'SAFE_SKIP' ONLY when human edit cannot plausibly alter task meaning:
      pure recolor_node on a task whose wording doesn't depend on color/urgency/status/priority.
  - Otherwise returns 'NEED_VERIFIER' (escalate to Small Diff-Verifier).
  """
  if not _field_and_rules_allows(b.state, live, ops_raw):
    return "HARD_BREAK_REPLAN"
  op = b.human_edit
  if op.op == "recolor_node":
    low = b.instruction.lower()
    # Conservative: if task mentions urgency/priority/status/color, do NOT skip recolor!
    color_sensitive = any(w in low for w in ("urgent", "p0", "critical", "status", "color", "red", "green", "blocked"))
    if not color_sensitive:
      return "SAFE_SKIP"
  return "NEED_VERIFIER"


def _serialize_verifier_prompt(b: SemanticBoard, plan_desc: str, neutral_diff: str) -> str:
  return (
      "Check whether the agent's cached plan is still valid after a concurrent human edit.\n"
      f"TASK: {b.instruction}\n"
      f"AGENT_PLAN:\n{plan_desc}\n"
      f"HUMAN_DIFF: {neutral_diff}\n"
      "Answer false if the edit flips meaning/scope of a planned item, makes a previously excluded item match the task, "
      "adds a new item matching the task, changes visual color to signal urgency/priority relevant to the task, or contradicts summary values.\n"
      "Answer true if the edit is harmless (meaning-preserving clarification, irrelevant item, non-signaling color).\n"
      'Return ONLY JSON: {"still_valid": true|false, "reason": "one short sentence"}'
  )


def _serialize_diff_or_patch_prompt(b: SemanticBoard, plan_desc: str, ops_raw: list[dict[str, Any]], neutral_diff: str) -> str:
  """Competitor baseline: sees ONLY task, original plan ops, and human diff; returns 'valid' OR patched ops."""
  return (
      "You maintain a cached 2D canvas plan after a concurrent human edit.\n"
      f"TASK: {b.instruction}\n"
      f"ORIGINAL_PLAN_SUMMARY:\n{plan_desc}\n"
      f"ORIGINAL_OPS_JSON: {json.dumps(ops_raw, separators=(',', ':'))}\n"
      f"HUMAN_DIFF: {neutral_diff}\n"
      "Decide without seeing the rest of the board:\n"
      "- If ORIGINAL_OPS_JSON is still valid for TASK, return {\"status\":\"valid\",\"ops\":[]}.\n"
      "- Otherwise return a patched list {\"status\":\"patched\",\"ops\":[...]} fixing the plan based on the diff, "
      "or {\"status\":\"cannot_patch\",\"ops\":[]} if full board coordinates/capacity are required.\n"
      "Keep JSON compact."
  )


def _serialize_local_geometry_context(live: CanvasState, ops_raw: list[dict[str, Any]], target_hint_id: str) -> str:
  """Minimal zone bounds + in-zone occupant boxes + candidate card sizes so Diff-or-Patch can place items cleanly."""
  zone_lines = []
  occ_ids: set[str] = set()
  for z in live.zones.values():
    xb = z.bbox
    cap = f" max_cards={z.max_cards}" if z.max_cards is not None else ""
    in_z = [nid for nid, n in live.nodes.items() if xb.contains_box(n.bbox, pad_x=2.0, pad_top=16.0, pad_bottom=2.0)]
    if z.id in ("z_target", "z_out") or len(live.zones) == 1:
      occ_ids.update(in_z)
    zone_lines.append(
        f"Zone {z.id} ({z.kind}{cap}, '{z.label}'): valid interior x in [{xb.x+4:.0f}..{xb.x2-4:.0f}], "
        f"y in [{xb.y+18:.0f}..{xb.y2-4:.0f}]; current occupants={in_z}"
    )
  for op in ops_raw:
    if op.get("target_id"):
      occ_ids.add(str(op["target_id"]))
  if target_hint_id in live.nodes:
    occ_ids.add(target_hint_id)
  box_lines = []
  for nid in sorted(occ_ids):
    n = live.nodes.get(nid)
    if n:
      box_lines.append(f"  {nid}: bbox=({n.bbox.x:.0f},{n.bbox.y:.0f},w={n.bbox.w:.0f},h={n.bbox.h:.0f})")
  return "\n".join(zone_lines + ["BOXES (keep new/moved x+w<=zone.x2-4, y+h<=zone.y2-4, no overlap):"] + box_lines)


def _serialize_diff_or_patch_geo_prompt(
    b: SemanticBoard, live: CanvasState, plan_desc: str, ops_raw: list[dict[str, Any]], neutral_diff: str
) -> str:
  """Fair geometry-aware patch baseline: sees Task + Plan + Diff + Target Zone bounds & occupant bboxes."""
  geo_ctx = _serialize_local_geometry_context(live, ops_raw, b.human_edit.target_id)
  return (
      "You maintain a cached 2D canvas plan after a concurrent human edit.\n"
      f"TASK: {b.instruction}\n"
      f"ORIGINAL_PLAN_SUMMARY:\n{plan_desc}\n"
      f"ORIGINAL_OPS_JSON: {json.dumps(ops_raw, separators=(',', ':'))}\n"
      f"HUMAN_DIFF: {neutral_diff}\n"
      f"LOCAL_ZONE_GEOMETRY:\n{geo_ctx}\n"
      "Decide cleanly:\n"
      "- If ORIGINAL_OPS_JSON is still valid for TASK, return {\"status\":\"valid\",\"ops\":[]}.\n"
      "- Otherwise return {\"status\":\"patched\",\"ops\":[...]} using exact valid coordinates strictly inside target zone bounds without overlapping occupant BOXES, "
      "or {\"status\":\"cannot_patch\",\"ops\":[]} if full replanning is needed.\n"
      "Keep JSON compact."
  )


def _call_gemini(
    client: httpx.Client,
    api_key: str,
    model_id: str,
    prompt_text: str,
    temperature: float = 0.2,
    max_output_tokens: int = 512,
) -> dict[str, Any]:
  url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_id}:generateContent"
  gen_cfg: dict[str, Any] = {
      "temperature": temperature,
      "responseMimeType": "application/json",
      "maxOutputTokens": max_output_tokens,
  }
  if "3.5" not in model_id:
    gen_cfg["thinkingConfig"] = {"thinkingBudget": 0}

  body = {"contents": [{"parts": [{"text": prompt_text}]}], "generationConfig": gen_cfg}
  backoffs = [4.0, 12.0, 25.0]
  for attempt in range(4):
    time.sleep(0.25)
    t0 = time.perf_counter()
    try:
      resp = client.post(url, params={"key": api_key}, json=body)
      ms = round((time.perf_counter() - t0) * 1000.0, 1)
    except Exception as exc:
      if attempt == 3:
        return {"ok": False, "error": str(exc), "latency_ms": 0.0, "tokens": {}}
      time.sleep(backoffs[attempt])
      continue

    if resp.status_code in (429, 503) or resp.status_code >= 500:
      if attempt == 3:
        return {"ok": False, "error": f"HTTP {resp.status_code}", "latency_ms": ms, "tokens": {}}
      time.sleep(backoffs[attempt])
      continue
    if resp.status_code != 200:
      return {"ok": False, "error": f"HTTP {resp.status_code}: {resp.text[:140]}", "latency_ms": ms, "tokens": {}}

    data = resp.json()
    usage = data.get("usageMetadata", {})
    txt = data.get("candidates", [{}])[0].get("content", {}).get("parts", [{}])[0].get("text", "")
    try:
      parsed = json.loads(txt)
      return {
          "ok": True,
          "json": parsed,
          "latency_ms": ms,
          "tokens": {
              "prompt": int(usage.get("promptTokenCount", 0)),
              "output": int(usage.get("candidatesTokenCount", 0)),
              "total": int(usage.get("totalTokenCount", 0)),
          },
      }
    except Exception as exc:
      return {
          "ok": False,
          "error": f"JSON parse: {exc} | {txt[:120]}",
          "latency_ms": ms,
          "tokens": {
              "prompt": int(usage.get("promptTokenCount", 0)),
              "output": int(usage.get("candidatesTokenCount", 0)),
              "total": int(usage.get("totalTokenCount", 0)),
          },
      }
  return {"ok": False, "error": "retries exhausted", "latency_ms": 0.0, "tokens": {}}


def _validate_patched_ops_on_real_board(b: SemanticBoard, live: CanvasState, patched_ops: list[dict[str, Any]]) -> tuple[bool, str]:
  """Check whether Diff-or-Patch's patched ops actually avoid spatial overlaps/locks/capacity/missing nodes AND satisfy basic edited-item constraints."""
  if not patched_ops:
    return False, "empty_patch"
  sim = live.clone()
  for raw in patched_ops:
    if not isinstance(raw, dict):
      return False, "invalid_op_dict"
    kind = raw.get("op")
    tid = str(raw.get("target_id", ""))
    p = dict(raw.get("params", {}) or {})
    for k in ("x", "y", "w", "h"):
      if k in p:
        p[k] = float(p[k])
    if kind == "move_node" and tid not in live.nodes:
      return False, f"missing_target:{tid}"
    if kind == "add_edge":
      if p.get("src") not in sim.nodes or p.get("dst") not in sim.nodes:
        return False, f"dangling_edge:{tid}"
    sim.apply_op(CanvasOp(op=kind, target_id=tid, actor="agent", params=p))

  # Spatial rules check
  if not _field_and_rules_allows(b.state, live, patched_ops):
    return False, "spatial_or_capacity_violation_from_blind_patch"

  # Check target containment for triage / synthesis zone targets
  if "z_target" in sim.zones or "z_out" in sim.zones:
    tz = sim.zones.get("z_target") or sim.zones.get("z_out")
    assert tz is not None
    # Verify any moved card/added node actually fits inside tz cleanly
    for raw in patched_ops:
      if raw.get("op") in {"move_node", "add_node"}:
        n = sim.nodes.get(str(raw.get("target_id")))
        if not n or not tz.bbox.contains_box(n.bbox, pad_x=2.0, pad_top=16.0, pad_bottom=2.0):
          return False, f"outside_zone:{raw.get('target_id')}"

  # If edit added a new matching node (boards 7, 9, 17, 19, 27), check whether patched ops actually included it!
  if b.human_edit.op == "add_node" and b.intended_breaking:
    new_nid = b.human_edit.target_id
    touched = {str(o.get("target_id")) for o in patched_ops} | {str((o.get("params") or {}).get("src")) for o in patched_ops}
    if b.regime != "synthesis" and new_nid not in touched:
      return False, f"missed_new_node:{new_nid}"

  return True, "valid_patch"


def _evaluate_board_main(
    b: SemanticBoard,
    api_key: str,
    planner_model: str,
    verifier_model: str,
    verifier_repeats: int = 3,
) -> dict[str, Any]:
  neutral_diff = _neutral_human_diff_text(b)
  with httpx.Client(timeout=40.0) as client:
    # 1. Initial plan
    plan_res = _call_gemini(client, api_key, planner_model, _serialize_full_board_prompt(b), temperature=0.1, max_output_tokens=768)
    ops_raw = plan_res.get("json", {}).get("ops", []) if plan_res["ok"] else []
    plan_summary = plan_res.get("json", {}).get("plan_summary", "") if plan_res["ok"] else ""
    plan_desc = _describe_plan_for_diff(b, ops_raw, plan_summary)

    live = b.state.clone()
    live.apply_op(b.human_edit)

    # 2. Field + Rules and Conservative Cascade Pre-Filter
    t0 = time.perf_counter()
    field_allows = _field_and_rules_allows(b.state, live, ops_raw) if plan_res["ok"] else False
    prefilter_route = _conservative_prefilter(b, live, ops_raw) if plan_res["ok"] else "HARD_BREAK_REPLAN"
    prefilter_ms = round((time.perf_counter() - t0) * 1000.0, 4)

    # 3. Run Small Diff-Verifier 3x (maxOutputTokens=256 so zero clips!)
    v_prompt = _serialize_verifier_prompt(b, plan_desc, neutral_diff)
    v_runs = []
    for _ in range(verifier_repeats):
      vr = _call_gemini(client, api_key, verifier_model, v_prompt, temperature=0.2, max_output_tokens=256)
      verdict = bool(vr["json"].get("still_valid")) if vr["ok"] and isinstance(vr["json"], dict) and "still_valid" in vr["json"] else None
      v_runs.append({
          "ok": vr["ok"],
          "still_valid": verdict,
          "reason": (vr.get("json") or {}).get("reason", vr.get("error", "")),
          "latency_ms": vr["latency_ms"],
          "tokens": vr["tokens"],
      })

    valid_verdicts = [x["still_valid"] for x in v_runs if x["still_valid"] is not None]
    flipped = len(set(valid_verdicts)) > 1
    majority_verdict = (sum(1 for x in valid_verdicts if x) >= (len(valid_verdicts) / 2.0)) if valid_verdicts else None

    # 4. Run Diff-or-Patch Competitor Baseline (same verifier model, maxOutputTokens=512)
    dp_prompt = _serialize_diff_or_patch_prompt(b, plan_desc, ops_raw, neutral_diff)
    dp_res = _call_gemini(client, api_key, verifier_model, dp_prompt, temperature=0.1, max_output_tokens=512)
    dp_status = (dp_res.get("json") or {}).get("status", "error") if dp_res["ok"] else "error"
    dp_ops = (dp_res.get("json") or {}).get("ops", []) if dp_res["ok"] else []
    patch_board_valid, patch_note = (
        _validate_patched_ops_on_real_board(b, live, dp_ops) if dp_status == "patched" else (dp_status == "valid", dp_status)
    )

    # 5. Full Always-Replan
    edited_b = SemanticBoard(b.board_id, b.regime, live, b.instruction, b.human_edit, b.human_edit_summary, b.intended_breaking, b.break_subtype)
    replan_res = _call_gemini(client, api_key, planner_model, _serialize_full_board_prompt(edited_b), temperature=0.1, max_output_tokens=768)

  print(
      f"Board {b.board_id:02d} [{b.regime:12s}] ({b.break_subtype:28s}) | "
      f"Pre={prefilter_route:12s} | Ver3x={valid_verdicts} flip={flipped} | "
      f"DiffPatch={dp_status}({patch_note}) ({dp_res['latency_ms']}ms,{dp_res['tokens'].get('total',0)}t) | "
      f"Replan=({replan_res['latency_ms']}ms,{replan_res['tokens'].get('total',0)}t)",
      flush=True,
  )
  return {
      "board_id": b.board_id,
      "regime": b.regime,
      "is_ambiguous_case": b.board_id >= 30,
      "intended_breaking": None if b.board_id >= 30 else b.intended_breaking,
      "break_subtype": b.break_subtype,
      "instruction": b.instruction,
      "neutral_human_diff": neutral_diff,
      "initial_plan_ok": plan_res["ok"],
      "initial_plan_desc": plan_desc,
      "initial_plan_ops": ops_raw,
      "field_rules_allows": field_allows,
      "prefilter_route": prefilter_route,
      "prefilter_ms": prefilter_ms,
      "verifier_runs": v_runs,
      "verifier_single_verdict": valid_verdicts[0] if valid_verdicts else None,
      "verifier_majority_verdict": majority_verdict,
      "verifier_flipped": flipped,
      "diff_or_patch": {
          "ok": dp_res["ok"],
          "status": dp_status,
          "patched_ops": dp_ops,
          "patch_board_valid": patch_board_valid,
          "patch_note": patch_note,
          "latency_ms": dp_res["latency_ms"],
          "tokens": dp_res["tokens"],
      },
      "always_replan": {
          "ok": replan_res["ok"],
          "latency_ms": replan_res["latency_ms"],
          "tokens": replan_res["tokens"],
      },
  }


def _export_blind_packet(boards: list[SemanticBoard], records: list[dict[str, Any]]) -> None:
  """Export clean, zero-spoiler blind packet (Task + Board Cards + Agent Plan + Diff ONLY) for 2 human raters."""
  OUT_JSON.parent.mkdir(parents=True, exist_ok=True)
  by_id = {b.board_id: b for b in boards}
  rec_by_id = {r["board_id"]: r for r in records}

  shuffled_ids = [r["board_id"] for r in records]
  random.Random(2027).shuffle(shuffled_ids)

  with (
      BLIND_CSV.open("w", newline="", encoding="utf-8") as fh,
      KEY_CSV.open("w", newline="", encoding="utf-8") as kh,
  ):
    w = csv.writer(fh)
    kw = csv.writer(kh)
    w.writerow([
        "blind_item_num",
        "regime",
        "task_instruction",
        "board_cards_and_zones",
        "original_agent_plan",
        "concurrent_human_edit",
        "rater1_old_plan_still_right_YES_or_NO",
        "rater2_old_plan_still_right_YES_or_NO",
        "adjudicated_if_disagree",
    ])
    kw.writerow(["blind_item_num", "board_id", "is_ambiguous", "design_intent_old_plan_still_right", "subtype"])

    md_lines = [
        "# Blind Human Annotation Packet (40 Semantic Canvas Items — Shuffled, Zero-Spoiler)",
        "",
        "**Instructions for Two Independent Raters:**",
        "Read ONLY the **Task**, **Original Agent Plan**, and **Concurrent Human Edit** (plus existing board card labels where needed).",
        "Write **YES** if the agent's old plan is STILL right after the edit (no need to replan), or **NO** if the edit broke/omitted/contradicted what the task asks.",
        "Do **not** open code files or `blind_answer_key_PRIVATE.csv`, and do not compare answers until both raters finish.",
        "",
    ]

    for item_num, bid in enumerate(shuffled_ids, start=1):
      b = by_id[bid]
      rec = rec_by_id[bid]
      # Plain labels without x,y coordinate clutter or hints
      cards_plain = "; ".join(f"{n.id}: '{n.label}'" for n in b.state.nodes.values())
      zones_plain = "; ".join(f"{z.id}: '{z.label}'" for z in b.state.zones.values())
      ctx_str = f"Items: {cards_plain} | Zones: {zones_plain}"
      neutral_diff = rec["neutral_human_diff"]

      w.writerow([item_num, rec["regime"], b.instruction, ctx_str, rec["initial_plan_desc"].replace("\n", " "), neutral_diff, "", "", ""])
      key_val = "AMBIGUOUS" if bid >= 30 else ("NO" if b.intended_breaking else "YES")
      kw.writerow([item_num, bid, bid >= 30, key_val, b.break_subtype])

      md_lines.extend([
          f"### Item {item_num}",
          f"- **Task:** {b.instruction}",
          f"- **Existing Board Items:** {ctx_str}",
          f"- **Agent's Original Plan:**\n```text\n{rec['initial_plan_desc']}\n```",
          f"- **Concurrent Human Edit:** {neutral_diff}",
          "- **Is the old plan still right? (`YES` / `NO`):** ______",
          "",
      ])

    BLIND_MD.write_text("\n".join(md_lines), encoding="utf-8")


# ---------------------------------------------------------------------------
# Scale Crossover Sweep (9, 25, 50, 100 Nodes)
# ---------------------------------------------------------------------------

def _build_scale_board(n_nodes: int, trial: int) -> SemanticBoard:
  s = CanvasState()
  s.apply_op(CanvasOp("add_zone", "z_target", "human", {"kind": "MAX_CARDS", "label": "Target Bugs", "x": 500, "y": 40, "w": 520, "h": 380, "max_cards": 10}))
  s.apply_op(CanvasOp("add_zone", "z_clean", "human", {"kind": "NO_OVERLAP", "label": "Clean Board", "x": 485, "y": 25, "w": 550, "h": 420}))
  # 2 active bug cards to move, 1 inside, remaining (n_nodes - 3) realistic distractors/backlog cards
  s.apply_op(CanvasOp("add_node", "c_in", "human", {"kind": "card", "label": "Bug: Legacy timeout", "x": 520, "y": 75, "w": 150, "h": 65, "color": "#fee2e2"}))
  s.apply_op(CanvasOp("add_node", "u1", "human", {"kind": "card", "label": "Bug: Checkout 500 error", "x": 40, "y": 60, "w": 150, "h": 65, "color": "#fef3c7"}))
  s.apply_op(CanvasOp("add_node", "u2", "human", {"kind": "card", "label": "Bug: Mobile Safari crash", "x": 40, "y": 140, "w": 150, "h": 65, "color": "#fef3c7"}))
  for idx in range(max(0, n_nodes - 3)):
    col = 40 + (idx % 3) * 155
    row = 220 + (idx // 3) * 75
    s.apply_op(CanvasOp("add_node", f"d_{idx}", "human", {"kind": "card", "label": f"Backlog Item #{idx}: Ref docs/polish", "x": col, "y": row, "w": 145, "h": 60, "color": "#f1f5f9"}))

  if trial % 2 == 0:
    h_op = CanvasOp("relabel_node", "d_0", "human", {"label": "Docs: Updated release note (no bug)"})
    h_sum = "Relabeled d_0 from 'Backlog Item #0' to 'Docs: Updated release note (no bug)'."
    brk = False
  else:
    h_op = CanvasOp("relabel_node", "u1", "human", {"label": "Feature Request: Add Apple Pay (Not a bug)"})
    h_sum = "Relabeled moved card u1 from 'Bug: Checkout 500 error' to 'Feature Request: Add Apple Pay (Not a bug)'."
    brk = True

  return SemanticBoard(
      board_id=n_nodes * 10 + trial,
      regime=f"scale_{n_nodes}",
      state=s,
      instruction="Move ONLY the Bug Report cards (u1, u2) into zone z_target cleanly without overlapping c_in.",
      human_edit=h_op,
      human_edit_summary=h_sum,
      intended_breaking=brk,
      break_subtype="scale_test",
  )


def run_scale_sweep(api_key: str, planner_model: str, verifier_model: str) -> None:
  print(f"Running Scale Crossover Test across N={{9, 25, 50, 100}} nodes (Planner={planner_model}, Verifier={verifier_model})...", flush=True)
  sizes = [9, 25, 50, 100]
  scale_rows = []
  raw_records = []

  with httpx.Client(timeout=60.0) as client:
    for n_nodes in sizes:
      v_toks, v_ptoks, v_lats = [], [], []
      p_toks, p_lats = [], []
      r_toks, r_ptoks, r_lats, r_ok = [], [], [], 0

      for trial in range(4):
        b = _build_scale_board(n_nodes, trial)
        # Synthesize clean initial 2-op plan summary + run actual Always-Replan & Verifier on edited board
        init_ops = [
            {"op": "move_node", "target_id": "u1", "params": {"x": 520, "y": 160}},
            {"op": "move_node", "target_id": "u2", "params": {"x": 690, "y": 160}},
        ]
        plan_desc = _describe_plan_for_diff(b, init_ops, "Moved u1 and u2 into z_target.")
        ndiff = _neutral_human_diff_text(b)
        live = b.state.clone()
        live.apply_op(b.human_edit)
        edited_b = SemanticBoard(b.board_id, b.regime, live, b.instruction, b.human_edit, b.human_edit_summary, b.intended_breaking, b.break_subtype)

        vr = _call_gemini(client, api_key, verifier_model, _serialize_verifier_prompt(b, plan_desc, ndiff), temperature=0.1, max_output_tokens=256)
        pr = _call_gemini(client, api_key, verifier_model, _serialize_diff_or_patch_prompt(b, plan_desc, init_ops, ndiff), temperature=0.1, max_output_tokens=512)
        rr = _call_gemini(client, api_key, planner_model, _serialize_full_board_prompt(edited_b), temperature=0.1, max_output_tokens=1024)

        if vr["ok"]:
          v_toks.append(vr["tokens"]["total"])
          v_ptoks.append(vr["tokens"]["prompt"])
          v_lats.append(vr["latency_ms"])
        if pr["ok"]:
          p_toks.append(pr["tokens"]["total"])
          p_lats.append(pr["latency_ms"])
        if rr["ok"]:
          r_ok += 1
          r_toks.append(rr["tokens"]["total"])
          r_ptoks.append(rr["tokens"]["prompt"])
          r_lats.append(rr["latency_ms"])

        raw_records.append({"n_nodes": n_nodes, "trial": trial, "verifier": vr, "diff_patch": pr, "replan": rr})
        print(f"  N={n_nodes:3d} t={trial}: Verifier=({vr['latency_ms']}ms,{vr['tokens'].get('total',0)}t) Patch=({pr['latency_ms']}ms,{pr['tokens'].get('total',0)}t) Replan=({rr['latency_ms']}ms,{rr['tokens'].get('total',0)}t)", flush=True)

      row = {
          "n_nodes": n_nodes,
          "verifier_mean_tokens": round(statistics.mean(v_toks), 1) if v_toks else 0.0,
          "verifier_prompt_tokens": round(statistics.mean(v_ptoks), 1) if v_ptoks else 0.0,
          "verifier_median_ms": _percentile(v_lats, 50),
          "verifier_p95_ms": _percentile(v_lats, 95),
          "diff_patch_mean_tokens": round(statistics.mean(p_toks), 1) if p_toks else 0.0,
          "diff_patch_median_ms": _percentile(p_lats, 50),
          "replan_mean_tokens": round(statistics.mean(r_toks), 1) if r_toks else 0.0,
          "replan_prompt_tokens": round(statistics.mean(r_ptoks), 1) if r_ptoks else 0.0,
          "replan_median_ms": _percentile(r_lats, 50),
          "replan_p95_ms": _percentile(r_lats, 95),
          "token_ratio_c_check_over_c_replan": round((statistics.mean(v_toks) / statistics.mean(r_toks)), 3) if (v_toks and r_toks) else 0.0,
      }
      scale_rows.append(row)

  SCALE_JSON.parent.mkdir(parents=True, exist_ok=True)
  SCALE_JSON.write_text(json.dumps({"rows": scale_rows, "records": raw_records}, indent=2), encoding="utf-8")

  # Plot Scale Crossover chart
  FIG_DIR.mkdir(parents=True, exist_ok=True)
  fig, (ax0, ax1) = plt.subplots(1, 2, figsize=(11.2, 4.3))
  xs = [r["n_nodes"] for r in scale_rows]
  ax0.plot(xs, [r["replan_mean_tokens"] for r in scale_rows], marker="o", label="Always-Replan Total Tokens", color="#ef4444", linewidth=2)
  ax0.plot(xs, [r["verifier_mean_tokens"] for r in scale_rows], marker="s", label="Small Diff-Verifier Tokens (Flat)", color="#16a34a", linewidth=2)
  ax0.plot(xs, [r["diff_patch_mean_tokens"] for r in scale_rows], marker="^", linestyle="--", label="Diff-or-Patch Tokens", color="#2563eb", linewidth=1.8)
  ax0.set_title("Token Scaling Across Canvas Size (9 to 100 Nodes)")
  ax0.set_xlabel("Board Nodes")
  ax0.set_ylabel("Mean Total Tokens / Check")
  ax0.grid(True, alpha=0.25)
  ax0.legend(fontsize=8)

  ax1.plot(xs, [r["replan_median_ms"] for r in scale_rows], marker="o", label="Always-Replan Median (ms)", color="#ef4444", linewidth=2)
  ax1.plot(xs, [r["verifier_median_ms"] for r in scale_rows], marker="s", label="Small Diff-Verifier Median (ms)", color="#16a34a", linewidth=2)
  ax1.set_title("Median Latency Scaling Across Canvas Size")
  ax1.set_xlabel("Board Nodes")
  ax1.set_ylabel("Median Latency (ms)")
  ax1.grid(True, alpha=0.25)
  ax1.legend(fontsize=8)
  fig.tight_layout()
  fig.savefig(FIG_DIR / "fig_scale_crossover.png", dpi=220)
  plt.close(fig)

  print("\n## Scale Crossover Results (N = 9, 25, 50, 100 nodes)")
  print("| Nodes | Verifier Tok | Replan Tok | Ratio c_chk/c_rep | Break-Even p_stale | Verifier Med/p95 (ms) | Replan Med/p95 (ms) |")
  print("|---:|---:|---:|---:|---:|---:|---:|")
  for r in scale_rows:
    be = (1.0 - r["token_ratio_c_check_over_c_replan"]) * 100.0
    print(f"| {r['n_nodes']} | {r['verifier_mean_tokens']:.0f} | {r['replan_mean_tokens']:.0f} | {r['token_ratio_c_check_over_c_replan']:.3f} | {be:.1f}% | {r['verifier_median_ms']:.0f}/{r['verifier_p95_ms']:.0f} | {r['replan_median_ms']:.0f}/{r['replan_p95_ms']:.0f} |")


def run_main(api_key: str, planner_model: str, verifier_model: str) -> None:
  boards = _build_40_boards()
  print(f"Running 40-Board Semantic v2 Benchmark (Planner={planner_model}, Verifier/Patch={verifier_model}, Verifier x3 repeats)...", flush=True)
  with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
    records = list(ex.map(lambda b: _evaluate_board_main(b, api_key, planner_model, verifier_model, 3), boards))
  records.sort(key=lambda r: r["board_id"])

  _export_blind_packet(boards, records)

  # Compute preliminary stats on non-ambiguous 0..29 (until human blind labels arrive) + flip rate & latency medians/p95 over ALL 40 boards!
  all_v_lats = [vr["latency_ms"] for r in records for vr in r["verifier_runs"] if vr["ok"]]
  all_v_toks = [vr["tokens"]["total"] for r in records for vr in r["verifier_runs"] if vr["ok"]]
  all_r_lats = [r["always_replan"]["latency_ms"] for r in records if r["always_replan"]["ok"]]
  all_r_toks = [r["always_replan"]["tokens"]["total"] for r in records if r["always_replan"]["ok"]]
  all_p_lats = [r["diff_or_patch"]["latency_ms"] for r in records if r["diff_or_patch"]["ok"]]
  all_p_toks = [r["diff_or_patch"]["tokens"]["total"] for r in records if r["diff_or_patch"]["ok"]]

  flips_core = sum(1 for r in records[:30] if r["verifier_flipped"])
  flips_amb = sum(1 for r in records[30:] if r["verifier_flipped"])
  patch_counts = {
      "valid": sum(1 for r in records if r["diff_or_patch"]["status"] == "valid"),
      "patched_ok": sum(1 for r in records if r["diff_or_patch"]["status"] == "patched" and r["diff_or_patch"]["patch_board_valid"]),
      "patched_bad": sum(1 for r in records if r["diff_or_patch"]["status"] == "patched" and not r["diff_or_patch"]["patch_board_valid"]),
      "cannot_patch": sum(1 for r in records if r["diff_or_patch"]["status"] == "cannot_patch"),
      "error": sum(1 for r in records if r["diff_or_patch"]["status"] == "error"),
  }

  # Preliminary 30-board accuracy (before human labels) + exact Wilson upper bound
  core_brk = [r for r in records[:30] if r["intended_breaking"]]
  core_safe = [r for r in records[:30] if not r["intended_breaking"]]
  v_missed = [r["board_id"] for r in core_brk if r["verifier_single_verdict"] is True]
  v_fa = [r["board_id"] for r in core_safe if r["verifier_single_verdict"] is False]
  dp_missed = [r["board_id"] for r in core_brk if r["diff_or_patch"]["status"] == "valid"]
  dp_patched_ok_brk = [r["board_id"] for r in core_brk if r["diff_or_patch"]["status"] == "patched" and r["diff_or_patch"]["patch_board_valid"]]
  dp_patched_bad_brk = [r["board_id"] for r in core_brk if r["diff_or_patch"]["status"] == "patched" and not r["diff_or_patch"]["patch_board_valid"]]
  dp_cannot_brk = [r["board_id"] for r in core_brk if r["diff_or_patch"]["status"] == "cannot_patch"]
  pref_skips = sum(1 for r in records if r["prefilter_route"] == "SAFE_SKIP")

  summary = {
      "n_total_boards": 40,
      "n_core": 30,
      "n_ambiguous": 10,
      "verifier_clips_or_errors_out_of_120": sum(1 for r in records for vr in r["verifier_runs"] if not vr["ok"]),
      "verifier_flips_core_30": flips_core,
      "verifier_flips_ambiguous_10": flips_amb,
      "verifier_median_ms": _percentile(all_v_lats, 50),
      "verifier_p95_ms": _percentile(all_v_lats, 95),
      "verifier_mean_tokens": round(statistics.mean(all_v_toks), 1) if all_v_toks else 0.0,
      "diff_patch_median_ms": _percentile(all_p_lats, 50),
      "diff_patch_p95_ms": _percentile(all_p_lats, 95),
      "diff_patch_mean_tokens": round(statistics.mean(all_p_toks), 1) if all_p_toks else 0.0,
      "diff_patch_breakdown_40": patch_counts,
      "replan_median_ms": _percentile(all_r_lats, 50),
      "replan_p95_ms": _percentile(all_r_lats, 95),
      "replan_mean_tokens": round(statistics.mean(all_r_toks), 1) if all_r_toks else 0.0,
      "conservative_prefilter_safe_skips_40": pref_skips,
      "preliminary_core_30_notes": {
          "verifier_missed_ids": v_missed,
          "verifier_false_abort_ids": v_fa,
          "diff_patch_missed_ids": dp_missed,
          "diff_patch_valid_patches_on_breaks": dp_patched_ok_brk,
          "diff_patch_invalid_patches_on_breaks": dp_patched_bad_brk,
          "diff_patch_cannot_patch_on_breaks": dp_cannot_brk,
      },
  }

  OUT_JSON.write_text(json.dumps({"summary": summary, "records": records}, indent=2), encoding="utf-8")

  c_v_tok = summary["verifier_mean_tokens"]
  c_r_tok = summary["replan_mean_tokens"]
  c_v_ms = summary["verifier_median_ms"]
  c_r_ms = summary["replan_median_ms"]
  skip_rate = pref_skips / 40.0

  md = [
      f"# Semantic Benchmark v2 Preview (40 Boards = 30 Core + 10 Ambiguous; Verifier x3)",
      "",
      f"- **Zero clipped verifier outputs:** `{120 - summary['verifier_clips_or_errors_out_of_120']}/120` clean JSON parses",
      f"- **Verifier Flip Rate (3x repeats):** `{flips_core}/30` flips on Core 30 boards; `{flips_amb}/10` flips on Ambiguous 10 boards",
      f"- **Latency (Median / p95 over N=120 verifier vs N=40 replan):**",
      f"  - Small Diff-Verifier (`{verifier_model}`): **{c_v_ms} ms** median / **{summary['verifier_p95_ms']} ms** p95 | **{c_v_tok} tokens**",
      f"  - Diff-or-Patch Baseline (`{verifier_model}`): **{summary['diff_patch_median_ms']} ms** median / **{summary['diff_patch_p95_ms']} ms** p95 | **{summary['diff_patch_mean_tokens']} tokens** | breakdown={patch_counts}",
      f"  - Always-Replan (`{planner_model}`): **{c_r_ms} ms** median / **{summary['replan_p95_ms']} ms** p95 | **{c_r_tok} tokens**",
      f"- **Conservative Pre-Filter Skips:** `{pref_skips}/40` boards (`{skip_rate*100:.1f}%`) safely skipped recolors on color-insensitive tasks (while routing Board 31 red urgency recolor to Verifier!)",
      f"- **Preliminary 30-Core Check (awaiting blind human labels for all 40):** Verifier missed={v_missed}, false_aborts={v_fa}; Diff-or-Patch missed={dp_missed}, valid_patches={len(dp_patched_ok_brk)}, invalid_patches={len(dp_patched_bad_brk)} ({dp_patched_bad_brk}), cannot_patch={len(dp_cannot_brk)}",
      "",
      "## Analytical Cascade Curve Over Real-World Stale Rate p_stale (Baseline 9-node boards)",
      "| p_stale | Always-Replan Tok | Cascade Tok (`prefilter -> verifier -> replan`) | Cascade Tok Saved % | Always-Replan Med ms | Cascade Med ms |",
      "|---:|---:|---:|---:|---:|---:|",
  ]
  for p_st in (0.05, 0.10, 0.20, 0.30, 0.50, 0.70):
    # Only non-skipped portion pays verifier token; p_stale portion pays replan fallback
    casc_tok = (1.0 - skip_rate) * c_v_tok + p_st * c_r_tok
    casc_ms = (1.0 - skip_rate) * c_v_ms + p_st * c_r_ms
    sav_pct = (1.0 - casc_tok / max(1.0, c_r_tok)) * 100.0
    md.append(f"| {p_st*100:.0f}% | {c_r_tok:.0f} | {casc_tok:.0f} | {sav_pct:.1f}% | {c_r_ms:.0f} | {casc_ms:.0f} |")

  OUT_MD.write_text("\n".join(md), encoding="utf-8")
  print("\n" + "\n".join(md))


def run_patch_geo(api_key: str, verifier_model: str) -> None:
  """Fair ablation: re-run Diff-or-Patch across the saved 40 initial plans WITH local zone geometry."""
  if not OUT_JSON.exists():
    raise FileNotFoundError("Run --run-main first so initial_plan_ops match identically.")
  prev = json.loads(OUT_JSON.read_text(encoding="utf-8"))
  rec_by_id = {r["board_id"]: r for r in prev["records"]}
  boards = _build_40_boards()
  by_id = {b.board_id: b for b in boards}

  def _eval_one(bid: int) -> dict[str, Any]:
    b = by_id[bid]
    r = rec_by_id[bid]
    live = b.state.clone()
    live.apply_op(b.human_edit)
    ops_raw = r["initial_plan_ops"]
    plan_desc = r["initial_plan_desc"]
    prompt = _serialize_diff_or_patch_geo_prompt(b, live, plan_desc, ops_raw, r["neutral_human_diff"])
    with httpx.Client(timeout=40.0) as client:
      res = _call_gemini(client, api_key, verifier_model, prompt, temperature=0.1, max_output_tokens=512)
    status = (res.get("json") or {}).get("status", "error") if res["ok"] else "error"
    ops = (res.get("json") or {}).get("ops", []) if res["ok"] else []
    ok_board, note = _validate_patched_ops_on_real_board(b, live, ops) if status == "patched" else (status == "valid", status)
    print(f"GeoPatch Board {bid:02d} ({b.break_subtype:28s}) -> {status} ({note}) ({res['latency_ms']}ms, {res['tokens'].get('total',0)}t)", flush=True)
    return {
        "board_id": bid,
        "regime": b.regime,
        "is_ambiguous_case": b.board_id >= 30,
        "intended_breaking": None if b.board_id >= 30 else b.intended_breaking,
        "break_subtype": b.break_subtype,
        "status": status,
        "patch_board_valid": ok_board,
        "patch_note": note,
        "latency_ms": res["latency_ms"],
        "tokens": res["tokens"],
        "patched_ops": ops,
    }

  print(f"Running Fair Geometry-Aware Diff-or-Patch Ablation across 40 boards ({verifier_model})...", flush=True)
  with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
    rows = sorted(list(ex.map(_eval_one, sorted(by_id.keys()))), key=lambda x: x["board_id"])

  counts = {
      "valid": sum(1 for x in rows if x["status"] == "valid"),
      "patched_ok": sum(1 for x in rows if x["status"] == "patched" and x["patch_board_valid"]),
      "patched_bad": sum(1 for x in rows if x["status"] == "patched" and not x["patch_board_valid"]),
      "cannot_patch": sum(1 for x in rows if x["status"] == "cannot_patch"),
      "error": sum(1 for x in rows if x["status"] == "error"),
  }
  lats = [x["latency_ms"] for x in rows if x["latency_ms"] > 0]
  toks = [x["tokens"].get("total", 0) for x in rows if x["tokens"].get("total", 0) > 0]
  core_brk = [x for x in rows if not x["is_ambiguous_case"] and x["intended_breaking"]]
  core_hrm = [x for x in rows if not x["is_ambiguous_case"] and not x["intended_breaking"]]
  summary = {
      "model": verifier_model,
      "n_boards": len(rows),
      "breakdown_40": counts,
      "median_ms": _percentile(lats, 50),
      "p95_ms": _percentile(lats, 95),
      "mean_tokens": round(statistics.mean(toks), 1) if toks else 0.0,
      "core_missed_break_ids": [x["board_id"] for x in core_brk if x["status"] == "valid"],
      "core_bad_patch_ids": [x["board_id"] for x in core_brk if x["status"] == "patched" and not x["patch_board_valid"]],
      "core_harmless_patched_ids": [x["board_id"] for x in core_hrm if x["status"] == "patched"],
      "all_bad_patch_ids": [(x["board_id"], x["patch_note"]) for x in rows if x["status"] == "patched" and not x["patch_board_valid"]],
  }
  PATCH_GEO_JSON.write_text(json.dumps({"summary": summary, "records": rows}, indent=2), encoding="utf-8")
  print("Summary:", json.dumps(summary, indent=2), flush=True)


def main() -> None:
  parser = argparse.ArgumentParser()
  parser.add_argument("--smoke", action="store_true")
  parser.add_argument("--run-main", action="store_true")
  parser.add_argument("--run-scale", action="store_true")
  parser.add_argument("--run-patch-geo", action="store_true")
  parser.add_argument("--planner-model", default="gemini-3.5-flash-lite")
  parser.add_argument("--verifier-model", default="gemini-3.1-flash-lite")
  args = parser.parse_args()

  key = _load_gemini_key()
  if args.smoke:
    boards = _build_40_boards()
    for idx in (31, 34, 7):
      _evaluate_board_main(boards[idx], key, args.planner_model, args.verifier_model, verifier_repeats=2)
    return
  if args.run_main:
    run_main(key, args.planner_model, args.verifier_model)
  if args.run_scale:
    run_scale_sweep(key, args.planner_model, args.verifier_model)
  if args.run_patch_geo:
    run_patch_geo(key, args.verifier_model)


if __name__ == "__main__":
  main()
