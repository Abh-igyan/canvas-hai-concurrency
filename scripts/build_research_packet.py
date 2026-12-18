"""Generate RESEARCH_PACKET.md combining all 20 verified arXiv papers + full-text extracts."""

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"

GROUP_MAP = {
    "2509.12626": "1. Sitong Wang & Juheon Yi (MSRA Beijing / Collaborators)",
    "2604.15625": "1. Sitong Wang & Juheon Yi (MSRA Beijing / Collaborators)",
    "2601.08565": "1. Sitong Wang & Juheon Yi (MSRA Beijing / Collaborators)",
    "2606.15684": "1. Sitong Wang & Juheon Yi (MSRA Beijing / Collaborators)",
    "2607.22854": "1. Sitong Wang & Juheon Yi (MSRA Beijing / Collaborators)",
    "2510.02282": "1. Sitong Wang & Juheon Yi (MSRA Beijing / Collaborators)",
    "2506.11718": "2. Microsoft Research HAI Foundations & Group (Yan Lu / HAX)",
    "2610.12230": "2. Microsoft Research HAI Foundations & Group (Yan Lu / HAX)",
    "2507.22358": "2. Microsoft Research HAI Foundations & Group (Yan Lu / HAX)",
    "2412.10380": "2. Microsoft Research HAI Foundations & Group (Yan Lu / HAX)",
}


