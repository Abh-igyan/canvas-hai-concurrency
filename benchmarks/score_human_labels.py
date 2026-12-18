"""Scores blind human annotation CSV against all policies, computes Cohen's kappa, and plots p_stale curve.

Usage once two raters fill `outputs/blind_annotation_packet.csv`:
  python benchmarks/score_human_labels.py
"""

from __future__ import annotations

import csv
import json
from pathlib import Path
import statistics

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt

ROOT = Path(__file__).resolve().parent.parent
BLIND_CSV = ROOT / "outputs" / "blind_annotation_packet.csv"
KEY_CSV = ROOT / "outputs" / "blind_answer_key_PRIVATE.csv"
BENCH_JSON = ROOT / "outputs" / "semantic_benchmark_v2.json"
OUT_MD = ROOT / "outputs" / "human_scored_results.md"
OUT_JSON = ROOT / "outputs" / "human_scored_results.json"
FIG_DIR = ROOT / "outputs" / "figures"


def _cohens_kappa(y1: list[str], y2: list[str]) -> tuple[float, float]:
  assert len(y1) == len(y2) and len(y1) > 0
  n = len(y1)
  agree = sum(1 for a, b in zip(y1, y2) if a == b)
  po = agree / n
  p1_yes = sum(1 for a in y1 if a == "YES") / n
  p2_yes = sum(1 for b in y2 if b == "YES") / n
  pe = (p1_yes * p2_yes) + ((1.0 - p1_yes) * (1.0 - p2_yes))
  kappa = (po - pe) / (1.0 - pe) if pe < 1.0 else 1.0
  return round(po * 100.0, 1), round(kappa, 3)


