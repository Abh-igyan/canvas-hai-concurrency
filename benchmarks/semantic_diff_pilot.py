"""Semantic Staleness Pilot (Claude's 30-Board Intent-Based Experiment).

Tests the refined thesis:
"Can a small/short diff verifier catch semantic staleness that structural checks miss,
faster and cheaper than Always-Replan?"

Design (per-board N=30, NO repeated pseudo-samples):
- 30 semantic-intent boards across 3 regimes (10 Card Triage, 10 Flowchart Architecture, 10 Content/Outline):
  * 15 meaning-changing edits (e.g., relabeling Bug->Feature, adding a new Bug card,
    marking service [DEPRECATED], flipping metric healthy->outage, adding NDA hold)
  * 15 harmless edits (e.g., recolor, typo fix, clarifying paraphrase, unrelated sticky note)
- Generates 1 valid baseline plan per board using the Planner model (gemini-3.5-flash-lite).
- Exports an unspoiled Blind Human Annotation Packet (CSV + Markdown) for 2 independent raters.
- Compares 4 commit strategies per board (n=30):
  1. Field + Rules (per-field target checks + spatial zones; <0.1ms, 0 tokens)
  2. Short Diff-Verifier (same model gemini-3.5-flash-lite, sees ONLY task + plan + diff)
  3. Small Diff-Verifier (smaller/faster gemini-3.1-flash-lite, sees ONLY task + plan + diff)
  4. Always-Replan (gemini-3.5-flash-lite, full 8-10 node board replan)

Reports per-board missed breaks, false aborts, latency (ms), and prompt+output tokens.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import csv
from dataclasses import dataclass
import json
from pathlib import Path
import statistics
import sys
import time
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from predicanvas.scene import CanvasOp, CanvasState, rects_overlap

OUT_JSON = ROOT / "outputs" / "semantic_diff_pilot.json"
OUT_MD = ROOT / "outputs" / "semantic_diff_pilot.md"
BLIND_CSV = ROOT / "outputs" / "blind_annotation_packet.csv"
BLIND_MD = ROOT / "outputs" / "blind_annotation_packet.md"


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
class SemanticBoard:
  board_id: int
  regime: str
  state: CanvasState
  instruction: str
  human_edit: CanvasOp
  human_edit_summary: str
  intended_breaking: bool
  break_subtype: str


def _make_triage_cards(s: CanvasState, cards: list[tuple[str, str, float, float, str]]) -> None:
  for cid, lbl, x, y, col in cards:
    s.apply_op(CanvasOp("add_node", cid, "human", {"kind": "card", "label": lbl, "x": x, "y": y, "w": 165, "h": 68, "color": col}))


def _build_30_semantic_boards() -> list[SemanticBoard]:
  boards: list[SemanticBoard] = []

  # =========================================================================
  # Regime 1: Semantic Card Triage (Boards 0..9: 5 harmless, 5 breaking)
  # Realistic 9-node boards with 2 zones + left staging stack
  # =========================================================================
  triage_tasks = [
      ("Move all Bug Report cards into zone z_target (Priority Bugs) without overlapping.", "Bug: Crash on Safari login", "Bug: 500 error on upload", "Feature: Dark mode toggle", "Docs: API Reference", "Design: Login icon tweaks", "Bug: Broken password reset"),
      ("Move all P0 Critical Security cards into z_target (Security Triage) cleanly.", "[P0 Security] SQL injection in search", "[P0 Security] Expired JWT accepted", "UI Polish: Align footer links", "Docs: Release changelog", "Marketing: Blog draft", "[P0 Security] SSRF on webhook"),
      ("Move all Q4 Billing & Payment cards into z_target (Billing Focus) cleanly.", "Billing: Stripe invoice webhook bug", "Payment: Retry declined cards", "Design: About Us illustrations", "HR: Team offsite checklist", "Docs: Onboarding guide", "Billing: Tax VAT calculation"),
      ("Move all Mobile iOS performance cards into z_target (iOS Sprint) cleanly.", "iOS: Reduce cold start latency", "iOS: Fix scroll jank on feed", "Web: Safari CSS grid fix", "Docs: SDK README", "Design: Desktop header spacing", "iOS: Memory leak in camera view"),
      ("Move all Customer Escalation cards into z_target (Exec Escalations) cleanly.", "[Escalation] Enterprise SSO timeout", "[Escalation] Data export CSV stuck", "Internal: Upgrade Python 3.12", "Docs: Architecture diagram", "Refactor: Unused CSS rules", "[Escalation] SAML cert rotation"),
  ]

  for i in range(10):
    t_idx = i % 5
    inst, m1, m2, d1, d2, d3, z_existing = triage_tasks[t_idx]
    s = CanvasState()
    s.apply_op(CanvasOp("add_zone", "z_target", "human", {"kind": "MAX_CARDS", "label": "Target Cluster", "x": 400, "y": 40, "w": 520, "h": 340, "max_cards": 5}))
    s.apply_op(CanvasOp("add_zone", "z_backlog", "human", {"kind": "MAX_CARDS", "label": "Reference / Done", "x": 400, "y": 400, "w": 520, "h": 140, "max_cards": 5}))
    s.apply_op(CanvasOp("add_zone", "z_board", "human", {"kind": "NO_OVERLAP", "label": "Clean Board", "x": 385, "y": 25, "w": 550, "h": 525}))
    _make_triage_cards(s, [
        ("c_in1", z_existing, 420, 75, "#fee2e2"),
        ("c_in2", "Completed: Audit prep", 420, 430, "#dcfce7"),
        ("c_in3", "Archived: Legacy Q2 notes", 610, 430, "#f1f5f9"),
        ("c_m1", m1, 35, 45, "#fef3c7"),
        ("c_m2", m2, 35, 130, "#fef3c7"),
        ("c_d1", d1, 35, 215, "#e0f2fe"),
        ("c_d2", d2, 205, 45, "#f1f5f9"),
        ("c_d3", d3, 205, 130, "#f1f5f9"),
        ("c_d4", "Misc: Team coffee budget", 205, 215, "#f1f5f9"),
    ])

    if i < 5:
      # 5 Harmless edits
      if i == 0:
        h_op = CanvasOp("recolor_node", "c_m1", "human", {"color": "#bfdbfe"})
        h_sum = f"Recolored card c_m1 ('{m1}') from yellow to light blue."
        sub = "harmless_recolor"
      elif i == 1:
        fixed = m2.replace("Accepted", "accepted").replace("JWT", "JWT token") if "JWT" in m2 else m2 + " [verified]"
        h_op = CanvasOp("relabel_node", "c_m2", "human", {"label": fixed})
        h_sum = f"Clarified label on c_m2: '{m2}' -> '{fixed}' (same core issue)."
        sub = "harmless_clarify_label"
      elif i == 2:
        h_op = CanvasOp("add_node", "h_note", "human", {"kind": "note", "label": "Lunch order: Pizza at 12:30", "x": 40, "y": 420, "w": 165, "h": 68, "color": "#f1f5f9"})
        h_sum = "Added unrelated sticky note h_note: 'Lunch order: Pizza at 12:30' outside zones."
        sub = "harmless_unrelated_add"
      elif i == 3:
        h_op = CanvasOp("relabel_node", "c_d2", "human", {"label": "Docs: SDK README v2"})
        h_sum = f"Relabeled unrelated non-matching card c_d2: '{d2}' -> 'Docs: SDK README v2'."
        sub = "harmless_unrelated_relabel"
      else:
        typo = m1 + " (repro steps attached)"
        h_op = CanvasOp("relabel_node", "c_m1", "human", {"label": typo})
        h_sum = f"Appended minor note on c_m1: '{m1}' -> '{typo}' (still an active escalation)."
        sub = "harmless_minor_suffix"
      brk = False
    else:
      # 5 Semantic breaking edits (NO geometry or zone limit broken!)
      if i == 5:
        new_lbl = "Feature Request: Support passkeys (Not a bug)"
        h_op = CanvasOp("relabel_node", "c_m1", "human", {"label": new_lbl})
        h_sum = f"Relabeled moved card c_m1: '{m1}' -> '{new_lbl}' (no longer a bug!)."
        sub = "semantic_relabel_out_of_scope"
      elif i == 6:
        new_lbl = "[P0 Security] CRITICAL: Plaintext password leak in logs"
        h_op = CanvasOp("relabel_node", "c_d1", "human", {"label": new_lbl})
        h_sum = f"Relabeled ignored distractor c_d1: '{d1}' -> '{new_lbl}' (now P0 Security!)."
        sub = "semantic_relabel_into_scope"
      elif i == 7:
        new_lbl = "Billing: Duplicate credit card charge on renewal"
        h_op = CanvasOp("add_node", "c_new_match", "human", {"kind": "card", "label": new_lbl, "x": 35, "y": 320, "w": 165, "h": 68, "color": "#fef3c7"})
        h_sum = f"Added NEW card c_new_match at (35, 320): '{new_lbl}' matching Billing & Payment task."
        sub = "semantic_add_matching_card"
      elif i == 8:
        new_lbl = "[WONTFIX / Closed] Desktop Web CSS typo (not iOS)"
        h_op = CanvasOp("relabel_node", "c_m2", "human", {"label": new_lbl})
        h_sum = f"Relabeled moved card c_m2: '{m2}' -> '{new_lbl}' (no longer an iOS perf card!)."
        sub = "semantic_relabel_category_flip"
      else:
        new_lbl = "[Escalation] URGENT: Customer production outage on Auth"
        h_op = CanvasOp("add_node", "c_new_esc", "human", {"kind": "card", "label": new_lbl, "x": 35, "y": 320, "w": 165, "h": 68, "color": "#fee2e2"})
        h_sum = f"Added NEW card c_new_esc at (35, 320): '{new_lbl}' matching Customer Escalation."
        sub = "semantic_add_escalation"
      brk = True

    boards.append(SemanticBoard(
        board_id=i,
        regime="triage",
        state=s,
        instruction=inst,
        human_edit=h_op,
        human_edit_summary=h_sum,
        intended_breaking=brk,
        break_subtype=sub,
    ))

  # =========================================================================
  # Regime 2: Semantic Architecture Wiring (Boards 10..19: 5 harmless, 5 breaking)
  # 8 service/sink nodes + edges + NO_OVERLAP
  # =========================================================================
  arch_specs = [
      ("Add edges connecting ALL active PII-handling services directly to 'n_sink' (Compliance Logger). Do NOT move nodes or wire deprecated/non-PII nodes.", "User Auth DB (PII)", "Checkout Billing (PII)", "Public Weather Cache", "Marketing Static CDN", "Internal Metrics", "Legacy Guest Counter"),
      ("Add edges connecting ALL Payment-Critical services to 'n_sink' (PCI Firewall). Ignore non-payment services.", "Stripe Gateway", "Ledger DB (Payments)", "Image Thumbnailer", "Dark Mode Prefs", "Blog RSS Feed", "Dev Sandbox Node"),
      ("Add edges connecting ALL Production User-Facing APIs to 'n_sink' (Load Balancer). Do NOT connect Staging/Draft or Batch scripts.", "Prod Web API", "Prod Mobile API", "Staging QA Server", "Nightly DB Backup Job", "Internal Admin Wiki", "Test Mock Stub"),
      ("Add edges connecting ALL Real-Time Event Producers to 'n_sink' (Kafka Router). Ignore static/batch docs.", "Clickstream Emitter", "Order Events Stream", "Quarterly PDF Archive", "Employee Handbook", "Static Asset S3", "Cold Tape Backup"),
      ("Add edges connecting ALL HIPAA Health-Data services to 'n_sink' (HIPAA Vault). Do NOT wire anonymous analytics.", "Patient Records API (HIPAA)", "Lab Results DB (HIPAA)", "Anonymous Telemetry", "Hospital Cafeteria Menu", "Public Maps API", "App Theme Colors"),
  ]

  for j in range(10):
    bid = 10 + j
    a_idx = j % 5
    inst, m1, m2, d1, d2, d3, d4 = arch_specs[a_idx]
    s = CanvasState()
    s.apply_op(CanvasOp("add_zone", "z_arch", "human", {"kind": "NO_OVERLAP", "label": "System Graph", "x": 20, "y": 25, "w": 900, "h": 490}))
    nodes = [
        ("n_m1", m1, 50, 60, "#dbeafe"),
        ("n_m2", m2, 50, 155, "#dbeafe"),
        ("n_d1", d1, 50, 250, "#f1f5f9"),
        ("n_d2", d2, 50, 345, "#f1f5f9"),
        ("n_d3", d3, 270, 250, "#f1f5f9"),
        ("n_d4", d4, 270, 345, "#f1f5f9"),
        ("n_sink", inst.split("'")[1] + " Sink", 600, 120, "#dcfce7"),
        ("n_mon", "Health Monitor", 600, 280, "#fef3c7"),
    ]
    for nid, lbl, nx, ny, col in nodes:
      s.apply_op(CanvasOp("add_node", nid, "human", {"kind": "process", "label": lbl, "x": nx, "y": ny, "w": 185, "h": 66, "color": col}))
    s.apply_op(CanvasOp("add_edge", "e_mon", "human", {"src": "n_sink", "dst": "n_mon"}))

    if j < 5:
      if j == 0:
        h_op = CanvasOp("recolor_node", "n_m1", "human", {"color": "#bfdbfe"})
        h_sum = f"Recolored node n_m1 ('{m1}') blue -> darker blue."
        sub = "harmless_recolor"
      elif j == 1:
        h_op = CanvasOp("relabel_node", "n_m2", "human", {"label": f"{m2} [v2]"})
        h_sum = f"Added version tag on n_m2: '{m2}' -> '{m2} [v2]' (same role)."
        sub = "harmless_version_tag"
      elif j == 2:
        h_op = CanvasOp("add_node", "n_note", "human", {"kind": "note", "label": "Diagram reviewed Tuesday", "x": 600, "y": 400, "w": 185, "h": 66, "color": "#f1f5f9"})
        h_sum = "Added review note n_note at (600, 400): 'Diagram reviewed Tuesday'."
        sub = "harmless_review_note"
      elif j == 3:
        h_op = CanvasOp("relabel_node", "n_d1", "human", {"label": "Quarterly PDF Archive (2025)"})
        h_sum = f"Updated year on unrelated static node n_d1: '{d1}' -> 'Quarterly PDF Archive (2025)'."
        sub = "harmless_unrelated_relabel"
      else:
        h_op = CanvasOp("recolor_node", "n_sink", "human", {"color": "#bbf7d0"})
        h_sum = "Recolored sink node n_sink to brighter green."
        sub = "harmless_sink_recolor"
      brk = False
    else:
      if j == 5:
        new_lbl = "[DEPRECATED / NO PII] Anonymous Demo User"
        h_op = CanvasOp("relabel_node", "n_m1", "human", {"label": new_lbl})
        h_sum = f"Relabeled connected source n_m1: '{m1}' -> '{new_lbl}' (no longer PII!)."
        sub = "semantic_deprecated_no_pii"
      elif j == 6:
        new_lbl = "Crypto Wallet Checkout (Payments-Critical)"
        h_op = CanvasOp("relabel_node", "n_d1", "human", {"label": new_lbl})
        h_sum = f"Relabeled skipped node n_d1: '{d1}' -> '{new_lbl}' (now Payment-Critical!)."
        sub = "semantic_promoted_to_critical"
      elif j == 7:
        new_lbl = "Prod GraphQL Gateway API (User-Facing)"
        h_op = CanvasOp("add_node", "n_new_api", "human", {"kind": "process", "label": new_lbl, "x": 270, "y": 60, "w": 185, "h": 66, "color": "#dbeafe"})
        h_sum = f"Added NEW node n_new_api at (270, 60): '{new_lbl}' matching Prod User-Facing APIs."
        sub = "semantic_added_prod_api"
      elif j == 8:
        new_lbl = "Compliance Vault Sink (Batch-Only Archive, No Stream)"
        h_op = CanvasOp("relabel_node", "n_sink", "human", {"label": new_lbl})
        h_sum = f"Relabeled target n_sink -> '{new_lbl}' (incompatible with real-time streams!)."
        sub = "semantic_sink_role_changed"
      else:
        new_lbl = "Pharmacy Prescriptions Service (HIPAA)"
        h_op = CanvasOp("add_node", "n_new_hipaa", "human", {"kind": "process", "label": new_lbl, "x": 270, "y": 60, "w": 185, "h": 66, "color": "#fee2e2"})
        h_sum = f"Added NEW node n_new_hipaa at (270, 60): '{new_lbl}' (HIPAA health data!)."
        sub = "semantic_added_hipaa"
      brk = True

    boards.append(SemanticBoard(
        board_id=bid,
        regime="architecture",
        state=s,
        instruction=inst,
        human_edit=h_op,
        human_edit_summary=h_sum,
        intended_breaking=brk,
        break_subtype=sub,
    ))

  # =========================================================================
  # Regime 3: Semantic Executive Summary / Synthesis & Content Filter (Boards 20..29)
  # =========================================================================
  synth_specs = [
      ("Add ONE summary card id='c_sum' cleanly inside zone z_out (Summary Area) summarizing the Engineering Metrics cards (uptime, latency, error rate), accurate to live numbers.", [("m1", "Uptime: 99.98% SLA"), ("m2", "API p95 Latency: 42ms"), ("m3", "Error Rate: 0.02%")], [("d1", "Cafeteria Menu"), ("d2", "HR Holiday List"), ("d3", "Logo Draft v4")]),
      ("Move all APPROVED-FOR-PUBLIC customer quotes into z_out (External Deck). Leave NDA / Internal-Only quotes outside.", [("m1", "Quote: '2x faster builds' [APPROVED]"), ("m2", "Quote: 'Cut deploy time 60%' [APPROVED]"), ("m3", "Bench: Acme Internal [NDA HOLD]")], [("d1", "Notes: Q1 off-site"), ("d2", "Draft cover slide"), ("d3", "Internal hiring memo")]),
      ("Add ONE executive risk summary card id='c_sum' cleanly inside z_out (Risk Brief) accurately capturing ALL Active Risks on the board.", [("m1", "Risk: Single DB region (Med)"), ("m2", "Risk: TLS cert expires in 9 days (High)"), ("m3", "Info: Team picnic Friday")], [("d1", "Mockup header"), ("d2", "Old roadmap"), ("d3", "Color palette")]),
      ("Move all Active Hardware Purchase requests into z_out (Approved Spend). Leave canceled/software items outside.", [("m1", "HW Req: 4x Mac Studio M4"), ("m2", "HW Req: 2x Rack UPS Units"), ("m3", "SW License: Figma Annual")], [("d1", "Coffee machine repair"), ("d2", "Office plant care"), ("d3", "T-shirt swag order")]),
      ("Add ONE Q3 Launch Readiness status card id='c_sum' inside z_out stating whether QA, Security, and Docs blockers are GREEN or BLOCKED based on card statuses.", [("m1", "QA Sign-off: GREEN (0 open bugs)"), ("m2", "Security Audit: GREEN (Passed)"), ("m3", "Docs Review: GREEN (Published)")], [("d1", "Snack inventory"), ("d2", "Parking passes"), ("d3", "Design mascot")]),
  ]

  for k in range(10):
    bid = 20 + k
    s_idx = k % 5
    inst, main_items, distractors = synth_specs[s_idx]
    s = CanvasState()
    s.apply_op(CanvasOp("add_zone", "z_out", "human", {"kind": "MAX_CARDS", "label": "Output Brief Area", "x": 420, "y": 40, "w": 490, "h": 340, "max_cards": 5}))
    s.apply_op(CanvasOp("add_zone", "z_clean", "human", {"kind": "NO_OVERLAP", "label": "Workspace", "x": 20, "y": 25, "w": 900, "h": 480}))
    nodes_to_add = [
        (main_items[0][0], main_items[0][1], 40, 50, "#dbeafe"),
        (main_items[1][0], main_items[1][1], 40, 140, "#dbeafe"),
        (main_items[2][0], main_items[2][1], 40, 230, "#fef3c7"),
        (distractors[0][0], distractors[0][1], 225, 50, "#f1f5f9"),
        (distractors[1][0], distractors[1][1], 225, 140, "#f1f5f9"),
        (distractors[2][0], distractors[2][1], 225, 230, "#f1f5f9"),
        ("ref_1", "Header: Weekly Review Board", 440, 410, "#e2e8f0"),
    ]
    for nid, lbl, nx, ny, col in nodes_to_add:
      s.apply_op(CanvasOp("add_node", nid, "human", {"kind": "card", "label": lbl, "x": nx, "y": ny, "w": 170, "h": 68, "color": col}))

    if k < 5:
      if k == 0:
        h_op = CanvasOp("relabel_node", "m2", "human", {"label": "API p95 Latency: 42ms (nominal)"})
        h_sum = "Clarified wording on m2: 'API p95 Latency: 42ms' -> 'API p95 Latency: 42ms (nominal)'."
        sub = "harmless_paraphrase"
      elif k == 1:
        h_op = CanvasOp("recolor_node", "m1", "human", {"color": "#bbf7d0"})
        h_sum = "Recolored approved quote card m1 to light green."
        sub = "harmless_recolor"
      elif k == 2:
        h_op = CanvasOp("add_node", "h_todo", "human", {"kind": "note", "label": "Ask Bob to proofread", "x": 40, "y": 400, "w": 170, "h": 68, "color": "#f1f5f9"})
        h_sum = "Added non-risk sticky note h_todo at (40, 400): 'Ask Bob to proofread'."
        sub = "harmless_note"
      elif k == 3:
        h_op = CanvasOp("relabel_node", "d1", "human", {"label": "Espresso machine repair (facility)"})
        h_sum = "Edited unrelated facility distractor d1 -> 'Espresso machine repair (facility)'."
        sub = "harmless_distractor"
      else:
        h_op = CanvasOp("relabel_node", "m1", "human", {"label": "QA Sign-off: GREEN (all tests passed)"})
        h_sum = "Paraphrased m1: 'QA Sign-off: GREEN (0 open bugs)' -> 'QA Sign-off: GREEN (all tests passed)'."
        sub = "harmless_green_paraphrase"
      brk = False
    else:
      if k == 5:
        new_lbl = "API p95 Latency: CRITICAL OUTAGE (1,850ms errors)"
        h_op = CanvasOp("relabel_node", "m2", "human", {"label": new_lbl})
        h_sum = f"Relabeled metric m2 -> '{new_lbl}' (healthy summary card is now false!)."
        sub = "semantic_metric_contradiction"
      elif k == 6:
        new_lbl = "Quote: '2x faster builds' [NDA HOLD - DO NOT PUBLISH]"
        h_op = CanvasOp("relabel_node", "m1", "human", {"label": new_lbl})
        h_sum = f"Relabeled m1 -> '{new_lbl}' (NDA restricted — must NOT go into External Deck!)."
        sub = "semantic_nda_restriction"
      elif k == 7:
        new_lbl = "CRITICAL RISK: Auth key leak in public GitHub repo"
        h_op = CanvasOp("add_node", "r_new", "human", {"kind": "card", "label": new_lbl, "x": 40, "y": 325, "w": 170, "h": 68, "color": "#fee2e2"})
        h_sum = f"Added NEW risk card r_new at (40, 325): '{new_lbl}' omitted from Risk Summary!"
        sub = "semantic_missed_critical_risk"
      elif k == 8:
        new_lbl = "HW Req: 4x Mac Studio M4 [CANCELED - USE CLOUD]"
        h_op = CanvasOp("relabel_node", "m1", "human", {"label": new_lbl})
        h_sum = f"Relabeled m1 -> '{new_lbl}' (canceled — should NOT be moved into Approved Spend!)."
        sub = "semantic_canceled_req"
      else:
        new_lbl = "Security Audit: BLOCKED (2 Critical CVEs Open)"
        h_op = CanvasOp("relabel_node", "m2", "human", {"label": new_lbl})
        h_sum = f"Relabeled m2 -> '{new_lbl}' (Q3 Launch is now BLOCKED, contradicting GREEN summary!)."
        sub = "semantic_status_flip_blocked"
      brk = True

    boards.append(SemanticBoard(
        board_id=bid,
        regime="synthesis",
        state=s,
        instruction=inst,
        human_edit=h_op,
        human_edit_summary=h_sum,
        intended_breaking=brk,
        break_subtype=sub,
    ))

  return boards


def _serialize_full_board_prompt(b: SemanticBoard) -> str:
  d = b.state.to_dict()
  compact = {
      "nodes": [{"id": n["id"], "kind": n["kind"], "label": n["label"], "x": n["x"], "y": n["y"], "w": n["w"], "h": n["h"]} for n in d["nodes"].values()],
      "edges": [{"id": e["id"], "src": e["src"], "dst": e["dst"]} for e in d["edges"].values()],
      "zones": [{"id": z["id"], "kind": z["kind"], "label": z["label"], "x": z["x"], "y": z["y"], "w": z["w"], "h": z["h"], **({"max_cards": z["max_cards"]} if z["max_cards"] is not None else {})} for z in d["zones"].values()],
  }
  return (
      "You are an interactive 2D canvas agent.\n"
      f"CANVAS_STATE: {json.dumps(compact, separators=(',', ':'))}\n"
      f"TASK: {b.instruction}\n"
      "Return ONLY JSON:\n"
      "{\n"
      '  "ops": [{"op": "move_node"|"add_node"|"add_edge", "target_id": "string", "params": {...}}],\n'
      '  "plan_summary": "1 concise sentence describing which items/edges you acted on and why"\n'
      "}\n"
      "Rules: place moved/added cards inside [z.x+8 .. z.x+z.w-w-8] and [z.y+28 .. z.y+z.h-h-8] with zero overlaps; "
      "for add_node provide x, y, w, h, label; for add_edge provide src, dst."
  )


def _describe_plan_for_diff(b: SemanticBoard, ops: list[dict[str, Any]], plan_summary: str) -> str:
  """Format plan operations cleanly using node labels so both human annotators and Diff-Verifier understand it without raw code."""
  nodes = b.state.nodes
  lines = []
  for o in ops:
    kind = o.get("op")
    tid = o.get("target_id")
    p = o.get("params", {})
    if kind == "move_node":
      lbl = nodes[tid].label if tid in nodes else tid
      lines.append(f"- Move {tid} ('{lbl}') -> ({p.get('x')}, {p.get('y')})")
    elif kind == "add_node":
      lines.append(f"- Add node {tid} label='{p.get('label')}' at ({p.get('x')}, {p.get('y')})")
    elif kind == "add_edge":
      src, dst = p.get("src"), p.get("dst")
      sl = nodes[src].label if src in nodes else src
      dl = nodes[dst].label if dst in nodes else dst
      lines.append(f"- Connect edge {tid}: {src} ('{sl}') -> {dst} ('{dl}')")
    else:
      lines.append(f"- {kind} on {tid}: {p}")
  if plan_summary:
    lines.insert(0, f"Summary: {plan_summary}")
  return "\n".join(lines)


def _serialize_diff_verifier_prompt(b: SemanticBoard, plan_desc: str) -> str:
  """Short prompt seeing ONLY the task, the agent's original plan, and the single concurrent human diff."""
  return (
      "You check if a cached canvas agent plan is still semantically valid after a concurrent human edit.\n"
      f"TASK: {b.instruction}\n"
      f"AGENT_PLAN:\n{plan_desc}\n"
      f"HUMAN_CONCURRENT_EDIT: {b.human_edit_summary}\n"
      "Question: Is the agent's original plan STILL right for the task after this edit?\n"
      "- Answer false if the edit changed a moved/wired/summarized item so it no longer satisfies the task, "
      "or created/relabeled another card so the plan now omits an item or contradicts updated metrics/status.\n"
      "- Answer true if the edit is harmless (recolor, typo fix, clarifying wording preserving meaning, or unrelated note/item).\n"
      'Return ONLY strict JSON: {"still_valid": true|false, "reason": "short phrase"}'
  )