def main() -> None:
  full_records = {}
  for fname in ["arxiv_core.json", "arxiv_extra1.json", "arxiv_canvas.json"]:
    p = DATA_DIR / fname
    if not p.exists():
      continue
    data = json.loads(p.read_text(encoding="utf-8-sig"))
    for paper in data.get("papers", []):
      base = paper.get("id", "").split("v")[0]
      if base and base not in full_records:
        full_records[base] = paper

  brief = json.loads((DATA_DIR / "literature_brief.json").read_text(encoding="utf-8"))

  groups: dict[str, list[dict]] = {
      "1. Sitong Wang & Juheon Yi (MSRA Beijing / Collaborators)": [],
      "2. Microsoft Research HAI Foundations & Group (Yan Lu / HAX)": [],
      "3. Spatial, Multimodal & Agentic Canvas Systems (2023–2026)": [],
  }

  for item in brief:
    base = item["arxiv_id"].split("v")[0]
    rec = full_records.get(base, {})
    gname = GROUP_MAP.get(
        base, "3. Spatial, Multimodal & Agentic Canvas Systems (2023–2026)"
    )
    groups[gname].append({"brief": item, "full": rec})

  lines = [
      "# Research Packet: Multimodal Live Canvas Collaboration & Human-Agent Interaction",
      "",
      "This self-contained packet compiles **20 verified arXiv papers** (direct URLs + full abstracts) and **full-text technical extracts** from 6 anchor papers, prepared for frontier model review (Gemini Neon / Carbon / Claude Opus 5.5 / Sonnet 5.5).",
      "",
      "> **arXiv Notice:** Retrieved via the arXiv API (https://info.arxiv.org/help/api/index.html). Check individual paper licenses before redistributing.",
      "",
      "---",
      "",
      "## Quick Link Index (All 20 Papers)",
      "",
  ]

  for gname, items in groups.items():
    lines.append(f"### {gname}")
    for entry in items:
      b = entry["brief"]
      r = entry["full"]
      abs_url = f"https://arxiv.org/abs/{b['arxiv_id']}"
      pdf_url = r.get("pdf_url") or f"https://arxiv.org/pdf/{b['arxiv_id']}"
      authors = ", ".join(r.get("authors") or [b["authors"]])
      lines.append(
          f"- **`[{b['key']}]`** **{b['title']}** — {authors}  "
          f"\n  Abstract: {abs_url} | PDF: {pdf_url}"
      )
    lines.append("")

  lines.extend([
      "---",
      "",
      "## Full Abstracts & Metadata",
      "",
  ])

  for gname, items in groups.items():
    lines.append(f"### {gname}")
    lines.append("")
    for entry in items:
      b = entry["brief"]
      r = entry["full"]
      authors = ", ".join(r.get("authors") or [b["authors"]])
      pub = (r.get("published") or "")[:10]
      comment = r.get("comment") or r.get("primary_category") or ""
      doi = r.get("doi")
      summary = " ".join((r.get("summary") or b["takeaway"]).split())
      lines.append(f"#### [{b['key']}] {b['title']}")
      lines.append(f"- **Authors:** {authors}")
      lines.append(f"- **Published:** {pub} | **Category/Venue:** {comment}")
      if doi:
        lines.append(f"- **DOI:** https://doi.org/{doi}")
      lines.append(f"- **arXiv:** https://arxiv.org/abs/{b['arxiv_id']}")
      lines.append(f"- **Abstract:** {summary}")
      lines.append("")

  lines.extend([
      "---",
      "",
      "## Full-Text Technical Extracts (6 Downloaded Anchor Papers)",
      "",
      "Full extracted text files are saved in `canvas-hai-research/papers/*.txt`:",
      "- `zoro_2604.15625.txt` (92,980 chars) — *Enrich-Enforce-Evolve* for vibe coding. Controlled eval (36 sessions, 9 tasks, Cline + Claude Sonnet 4.6): overall rules followed improved to `0.80±0.08` vs `0.51±0.08` baseline; process rules jumped from `35%` to `87%`; feature completeness `0.77±0.13` vs `0.64±0.144`. **Key bottlenecks:** CLI-blocking enforcement, ~`4x` token overhead, static initial rule retrieval, text-heavy separate UI (5/12 study users reported cognitive load; 9 wanted inline UI).",
      "- `doubleagents_2509.12626.txt` (117,966 chars) — Distributed cognition alignment (`coordination agent` + `legible dashboard` + `policy module` turning user edits into reusable policies/templates/stop hooks) + interactive simulation testbed (10-person 2-day lab study + 3 real deployments). **Key insight:** Interactive rehearsal builds calibrated reliance, yet users still demand explicit control at uncertainty/edge-case boundaries.",
      "- `tickingcollab_2606.15684.txt` (79,085 chars) — *TickingCollabBench* (Minecraft, 634 valid configs across 3 tasks). Decouples reasoning accuracy (*Sync*) from real-time latency (*Async*). **Key finding:** Realistic ~20s API delay causes actions to go stale against dynamic events (GPT-5.1 task success drops `0.42→0.15`, `0.62→0.05`, `0.28→0.06` from Sync to Async). Distributed agents blow up communication tokens/time; centralized agents leave teammates idle during planning.",
      "- `ipi_2506.11718.txt` (47,257 chars) — *Interaction, Process, Infrastructure* three-layer architecture with five Process modules (`Problem Space`, `Workflow`, `Operations`, `Environment`, `Reflection`) supporting structural adaptation. Explicitly flags **Attention Orchestration**, **divergent human–AI interpretations**, and **representation/coordination overhead** as open challenges.",
      "- `jarvishub_2607.23588.txt` (45,000 chars) — Canvas-native creative harness formalizing state as $C_t = (G_t, X_t, M_t, U_t, L_t)$ and sequential updates $C_{t+1} = F(C_t, a_t, o_t, f_t, r_t)$ via protocol bridge + execution grants $\\Omega_t$. **Explicit limitations:** turn-based sequential loop (no concurrent human-edit concurrency/leases), qualitative demos rather than quantitative benchmarks, no semantic correctness guarantee.",
      "- `voca_2610.04706.txt` (123,622 chars) — *VoCa* formative study + 5-day deployment ($n=18$) on coordinating speech with live canvas object creation, annotation, and attention guidance—highlighting challenges in keeping what agents show synchronized with what users can follow and steer.",
      "",
      "*(Individual full-text files are also available locally in `canvas-hai-research/papers/`.)*",
  ])

  out_path = ROOT / "RESEARCH_PACKET.md"
  out_path.write_text("\n".join(lines), encoding="utf-8")
  print(f"Wrote {out_path} ({out_path.stat().st_size} bytes)")


if __name__ == "__main__":
  main()
