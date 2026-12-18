"""Download HTML full text of key anchor papers via arXiv skill script and extract clean text."""

from html.parser import HTMLParser
import os
from pathlib import Path
import subprocess
import time

DOWNLOAD_SCRIPT = Path(
    r"C:\Users\Abhigyan\.gemini\config\plugins\scientific-literature\skills\literature_search_arxiv\scripts\download_paper.py"
)
PAPERS_DIR = Path(__file__).resolve().parent.parent / "papers"

ANCHOR_IDS = [
    ("zoro_2604.15625", "2604.15625v3"),
    ("doubleagents_2509.12626", "2509.12626v4"),
    ("tickingcollab_2606.15684", "2606.15684v1"),
    ("ipi_2506.11718", "2506.11718v2"),
    ("jarvishub_2607.23588", "2607.23588v1"),
    ("voca_2610.04706", "2610.04706v1"),
]


class TextExtractor(HTMLParser):
  """Minimal stdlib HTML-to-text extractor skipping scripts/styles/math-noise."""

  def __init__(self) -> None:
    super().__init__()
    self.skip_depth = 0
    self.chunks: list[str] = []

  def handle_starttag(self, tag: str, attrs) -> None:
    if tag in {"script", "style", "svg", "noscript"}:
      self.skip_depth += 1
    elif tag in {"h1", "h2", "h3", "h4", "p", "li", "section"} and self.skip_depth == 0:
      self.chunks.append("\n")

  def handle_endtag(self, tag: str) -> None:
    if tag in {"script", "style", "svg", "noscript"} and self.skip_depth > 0:
      self.skip_depth -= 1
    elif tag in {"h1", "h2", "h3", "h4"} and self.skip_depth == 0:
      self.chunks.append("\n")

  def handle_data(self, data: str) -> None:
    if self.skip_depth == 0:
      s = " ".join(data.split())
      if s:
        self.chunks.append(s + " ")


def html_to_text(html_path: Path) -> str:
  parser = TextExtractor()
  parser.feed(html_path.read_text(encoding="utf-8", errors="ignore"))
  text = "".join(parser.chunks)
  lines = [line.strip() for line in text.splitlines() if line.strip()]
  return "\n".join(lines)


def main() -> None:
  PAPERS_DIR.mkdir(parents=True, exist_ok=True)
  env = os.environ.copy()
  env["UV_TLS_CA_STORE"] = "system"

  for slug, arxiv_id in ANCHOR_IDS:
    html_out = PAPERS_DIR / f"{slug}.html"
    txt_out = PAPERS_DIR / f"{slug}.txt"
    if txt_out.exists() and txt_out.stat().st_size > 1000:
      print(f"SKIP {slug}: already extracted")
      continue
    time.sleep(3.5)
    res = subprocess.run(
        [
            "uv",
            "run",
            str(DOWNLOAD_SCRIPT),
            "--id",
            arxiv_id,
            "--format",
            "html",
            "--output",
            str(html_out),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
    )
    if res.returncode == 0 and html_out.exists() and html_out.stat().st_size > 2000:
      extracted = html_to_text(html_out)
      txt_out.write_text(extracted, encoding="utf-8")
      print(f"OK {slug}: {len(extracted)} chars extracted")
    else:
      print(f"NO_HTML {slug}: rc={res.returncode} {res.stderr.strip()}")


if __name__ == "__main__":
  main()