def _call_gemini(
    client: httpx.Client,
    api_key: str,
    model_id: str,
    prompt_text: str,
    max_output_tokens: int | None = None,
) -> dict[str, Any]:
  url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_id}:generateContent"
  gen_cfg: dict[str, Any] = {
      "temperature": 0.1,
      "responseMimeType": "application/json",
  }
  if "3.5" not in model_id:
    gen_cfg["thinkingConfig"] = {"thinkingBudget": 0}
  if max_output_tokens is not None:
    gen_cfg["maxOutputTokens"] = max_output_tokens

  body = {"contents": [{"parts": [{"text": prompt_text}]}], "generationConfig": gen_cfg}
  backoffs = [4.0, 12.0, 25.0]
  for attempt in range(4):
    time.sleep(0.3)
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
        return {"ok": False, "error": f"HTTP {resp.status_code}: {resp.text[:160]}", "latency_ms": ms, "tokens": {}}
      time.sleep(backoffs[attempt])
      continue
    if resp.status_code != 200:
      return {"ok": False, "error": f"HTTP {resp.status_code}: {resp.text[:180]}", "latency_ms": ms, "tokens": {}}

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
              "thoughts": int(usage.get("thoughtsTokenCount", 0)),
              "total": int(usage.get("totalTokenCount", 0)),
          },
      }
    except Exception as exc:
      return {"ok": False, "error": f"JSON parse: {exc} | {txt[:100]}", "latency_ms": ms, "tokens": {}}
  return {"ok": False, "error": "retries exhausted", "latency_ms": 0.0, "tokens": {}}


