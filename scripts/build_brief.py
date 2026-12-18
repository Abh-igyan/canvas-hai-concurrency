"""Fetch remaining MSRA/canvas papers via search_arxiv.py and assemble a compact grounded brief."""

import json
import os
from pathlib import Path
import re
import subprocess
import time

ARXIV_SCRIPT = Path(
    r"C:\Users\Abhigyan\.gemini\config\plugins\scientific-literature\skills\literature_search_arxiv\scripts\search_arxiv.py"
)
DATA_DIR = Path(__file__).resolve().parent.parent / "data"


def make_key(paper: dict) -> str:
  authors = paper.get("authors") or ["unknown"]
  last = re.sub(r"[^a-z]", "", authors[0].split()[-1].lower()) or "author"
  year = (paper.get("published") or "2026")[:4]
  first_word = re.sub(
      r"[^a-z0-9]",
      "",
      (paper.get("title") or "paper").split(":")[0].split()[0].lower(),
  )
  return f"{last}{year}{first_word}"


def summarize_abstract(summary: str, max_chars: int = 380) -> str:
  clean = " ".join((summary or "").split())
  if len(clean) <= max_chars:
    return clean
  cut = clean[:max_chars].rsplit(".", 1)[0]
  return (cut + ".") if len(cut) > 120 else clean[: max_chars - 3] + "..."


def main() -> None:
  env = os.environ.copy()
  env["UV_TLS_CA_STORE"] = "system"

  query = 'ti:"Interaction, Process, Infrastructure" OR ti:"Rewriting Video" OR ti:Brickify OR ti:"Magentic-UI"'
  time.sleep(3.5)
  res = subprocess.run(
      ["uv", "run", str(ARXIV_SCRIPT), "--query", query, "--max_results", "10"],
      capture_output=True,
      text=True,
      encoding="utf-8",
      env=env,
  )
  extra_papers = []
  if res.returncode == 0 and res.stdout.strip():
    extra_data = json.loads(res.stdout)
    extra_papers = extra_data.get("papers", [])
  else:
    print("Extra query stderr:", res.stderr)
  (DATA_DIR / "arxiv_extra1.json").write_text(
      json.dumps({"papers": extra_papers}, indent=2), encoding="utf-8"
  )

  all_papers = []
  seen_ids = set()
  for fname in ["arxiv_core.json", "arxiv_extra1.json", "arxiv_canvas.json"]:
    p = DATA_DIR / fname
    if not p.exists():
      continue
    data = json.loads(p.read_text(encoding="utf-8-sig"))
    for paper in data.get("papers", []):
      pid = paper.get("id", "")
      base_id = pid.split("v")[0]
      if not pid or base_id in seen_ids:
        continue
      # Skip off-topic poster/image-gen only if needed, keep core canvas/HAI papers
      if base_id in {"2606.15867", "2602.15090"}:
        continue
      seen_ids.add(base_id)
      all_papers.append(paper)

  used_keys = {}
  brief = []
  for paper in all_papers:
    k = make_key(paper)
    if k in used_keys:
      used_keys[k] += 1
      k = f"{k}{used_keys[k]}"
    else:
      used_keys[k] = 1

    authors = paper.get("authors") or []
    author_str = (
        f"{authors[0]} et al."
        if len(authors) > 2
        else ", ".join(authors)
    )
    venue = paper.get("comment") or paper.get("primary_category") or "arXiv"
    if len(venue) > 70:
      venue = venue[:67] + "..."
    year = (paper.get("published") or "")[:4]
    brief.append({
        "key": k,
        "arxiv_id": paper["id"],
        "url": f"https://arxiv.org/abs/{paper['id']}",
        "title": paper["title"],
        "authors": author_str,
        "venue_or_year": f"{year} | {venue}",
        "takeaway": summarize_abstract(paper.get("summary", "")),
    })

  out_path = DATA_DIR / "literature_brief.json"
  out_path.write_text(json.dumps(brief, indent=2), encoding="utf-8")
  print(f"Wrote {len(brief)} verified papers to {out_path}")
  for item in brief:
    print(f"  [{item['key']}] {item['arxiv_id']} | {item['title']}")


if __name__ == "__main__":
  main()