def main() -> None:
  if not BLIND_CSV.exists() or not BENCH_JSON.exists():
    raise FileNotFoundError("Run semantic_benchmark_v2.py --run-main and collect human ratings first.")

  bench = json.loads(BENCH_JSON.read_text(encoding="utf-8"))
  rec_by_id = {r["board_id"]: r for r in bench["records"]}

  key_map: dict[int, int] = {}
  with KEY_CSV.open("r", encoding="utf-8") as kh:
    for row in csv.DictReader(kh):
      key_map[int(row["blind_item_num"])] = int(row["board_id"])

  labeled = []
  with BLIND_CSV.open("r", encoding="utf-8") as fh:
    for row in csv.DictReader(fh):
      item_num = int(row["blind_item_num"])
      r1 = row["rater1_old_plan_still_right_YES_or_NO"].strip().upper()
      r2 = row["rater2_old_plan_still_right_YES_or_NO"].strip().upper()
      adj = row.get("adjudicated_if_disagree", "").strip().upper()
      if r1 not in {"YES", "NO"} or r2 not in {"YES", "NO"}:
        raise ValueError(f"Item {item_num} missing valid YES/NO labels (got r1='{r1}', r2='{r2}').")
      final_lbl = adj if adj in {"YES", "NO"} else (r1 if r1 == r2 else None)
      labeled.append((item_num, key_map[item_num], r1, r2, final_lbl))

  agree_pct, kappa = _cohens_kappa([x[2] for x in labeled], [x[3] for x in labeled])
  disagreements = [x for x in labeled if x[2] != x[3]]
  unresolved = [x for x in labeled if x[4] is None]
  if unresolved:
    raise ValueError(
        f"Adjudication required in 'adjudicated_if_disagree' for disagreed blind_item_nums: {[x[0] for x in unresolved]}"
    )

  n = len(labeled)
  gt_still_valid = {bid: (final_lbl == "YES") for _, bid, _, _, final_lbl in labeled}
  n_stale = sum(1 for v in gt_still_valid.values() if not v)
  n_safe = n - n_stale

  def _eval(name: str, allow_fn):
    missed = [bid for bid, is_safe in gt_still_valid.items() if (not is_safe) and allow_fn(rec_by_id[bid]) is True]
    fa = [bid for bid, is_safe in gt_still_valid.items() if is_safe and allow_fn(rec_by_id[bid]) is False]
    avoided = sum(1 for bid in gt_still_valid if allow_fn(rec_by_id[bid]) is True)
    return {
        "policy": name,
        "missed_breaks_pct": round(len(missed) / max(1, n_stale) * 100.0, 1),
        "missed_count": len(missed),
        "false_aborts_pct": round(len(fa) / max(1, n_safe) * 100.0, 1),
        "false_abort_count": len(fa),
        "replans_avoided_pct": round(avoided / n * 100.0, 1),
        "missed_board_ids": missed,
        "false_abort_board_ids": fa,
    }

  def _cascade_allow(r: dict) -> bool:
    if r["prefilter_route"] == "HARD_BREAK_REPLAN":
      return False
    if r["prefilter_route"] == "SAFE_SKIP":
      return True
    return r["verifier_majority_verdict"] is True

  def _diff_patch_allow(r: dict) -> bool:
    dp = r["diff_or_patch"]
    if dp["status"] == "valid":
      return True
    if dp["status"] == "patched":
      return True  # commits patched plan without Always-Replan! False/breaking if invalid patch!
    return False

  # Special check for Diff-or-Patch: missed break includes invalid patch on stale OR valid on stale; avoided = valid + patched_ok!
  rows = [
      _eval("Field + Rules", lambda r: r["field_rules_allows"]),
      _eval("Small Diff-Verifier (Single Shot)", lambda r: r["verifier_single_verdict"]),
      _eval("Small Diff-Verifier (3x Majority)", lambda r: r["verifier_majority_verdict"]),
      _eval("Cascade (Prefilter -> Verifier -> Replan)", _cascade_allow),
  ]

  # Score Diff-or-Patch cleanly against human labels:
  dp_missed = []
  dp_fa = []
  dp_avoided = 0
  for _, bid, _, _, final_lbl in labeled:
    r = rec_by_id[bid]
    dp = r["diff_or_patch"]
    is_safe = (final_lbl == "YES")
    if dp["status"] == "valid":
      dp_avoided += 1
      if not is_safe:
        dp_missed.append(bid)
    elif dp["status"] == "patched":
      dp_avoided += 1
      if not dp["patch_board_valid"]:
        dp_missed.append(bid)
    else:
      if is_safe:
        dp_fa.append(bid)

  rows.append({
      "policy": "Diff-or-Patch Baseline",
      "missed_breaks_pct": round(len(dp_missed) / max(1, n_stale) * 100.0, 1),
      "missed_count": len(dp_missed),
      "false_aborts_pct": round(len(dp_fa) / max(1, n_safe) * 100.0, 1),
      "false_abort_count": len(dp_fa),
      "replans_avoided_pct": round(dp_avoided / n * 100.0, 1),
      "missed_board_ids": dp_missed,
      "false_abort_board_ids": dp_fa,
  })

  # Plot p_stale curve
  s_meta = bench["summary"]
  c_v_tok = s_meta["verifier_mean_tokens"]
  c_r_tok = s_meta["replan_mean_tokens"]
  c_v_ms = s_meta["verifier_median_ms"]
  c_r_ms = s_meta["replan_median_ms"]
  skip_rate = s_meta["conservative_prefilter_safe_skips_40"] / 40.0

  ps = [0.05, 0.10, 0.20, 0.30, 0.40, 0.50, 0.65, 0.80]
  FIG_DIR.mkdir(parents=True, exist_ok=True)
  fig, ax = plt.subplots(figsize=(7.6, 4.2))
  ax.plot([p * 100 for p in ps], [c_r_tok for _ in ps], linestyle="--", color="#ef4444", linewidth=2, label="Always-Replan Tokens")
  ax.plot([p * 100 for p in ps], [c_v_tok + p * c_r_tok for p in ps], marker="o", color="#2563eb", linewidth=2, label="Diff-Verifier -> Replan Tokens")
  ax.plot([p * 100 for p in ps], [(1.0 - skip_rate) * c_v_tok + p * c_r_tok for p in ps], marker="s", color="#16a34a", linewidth=2, label="Cascade (Pre-filter -> Verifier -> Replan)")
  ax.set_xlabel("True Concurrent Stale Rate p_stale (%)")
  ax.set_ylabel("Expected Total Tokens / Commit")
  ax.set_title("Expected Token Cost vs. Base Stale Rate p_stale")
  ax.grid(True, alpha=0.25)
  ax.legend(fontsize=8.5)
  fig.tight_layout()
  fig.savefig(FIG_DIR / "fig_pstale_curve.png", dpi=220)
  plt.close(fig)

  out_data = {
      "n_boards": n,
      "inter_rater_agreement_pct": agree_pct,
      "cohens_kappa": kappa,
      "disagreements_count": len(disagreements),
      "adjudicated_stale_count": n_stale,
      "adjudicated_safe_count": n_safe,
      "policy_results": rows,
  }
  OUT_JSON.write_text(json.dumps(out_data, indent=2), encoding="utf-8")

  md = [
      "# Human-Labeled Evaluation Results (Adjudicated Blind Ground Truth)",
      "",
      f"- **Inter-Rater Agreement:** `{agree_pct}%` raw agreement, **Cohen's $\\kappa$ = `{kappa}`** ({len(disagreements)} disagreements adjudicated out of {n})",
      f"- **Final Ground Truth Split:** `{n_stale}` stale (`NO`), `{n_safe}` still-valid (`YES`)",
      "",
      f"| Policy | Missed Breaks (`n={n_stale}`) | False Aborts (`n={n_safe}`) | Replans Avoided |",
      "|---|---:|---:|---:|",
  ]
  for r in rows:
    md.append(f"| {r['policy']} | {r['missed_breaks_pct']:.1f}% ({r['missed_count']}/{n_stale}) | {r['false_aborts_pct']:.1f}% ({r['false_abort_count']}/{n_safe}) | {r['replans_avoided_pct']:.1f}% |")

  OUT_MD.write_text("\n".join(md), encoding="utf-8")
  print("\n".join(md))


if __name__ == "__main__":
  main()