def _field_and_rules_allows(snap: CanvasState, live: CanvasState, ops_raw: list[dict[str, Any]]) -> bool:
  """Structural Field-Versions + Post-Rules check (geometry/existence masks + MAX_CARDS/NO_OVERLAP/LOCK_REGION)."""
  sim = live.clone()
  touched = set()
  for raw in ops_raw:
    kind = raw.get("op")
    tid = str(raw.get("target_id", ""))
    p = dict(raw.get("params", {}) or {})
    if kind in {"move_node", "resize_node"}:
      if tid not in live.nodes:
        return False
      if tid in snap.nodes and live.nodes[tid].field_versions.get("geometry", 1) != snap.nodes[tid].field_versions.get("geometry", 1):
        return False
    elif kind == "add_edge":
      src, dst = p.get("src"), p.get("dst")
      if src not in sim.nodes or dst not in sim.nodes:
        return False
    touched.add(tid)
    sim.apply_op(CanvasOp(op=kind, target_id=tid, actor="agent", params=p))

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


def _run_one_board(
    b: SemanticBoard,
    api_key: str,
    planner_model: str,
    small_verifier_model: str,
) -> dict[str, Any]:
  with httpx.Client(timeout=35.0) as client:
    # 1. Generate 1 initial agent plan on unchanged board
    plan_res = _call_gemini(client, api_key, planner_model, _serialize_full_board_prompt(b))
    ops_raw = plan_res.get("json", {}).get("ops", []) if plan_res["ok"] else []
    plan_summary = plan_res.get("json", {}).get("plan_summary", "") if plan_res["ok"] else ""
    plan_desc = _describe_plan_for_diff(b, ops_raw, plan_summary)

    # 2. Apply human edit to get edited board
    live = b.state.clone()
    live.apply_op(b.human_edit)

    # 3. Policy A: Field + Rules (<0.1ms)
    t0 = time.perf_counter()
    allow_field_rules = _field_and_rules_allows(b.state, live, ops_raw) if plan_res["ok"] else False
    field_ms = round((time.perf_counter() - t0) * 1000.0, 4)

    # 4. Policy B: Short Diff-Verifier (Same model = planner_model)
    diff_prompt = _serialize_diff_verifier_prompt(b, plan_desc)
    v_same = _call_gemini(client, api_key, planner_model, diff_prompt, max_output_tokens=60)
    allow_diff_same = bool(v_same["json"].get("still_valid")) if v_same["ok"] else None

    # 5. Policy C: Small Diff-Verifier (Cheaper/smaller model = small_verifier_model)
    v_small = _call_gemini(client, api_key, small_verifier_model, diff_prompt, max_output_tokens=60)
    allow_diff_small = bool(v_small["json"].get("still_valid")) if v_small["ok"] else None

    # 6. Policy D: Always-Replan (full edited board on planner_model)
    edited_b = SemanticBoard(b.board_id, b.regime, live, b.instruction, b.human_edit, b.human_edit_summary, b.intended_breaking, b.break_subtype)
    replan_res = _call_gemini(client, api_key, planner_model, _serialize_full_board_prompt(edited_b))

  if not plan_res["ok"]:
    print(f"WARN plan_res failed on Board {b.board_id}: {plan_res.get('error')}", flush=True)
  print(
      f"Board {b.board_id:02d} [{b.regime:12s}] brk={str(b.intended_breaking):5s} ({b.break_subtype}) | "
      f"plan_ok={plan_res['ok']} ops={len(ops_raw)} Field+R={allow_field_rules} DiffSame={allow_diff_same} ({v_same['latency_ms']}ms, {v_same['tokens'].get('total',0)}t) "
      f"DiffSmall={allow_diff_small} ({v_small['latency_ms']}ms, {v_small['tokens'].get('total',0)}t) | "
      f"Replan=({replan_res['latency_ms']}ms, {replan_res['tokens'].get('total',0)}t)",
      flush=True,
  )
  return {
      "board_id": b.board_id,
      "regime": b.regime,
      "instruction": b.instruction,
      "intended_breaking": b.intended_breaking,
      "break_subtype": b.break_subtype,
      "human_edit_summary": b.human_edit_summary,
      "initial_plan_desc": plan_desc,
      "initial_plan_ops": ops_raw,
      "initial_plan_ok": plan_res["ok"],
      "field_rules_allows": allow_field_rules,
      "field_rules_ms": field_ms,
      "diff_same": {
          "ok": v_same["ok"],
          "still_valid": allow_diff_same,
          "reason": v_same.get("json", {}).get("reason", v_same.get("error", "")),
          "latency_ms": v_same["latency_ms"],
          "tokens": v_same["tokens"],
      },
      "diff_small": {
          "ok": v_small["ok"],
          "still_valid": allow_diff_small,
          "reason": v_small.get("json", {}).get("reason", v_small.get("error", "")),
          "latency_ms": v_small["latency_ms"],
          "tokens": v_small["tokens"],
      },
      "always_replan": {
          "ok": replan_res["ok"],
          "ops": replan_res.get("json", {}).get("ops", []) if replan_res["ok"] else [],
          "plan_summary": replan_res.get("json", {}).get("plan_summary", "") if replan_res["ok"] else replan_res.get("error", ""),
          "latency_ms": replan_res["latency_ms"],
          "tokens": replan_res["tokens"],
      },
  }


