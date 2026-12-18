"""Plot honest pilot baseline comparison from saved semantic_benchmark_v2 & patch_with_geometry JSON."""

from __future__ import annotations

import json
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np

ROOT = Path(__file__).resolve().parent.parent
V2_JSON = ROOT / "outputs" / "semantic_benchmark_v2.json"
GEO_JSON = ROOT / "outputs" / "patch_with_geometry.json"
OUT_FIG = ROOT / "outputs" / "figures" / "fig_pilot_baselines.png"


def main() -> None:
  v2 = json.loads(V2_JSON.read_text(encoding="utf-8"))
  geo = json.loads(GEO_JSON.read_text(encoding="utf-8"))

  v2_sum = v2["summary"]
  core = [r for r in v2["records"] if not r["is_ambiguous_case"]]
  core_brk = [r for r in core if r["intended_breaking"]]
  core_hrm = [r for r in core if not r["intended_breaking"]]

  g_recs = {r["board_id"]: r for r in geo["records"]}

  policies = [
      "Field+Rules\n(Structural)",
      "Small Diff-\nVerifier",
      "Conservative\nCascade",
      "Diff-or-Patch\n(Diff-Only)",
      "Diff-or-Patch\n(+Zone Geo)",
      "Always-\nReplan",
  ]

  # 1. Core 30 Breaking Misses (/15) & Unnecessary Actions on Harmless (/15: false aborts or rewrites)
  misses = [
      sum(1 for r in core_brk if r["field_rules_allows"]),  # 15/15
      0,  # Small Diff-Verifier observed 0/15
      0,  # Cascade observed 0/15
      len(v2_sum["preliminary_core_30_notes"]["diff_patch_missed_ids"]) + len(v2_sum["preliminary_core_30_notes"]["diff_patch_invalid_patches_on_breaks"]),  # 1 missed + 3 bad patches = 4/15 unresolved
      len(geo["summary"]["core_missed_break_ids"]) + len(geo["summary"]["core_bad_patch_ids"]),  # 1 + 1 = 2/15 unresolved
      0,  # Always-Replan
  ]
  harmless_disrupt = [
      0,  # Field+Rules
      len(v2_sum["preliminary_core_30_notes"]["verifier_false_abort_ids"]),  # 2/15 false aborts
      0,  # Conservative Cascade eliminated [0, 21]
      sum(1 for r in core_hrm if r["diff_or_patch"]["status"] == "patched"),  # Board 22 over-patched (1/15)
      len(geo["summary"]["core_harmless_patched_ids"]),  # 9/15 unnecessary rewrites
      15,  # Always-Replan always re-runs planner
  ]

  tokens = [
      0.0,
      v2_sum["verifier_mean_tokens"],
      round((1.0 - v2_sum["conservative_prefilter_safe_skips_40"] / 40.0) * v2_sum["verifier_mean_tokens"], 1),
      v2_sum["diff_patch_mean_tokens"],
      geo["summary"]["mean_tokens"],
      v2_sum["replan_mean_tokens"],
  ]

  fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(12.2, 4.6), dpi=200)

  x = np.arange(len(policies))
  w = 0.36
  b1 = ax1.bar(x - w / 2, misses, width=w, color="#dc2626", label="Unresolved / Missed Breaks (/15)")
  b2 = ax1.bar(x + w / 2, harmless_disrupt, width=w, color="#f59e0b", label="Harmless False-Aborts or Rewrites (/15)")
  ax1.set_xticks(x)
  ax1.set_xticklabels(policies, fontsize=8.5)
  ax1.set_ylim(0, 17.5)
  ax1.set_ylabel("Board Count (out of 15 Core Cases)")
  ax1.set_title("Core 30 Benchmark Behavior (Developer-Authored)")
  ax1.grid(axis="y", alpha=0.25)
  ax1.legend(fontsize=8, loc="upper left")
  for rect in list(b1) + list(b2):
    val = int(rect.get_height())
    ax1.text(rect.get_x() + rect.get_width() / 2, val + 0.3, str(val), ha="center", va="bottom", fontsize=7.5)

  colors_tok = ["#64748b", "#16a34a", "#0d9488", "#2563eb", "#7c3aed", "#dc2626"]
  bt = ax2.bar(x, tokens, width=0.55, color=colors_tok)
  ax2.set_xticks(x)
  ax2.set_xticklabels(policies, fontsize=8.5)
  ax2.set_ylim(0, 980)
  ax2.set_ylabel("Mean Check / Policy Tokens (9-Node Boards)")
  ax2.set_title("Mean Tokens per Check (Excl. Replan Fallback)")
  ax2.grid(axis="y", alpha=0.25)
  for rect, val in zip(bt, tokens):
    ax2.text(rect.get_x() + rect.get_width() / 2, val + 16, f"{val:.0f}", ha="center", va="bottom", fontsize=8)

  fig.tight_layout()
  OUT_FIG.parent.mkdir(parents=True, exist_ok=True)
  fig.savefig(OUT_FIG, bbox_inches="tight")
  plt.close(fig)
  print("Saved", OUT_FIG)


if __name__ == "__main__":
  main()
