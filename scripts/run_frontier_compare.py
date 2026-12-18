# /// script
# requires-python = ">=3.10"
# dependencies = [
#   "google-genai>=2.30.0",
#   "python-dotenv>=1.0.0",
# ]
# ///
"""Run one-shot parallel research design queries on Gemini 4 Carbon and Neon.

Loads GEMINI_API_KEY from ~/.env, reads a compact grounded literature brief,
dispatches identical structured prompts to gemini-4-carbon and gemini-4-neon
in parallel, saves outputs, and records exact token usage and latency.
"""

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import os
from pathlib import Path
import time

from dotenv import load_dotenv
from google import genai
from google.genai import types


DEFAULT_MODELS = [
    ("carbon", "gemini-4-carbon", "HIGH"),
    ("neon", "gemini-4-neon", "MEDIUM"),
]


SYSTEM_INSTRUCTION = """You are a senior HCI & Agentic AI researcher (ACM CHI / UIST / AAMAS caliber).
Design a crisp, original, buildable, and empirically evaluable research system + paper on
"Multimodal Live Canvas Collaboration" for Human-Agent Interaction.

STRICT RULES:
1. Ground every literature claim ONLY in the provided verified papers (cite by [key], e.g. [wang2026zoro]).
   Do NOT invent any paper titles, authors, venues, or empirical results.
2. Do NOT propose fake/synthetic user quotes or fabricated human-study numbers.
   Design real, automated, reproducible system benchmarks (plus optional small human pilot protocol).
3. Be concrete, concise, and build-ready (target ~1,200-1,600 words total).
"""


def build_prompt(lit_brief_text: str) -> str:
  """Construct the concise, token-efficient research design prompt."""
  return f"""Context:
We want to design a novel research system & publishable paper on **Multimodal Live Canvas Collaboration**
(agents embedded directly inside live drawing/diagram/document/editor canvases rather than linear chat boxes),
positioned at the sweet spot between:
- Sitong Wang's research (active rule controls, socially embedded human-agent alignment, task-structured context curation, multimodal authoring)
- Juheon Yi's research (time-sensitive complementary multi-agent collaboration under latency/partial observability, real-time agent-augmented communication, MLLM reasoning)

Verified Literature Brief (cite ONLY these keys):
{lit_brief_text}

Deliverables (use exact numbered headings):
1. **Research Gap & Thesis**: Identify the sharpest unaddressed gap bridging spatial canvases, active controls, and real-time latency constraints. State 1 crisp thesis sentence and 3 testable research questions (RQ1-RQ3).
2. **System Design ("Lively Canvas Agent")**: Propose an original named system architecture. Specify:
   - Canvas state representation (vision screenshots + structured scene graph/DOM)
   - Fast-vs-Slow dual loop (low-latency local/Hydrogen spatial cues vs. deeper Carbon/Neon reasoning)
   - Interruption & mixed-initiative policy (when the agent acts directly vs. previews ghost overlays vs. asks)
   - Active spatial/behavioral rule enforcement (extending rule-following to 2D canvas regions)
3. **Minimal Buildable Prototype Spec**: Tech stack (Python FastAPI + HTML5/SVG Canvas + Gemini API) buildable and testable locally on localhost, including exact Gemini API multimodal inputs/outputs.
4. **Reproducible Benchmark & Evaluation Plan**: Design 3 concrete canvas collaboration benchmark tasks with scripted user-edit traces + time pressure + rule constraints. Define exact quantitative metrics (e.g., spatial grounding accuracy, rule-adherence rate, stale-action/collision rate under inference delay, end-to-end latency, token cost) comparing baseline linear chat vs. single-speed agent vs. our dual-loop active canvas system, plus ablations across Hydrogen / Neon / Carbon.
5. **Paper Outline & Venue Strategy**: Section-by-section outline with target figure ideas and target submission venues (arXiv cs.HC/cs.AI + CHI/UIST/IUI workshop).
"""