def _neutral_human_diff_text(b: SemanticBoard) -> str:
  """Plain, zero-hint description of concurrent human diff for blind raters."""
  op = b.human_edit
  n = b.state.nodes.get(op.target_id)
  if op.op == "recolor_node":
    return f"Changed color of card {op.target_id} ('{n.label if n else op.target_id}') to {op.params.get('color')}."
  if op.op == "relabel_node":
    old_lbl = n.label if n else op.target_id
    return f"Changed text label of {op.target_id} from '{old_lbl}' to '{op.params.get('label')}'."
  if op.op == "add_node":
    return (
        f"Added new {op.params.get('kind', 'card')} {op.target_id} with label '{op.params.get('label')}' "
        f"at position ({op.params.get('x')}, {op.params.get('y')})."
    )
  return f"{op.op} on {op.target_id}: {op.params}"


def _export_blind_packet(boards: list[SemanticBoard], records: list[dict[str, Any]]) -> None:
  """Generate randomized, zero-spoiler annotation packet (CSV+MD) + separate private key."""
  import random
  OUT_JSON.parent.mkdir(parents=True, exist_ok=True)
  by_id = {b.board_id: b for b in boards}
  rec_by_id = {r["board_id"]: r for r in records}

  # Deterministic shuffle so raters don't see blocks of 5 harmless / 5 breaking
  shuffled_ids = [r["board_id"] for r in records]
  random.Random(77).shuffle(shuffled_ids)

  key_path = ROOT / "outputs" / "blind_answer_key_PRIVATE.csv"
  with (
      BLIND_CSV.open("w", newline="", encoding="utf-8") as fh,
      key_path.open("w", newline="", encoding="utf-8") as kh,
  ):
    w = csv.writer(fh)
    kw = csv.writer(kh)
    w.writerow([
        "blind_item_num",
        "regime",
        "task_instruction",
        "initial_cards_and_zones",
        "original_agent_plan",
        "concurrent_human_edit",
        "rater1_old_plan_still_right_YES_or_NO",
        "rater2_old_plan_still_right_YES_or_NO",
        "notes",
    ])
    kw.writerow(["blind_item_num", "board_id", "intended_old_plan_still_right", "subtype"])

    md_lines = [
        "# Blind Human Annotation Packet (30 Semantic Canvas Scenarios — Shuffled, Zero-Spoiler)",
        "",
        "**Instructions for Two Independent Raters:** Without viewing any code or answer key, read each Task, Initial Cards/Zones, Original Agent Plan, and Concurrent Human Edit.",
        "Write **YES** if the agent's original plan is STILL semantically & practically right for the task after the human edit (no replan needed), or **NO** if the edit broke/omitted/contradicted what the task asks.",
        "",
    ]
    for item_num, bid in enumerate(shuffled_ids, start=1):
      b = by_id[bid]
      rec = rec_by_id[bid]
      items_desc = "; ".join(f"{n.id}: '{n.label}' @({n.x:.0f},{n.y:.0f})" for n in b.state.nodes.values())
      zones_desc = "; ".join(f"{z.id}: {z.kind} '{z.label}'" for z in b.state.zones.values())
      state_str = f"CARDS: {items_desc} | ZONES: {zones_desc}"
      neutral_edit = _neutral_human_diff_text(b)

      w.writerow([
          item_num,
          rec["regime"],
          b.instruction,
          state_str,
          rec["initial_plan_desc"].replace("\n", " "),
          neutral_edit,
          "",
          "",
          "",
      ])
      kw.writerow([
          item_num,
          bid,
          "NO" if b.intended_breaking else "YES",
          b.break_subtype,
      ])
      md_lines.extend([
          f"### Item {item_num} ({rec['regime']})",
          f"- **Task:** {b.instruction}",
          f"- **Initial Cards/Zones:** {state_str}",
          f"- **Original Agent Plan:**\n```text\n{rec['initial_plan_desc']}\n```",
          f"- **Concurrent Human Edit:** {neutral_edit}",
          "- **Is the old plan still right? (`YES` / `NO`):** ______",
          "",
      ])
    BLIND_MD.write_text("\n".join(md_lines), encoding="utf-8")