def run_one_model(
    client: genai.Client,
    alias: str,
    model_id: str,
    thinking_level_name: str,
    prompt: str,
    max_output_tokens: int,
    out_dir: Path,
) -> dict:
  """Execute a single generate_content call and persist its output and metrics."""
  level_enum = getattr(types.ThinkingLevel, thinking_level_name)
  config = types.GenerateContentConfig(
      system_instruction=SYSTEM_INSTRUCTION,
      thinking_config=types.ThinkingConfig(
          thinking_level=level_enum,
          include_thoughts=False,
      ),
      max_output_tokens=max_output_tokens,
  )

  t0 = time.perf_counter()
  used_thinking = thinking_level_name
  try:
    response = client.models.generate_content(
        model=model_id,
        contents=prompt,
        config=config,
    )
  except Exception as exc:
    # Retry once without thinking_config only if the model rejects ThinkingConfig
    if "thinking" in str(exc).lower():
      used_thinking = "default(fallback)"
      fallback_cfg = types.GenerateContentConfig(
          system_instruction=SYSTEM_INSTRUCTION,
          max_output_tokens=max_output_tokens,
      )
      response = client.models.generate_content(
          model=model_id,
          contents=prompt,
          config=fallback_cfg,
      )
    else:
      raise

  elapsed = round(time.perf_counter() - t0, 2)
  text = response.text or ""
  out_path = out_dir / f"{alias}_proposal.md"
  out_path.write_text(text, encoding="utf-8")

  meta = response.usage_metadata
  metrics = {
      "alias": alias,
      "model": model_id,
      "thinking_level": used_thinking,
      "elapsed_sec": elapsed,
      "prompt_tokens": getattr(meta, "prompt_token_count", None) if meta else None,
      "thoughts_tokens": getattr(meta, "thoughts_token_count", None) if meta else None,
      "output_tokens": getattr(meta, "candidates_token_count", None) if meta else None,
      "total_tokens": getattr(meta, "total_token_count", None) if meta else None,
      "output_chars": len(text),
      "output_file": str(out_path),
  }
  return metrics


def main() -> None:
  parser = argparse.ArgumentParser(
      description="Compare Gemini 4 Carbon and Neon on multimodal canvas research."
  )
  parser.add_argument(
      "--brief",
      type=Path,
      default=Path(__file__).resolve().parent.parent / "data" / "literature_brief.json",
      help="Path to grounded literature_brief.json",
  )
  parser.add_argument(
      "--out-dir",
      type=Path,
      default=Path(__file__).resolve().parent.parent / "outputs",
      help="Directory to write proposal markdown and metrics JSON",
  )
  parser.add_argument(
      "--max-output-tokens",
      type=int,
      default=12288,
      help="Output token cap (includes thinking + answer tokens) per model",
  )
  parser.add_argument(
      "--vertexai",
      action="store_true",
      help="Route through Vertex AI instead of Gemini Developer API",
  )
  args = parser.parse_args()

  load_dotenv(Path.home() / ".env")
  api_key = (os.environ.get("GEMINI_API_KEY") or "").strip()
  if not api_key:
    raise SystemExit("ERROR: GEMINI_API_KEY is missing from environment and ~/.env")

  if not args.brief.exists():
    raise SystemExit(f"ERROR: Literature brief not found: {args.brief}")

  brief_data = json.loads(args.brief.read_text(encoding="utf-8"))
  compact_lines = []
  for item in brief_data:
    compact_lines.append(
        f"[{item['key']}] {item['title']} ({item['authors']}, {item['venue_or_year']}, {item['url']}): {item['takeaway']}"
    )
  prompt = build_prompt("\n".join(compact_lines))

  args.out_dir.mkdir(parents=True, exist_ok=True)
  (args.out_dir / "prompt_sent.txt").write_text(prompt, encoding="utf-8")

  client = (
      genai.Client(vertexai=True, api_key=api_key)
      if args.vertexai
      else genai.Client(api_key=api_key)
  )
  results = []
  with ThreadPoolExecutor(max_workers=len(DEFAULT_MODELS)) as pool:
    futures = {
        pool.submit(
            run_one_model,
            client,
            alias,
            model_id,
            thinking_level,
            prompt,
            args.max_output_tokens,
            args.out_dir,
        ): alias
        for alias, model_id, thinking_level in DEFAULT_MODELS
    }
    for fut in as_completed(futures):
      alias = futures[fut]
      try:
        results.append(fut.result())
      except Exception as exc:
        results.append({"alias": alias, "error": str(exc)})

  metrics_path = args.out_dir / "run_metrics.json"
  metrics_path.write_text(json.dumps(results, indent=2), encoding="utf-8")
  print(json.dumps(results, indent=2))


if __name__ == "__main__":
  main()