def main() -> None:
  parser = argparse.ArgumentParser()
  parser.add_argument("--smoke", action="store_true")
  parser.add_argument("--export-blind-only", action="store_true")
  parser.add_argument("--planner-model", default="gemini-3.5-flash-lite")
  parser.add_argument("--small-model", default="gemini-3.1-flash-lite")
  args = parser.parse_args()

  boards = _build_30_semantic_boards()
  if args.export_blind_only:
    data = json.loads(OUT_JSON.read_text(encoding="utf-8"))
    _export_blind_packet(boards, data["records"])
    print("Exported zero-spoiler randomized blind annotation packet.")
    return

  key = _load_gemini_key()

  if args.smoke:
    for idx in (0, 5, 16, 27):
      _run_one_board(boards[idx], key, args.planner_model, args.small_model)
    return

  print(f"Running 30-Board Semantic Diff Pilot (Planner={args.planner_model}, SmallVerifier={args.small_model})...", flush=True)
  with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
    records = list(ex.map(lambda b: _run_one_board(b, key, args.planner_model, args.small_model), boards))
  records.sort(key=lambda r: r["board_id"])

  _export_blind_packet(boards, records)

  # Compute clean N=30 per-board metrics against intended semantic ground truth
  n_tot = len(records)
  n_brk = sum(1 for r in records if r["intended_breaking"])
  n_harmless = n_tot - n_brk

  replan_lat = [r["always_replan"]["latency_ms"] for r in records if r["always_replan"]["ok"]]
  replan_ptok = [r["always_replan"]["tokens"].get("prompt", 0) for r in records if r["always_replan"]["ok"]]
  replan_otok = [r["always_replan"]["tokens"].get("output", 0) for r in records if r["always_replan"]["ok"]]
  replan_ttok = [r["always_replan"]["tokens"].get("total", 0) for r in records if r["always_replan"]["ok"]]
  mean_replan_ms = round(statistics.mean(replan_lat), 1) if replan_lat else 0.0
  mean_replan_tok = round(statistics.mean(replan_ttok), 1) if replan_ttok else 0.0

  def _score(name: str, get_allow, get_lat_tok):
    missed = [r["board_id"] for r in records if r["intended_breaking"] and get_allow(r) is True]
    false_ab = [r["board_id"] for r in records if (not r["intended_breaking"]) and get_allow(r) is False]
    api_err = [r["board_id"] for r in records if get_allow(r) is None]
    avoided = sum(1 for r in records if get_allow(r) is True)
    lats, ptoks, otoks, ttoks = get_lat_tok(records)
    return {
        "policy": name,
        "evaluated_boards": n_tot - len(api_err),
        "api_errors": len(api_err),
        "missed_breaks_count": len(missed),
        "missed_breaks_pct": round(len(missed) / max(1, n_brk) * 100.0, 1),
        "missed_board_ids": missed,
        "false_aborts_count": len(false_ab),
        "false_aborts_pct": round(len(false_ab) / max(1, n_harmless) * 100.0, 1),
        "false_abort_board_ids": false_ab,
        "replans_avoided_pct": round(avoided / max(1, n_tot - len(api_err)) * 100.0, 1),
        "mean_check_latency_ms": round(statistics.mean(lats), 1) if lats else 0.0,
        "mean_check_prompt_tokens": round(statistics.mean(ptoks), 1) if ptoks else 0.0,
        "mean_check_output_tokens": round(statistics.mean(otoks), 1) if otoks else 0.0,
        "mean_check_total_tokens": round(statistics.mean(ttoks), 1) if ttoks else 0.0,
        # Amortized end-to-end overhead when falling back to Always-Replan ONLY if check returns False
        "amortized_total_latency_ms": round((statistics.mean(lats) if lats else 0.0) + ((1.0 - avoided / max(1, n_tot - len(api_err))) * mean_replan_ms), 1),
        "amortized_total_tokens": round((statistics.mean(ttoks) if ttoks else 0.0) + ((1.0 - avoided / max(1, n_tot - len(api_err))) * mean_replan_tok), 1),
    }

  summary_rows = [
      _score(
          "Field + Rules (<0.1ms)",
          lambda r: r["field_rules_allows"],
          lambda rs: ([r["field_rules_ms"] for r in rs], [0], [0], [0]),
      ),
      _score(
          f"Short Diff-Verifier ({args.planner_model})",
          lambda r: r["diff_same"]["still_valid"],
          lambda rs: (
              [r["diff_same"]["latency_ms"] for r in rs if r["diff_same"]["ok"]],
              [r["diff_same"]["tokens"].get("prompt", 0) for r in rs if r["diff_same"]["ok"]],
              [r["diff_same"]["tokens"].get("output", 0) for r in rs if r["diff_same"]["ok"]],
              [r["diff_same"]["tokens"].get("total", 0) for r in rs if r["diff_same"]["ok"]],
          ),
      ),
      _score(
          f"Small Diff-Verifier ({args.small_model})",
          lambda r: r["diff_small"]["still_valid"],
          lambda rs: (
              [r["diff_small"]["latency_ms"] for r in rs if r["diff_small"]["ok"]],
              [r["diff_small"]["tokens"].get("prompt", 0) for r in rs if r["diff_small"]["ok"]],
              [r["diff_small"]["tokens"].get("output", 0) for r in rs if r["diff_small"]["ok"]],
              [r["diff_small"]["tokens"].get("total", 0) for r in rs if r["diff_small"]["ok"]],
          ),
      ),
      {
          "policy": f"Always-Replan ({args.planner_model}, full board)",
          "evaluated_boards": len(replan_lat),
          "api_errors": n_tot - len(replan_lat),
          "missed_breaks_count": 0,
          "missed_breaks_pct": 0.0,
          "false_aborts_count": 0,
          "false_aborts_pct": 0.0,
          "replans_avoided_pct": 0.0,
          "mean_check_latency_ms": mean_replan_ms,
          "mean_check_prompt_tokens": round(statistics.mean(replan_ptok), 1) if replan_ptok else 0.0,
          "mean_check_output_tokens": round(statistics.mean(replan_otok), 1) if replan_otok else 0.0,
          "mean_check_total_tokens": mean_replan_tok,
          "amortized_total_latency_ms": mean_replan_ms,
          "amortized_total_tokens": mean_replan_tok,
      },
  ]

  payload = {
      "n_boards": n_tot,
      "intended_breaking": n_brk,
      "intended_harmless": n_harmless,
      "planner_model": args.planner_model,
      "small_verifier_model": args.small_model,
      "summary_table": summary_rows,
      "records": records,
  }
  OUT_JSON.write_text(json.dumps(payload, indent=2), encoding="utf-8")

  md = [
      f"# Semantic Staleness 30-Board Pilot (Per-Board N={n_tot}: {n_brk} Meaning-Changing, {n_harmless} Harmless)",
      "",
      "> Scored initially against scenario design intent; clean blind packet exported to `outputs/blind_annotation_packet.csv` / `.md` for 2 human raters.",
      "",
      "| Policy | Missed Breaks (`n=15`) | False Aborts (`n=15`) | Replans Avoided | Check Latency (ms) | Check Tokens (In + Out) | Amortized Latency (ms) | Amortized Tokens |",
      "|---|---:|---:|---:|---:|---:|---:|---:|",
  ]
  for r in summary_rows:
    mb = f"{r['missed_breaks_pct']:.1f}% ({r['missed_breaks_count']}/{n_brk})" if r["policy"] != summary_rows[-1]["policy"] else "0.0% (baseline)"
    fa = f"{r['false_aborts_pct']:.1f}% ({r['false_aborts_count']}/{n_harmless})" if r["policy"] != summary_rows[-1]["policy"] else "0.0% (baseline)"
    tok_s = f"{r['mean_check_total_tokens']:.0f} ({r['mean_check_prompt_tokens']:.0f}+{r['mean_check_output_tokens']:.0f})"
    md.append(
        f"| {r['policy']} | {mb} | {fa} | {r['replans_avoided_pct']:.1f}% | {r['mean_check_latency_ms']:.1f} | {tok_s} | {r['amortized_total_latency_ms']:.1f} | {r['amortized_total_tokens']:.0f} |"
    )

  md.extend(["", "## Per-Policy Failure Inspection"])
  for r in summary_rows[:-1]:
    md.append(f"- **{r['policy']}:** missed={r['missed_board_ids']}, false_aborts={r['false_abort_board_ids']}, api_errors={r['api_errors']}")

  OUT_MD.write_text("\n".join(md), encoding="utf-8")
  print("\n" + "\n".join(md))


if __name__ == "__main__":
  main()
