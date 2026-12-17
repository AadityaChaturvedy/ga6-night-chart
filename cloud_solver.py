#!/usr/bin/env python3
"""Multimodal Gemini + Playwright autonomous solver for GA6 Question 2."""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import ga6_core
import publish

WORK_DIR = Path("work")
STAGING_DIR = Path("staging")
MODELS = ["gemini-3-flash-preview", "gemini-3.1-flash-lite-preview"]

TOOL_DECLARATIONS = [
    {
        "name": "read_work_file",
        "description": "Read a slice of a file inside the work/ directory (e.g. chart_dump.json or chart.html).",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "filename": {"type": "STRING", "description": "Relative filename inside work/"},
                "offset": {"type": "INTEGER", "description": "Character offset (default 0)"},
                "limit": {"type": "INTEGER", "description": "Max characters to read (default 12000)"},
            },
            "required": ["filename"],
        },
    },
    {
        "name": "run_playwright_script",
        "description": (
            "Write and execute a Python Playwright script against the open chart page. "
            "Inside your script, use `import ga6_core` and `ga6_core.chart_url()` / `ga6_core.launch_chrome(p)` "
            "so no credentials are hardcoded, and save any zoomed/hovered screenshots to work/*.png."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "code": {"type": "STRING", "description": "Complete Python 3 script source"},
            },
            "required": ["code"],
        },
    },
    {
        "name": "view_images",
        "description": (
            "Inspect up to 20 PNG screenshots inside work/ in a SINGLE call "
            "(e.g. ['tooltips_grid.png'] or a batch of tooltip crops). Never inspect tooltip images one per turn."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "filenames": {
                    "type": "ARRAY",
                    "items": {"type": "STRING"},
                    "description": "List of up to 20 relative PNG filenames inside work/",
                },
            },
            "required": ["filenames"],
        },
    },
    {
        "name": "publish_and_submit",
        "description": (
            "Write report.json, README.md, and extract.txt, commit & push to GitHub, verify public raw URL, "
            "and submit the commit permalink to GA6 Question 2 for grading."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "assignment": {"type": "STRING", "description": "Exact assignment ID shown on the chart"},
                "values": {
                    "type": "OBJECT",
                    "description": "Mapping of date codes (e.g. D01) to exact whole-dollar integer revenue values",
                },
                "readme": {"type": "STRING", "description": "Concise README.md content (NO emails/tokens/URLs)"},
                "extract_txt": {
                    "type": "STRING",
                    "description": "Extraction script or reproducible instructions for extract.txt (NO emails/tokens/URLs)",
                },
            },
            "required": ["assignment", "values", "readme", "extract_txt"],
        },
    },
    {
        "name": "save_exam",
        "description": "Click the GA6 exam Save button in headless Chrome and confirm the saved score.",
        "parameters": {"type": "OBJECT", "properties": {}},
    },
]

SYSTEM_PROMPT = """You are solving TDS 2026 Sep GA6 Question 2 ("The chart without a CSV") autonomously.
Goal:
1. Extract the exact `assignment` ID and EVERY date code mapped to its exact whole-dollar integer revenue value from the interactive chart. Missing or wrong dates score zero.
2. First inspect `work/chart_dump.json` via `read_work_file` (`scripts`, `canvas_texts`, `body_text`, `svgs`, `libs`, `network_responses`) alongside the already-attached `work/chart.png`.
3. IMPORTANT — NEVER view tooltip screenshots one by one across multiple turns!
   - Fastest exact method (1 turn): For `<canvas>` charts with hover/click tooltips, write a Playwright script via `run_playwright_script` that injects a `CanvasRenderingContext2D.prototype.fillText` / `strokeText` hook via `context.add_init_script(...)`, hovers/clicks across all data points/bars, and prints the captured tooltip text strings directly to stdout.
   - Batch visual fallback (1 turn): If tooltips are drawn as vector paths/images instead of `fillText`, capture all tooltip crops in ONE Playwright script, stitch them into ONE labeled contact-sheet grid (`work/tooltips_grid.png`, 2-3 columns using `PIL.Image` / `ImageDraw` with clear `D01`, `D02`, ... labels), and call `view_images(["tooltips_grid.png"])` (or pass up to 16 crops in ONE `view_images` call).
4. Call `publish_and_submit` with exact integer values (`int`, never floats/strings), a clean `README.md`, and `extract.txt` (NO student email, NO quizSign, NO tokens, NO /questionData? URLs).
5. If `score < 1` (`correct < total`), inspect what could be missing, rounded, or shifted, fix it, and call `publish_and_submit` again (retries are allowed; best score counts).
6. As soon as `score == 1` (or on your final best attempt if near deadline), call `save_exam()` to confirm the saved GA6 score, then summarize the result concisely."""


def _parse_retry_delay(err_body: str) -> float | None:
  m = re.search(r'"retryDelay"\s*:\s*"([0-9]+(?:\.[0-9]+)?)s"', err_body)
  if not m:
    return None
  return max(15.0, min(70.0, float(m.group(1)) + 2.0))


def _call_gemini(
    api_key: str,
    contents: list[dict],
    tools: list[dict],
    system_instruction: str | None = None,
) -> dict:
  payload: dict[str, object] = {
      "contents": contents,
      "tools": [{"functionDeclarations": tools}],
      "generationConfig": {"temperature": 0.1},
  }
  if system_instruction:
    payload["systemInstruction"] = {"parts": [{"text": system_instruction}]}

  raw_body = json.dumps(payload).encode("utf-8")
  last_err: Exception | None = None

  for attempt in range(5):
    shortest_delay: float | None = None
    for model in MODELS:
      url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
      req = urllib.request.Request(
          url,
          data=raw_body,
          method="POST",
          headers={"Content-Type": "application/json"},
      )
      try:
        with urllib.request.urlopen(req, timeout=120) as resp:
          data = json.loads(resp.read().decode("utf-8"))
        data["_model"] = model
        return data
      except urllib.error.HTTPError as exc:
        err_body = ga6_core.sanitize_text(exc.read().decode("utf-8", errors="replace"))
        last_err = RuntimeError(f"Gemini {model} HTTP {exc.code}: {err_body[:300]}")
        if exc.code == 429:
          hint = _parse_retry_delay(err_body)
          if hint is not None:
            shortest_delay = hint if shortest_delay is None else min(shortest_delay, hint)
          print(f"Model fallback from {model} (HTTP 429)", flush=True)
          continue
        if exc.code in (404, 500, 502, 503, 504):
          print(f"Model fallback from {model} (HTTP {exc.code})", flush=True)
          continue
        raise last_err from exc
      except Exception as exc:  # noqa: BLE001
        last_err = exc
        print(f"Model fallback from {model} ({type(exc).__name__})", flush=True)
        continue

    if attempt < 4:
      wait_sec = shortest_delay if shortest_delay is not None else min(65.0, 25.0 * (attempt + 1))
      print(
          f"Rate-limited across all models; sleeping {wait_sec:.0f}s before retry round {attempt + 2}/5...",
          flush=True,
      )
      time.sleep(wait_sec)

  raise RuntimeError(f"All Gemini models failed: {last_err}")


def _resolve_work_file(filename: str) -> Path:
  base = WORK_DIR.resolve()
  target = (base / filename).resolve()
  if not target.is_relative_to(base):
    raise ValueError(f"Invalid work filename: {filename}")
  return target


def _handle_tool_call(
    name: str,
    args: dict,
    state: dict[str, object],
) -> tuple[dict, list[dict]]:
  if name == "read_work_file":
    path = _resolve_work_file(str(args["filename"]))
    if not path.is_file():
      return {"error": f"File not found: {args['filename']}"}, []
    text = path.read_text(encoding="utf-8", errors="replace")
    offset = max(0, int(args.get("offset", 0)))
    limit = min(40000, max(100, int(args.get("limit", 12000))))
    chunk = text[offset : offset + limit]
    return {
        "filename": args["filename"],
        "total_chars": len(text),
        "offset": offset,
        "returned_chars": len(chunk),
        "content": ga6_core.sanitize_text(chunk),
    }, []

  if name == "run_playwright_script":
    WORK_DIR.mkdir(parents=True, exist_ok=True)
    script_path = WORK_DIR / "extract_run.py"
    script_path.write_text(str(args["code"]), encoding="utf-8")
    env = {**os.environ, "PYTHONPATH": str(Path.cwd())}
    try:
      proc = subprocess.run(
          [sys.executable, str(script_path)],
          capture_output=True,
          text=True,
          timeout=90,
          env=env,
      )
      pngs = sorted(p.name for p in WORK_DIR.glob("*.png"))
      return {
          "returncode": proc.returncode,
          "stdout": ga6_core.sanitize_text(proc.stdout[-12000:]),
          "stderr": ga6_core.sanitize_text(proc.stderr[-4000:]),
          "png_files": pngs,
      }, []
    except subprocess.TimeoutExpired:
      return {"error": "Script timed out after 90s"}, []

  if name == "view_images":
    filenames = list(args.get("filenames") or [])[:20]
    attached: list[dict[str, object]] = []
    missing: list[str] = []
    img_parts: list[dict] = []
    for fname in filenames:
      path = _resolve_work_file(str(fname))
      if not path.is_file():
        missing.append(str(fname))
        continue
      b64 = base64.b64encode(path.read_bytes()).decode("ascii")
      attached.append({"filename": path.name, "bytes": path.stat().st_size})
      img_parts.append({"inlineData": {"mimeType": "image/png", "data": b64}})
    return {"attached": attached, "missing": missing}, img_parts

  if name == "publish_and_submit":
    STAGING_DIR.mkdir(parents=True, exist_ok=True)
    raw_values = args.get("values") or {}
    clean_values: dict[str, int] = {}
    for k, v in raw_values.items():
      if isinstance(v, bool):
        return {"ok": False, "error": f"Boolean value not allowed for {k}"}, []
      if isinstance(v, float):
        if not v.is_integer():
          return {"ok": False, "error": f"Non-integer float {v} for {k}"}, []
        clean_values[str(k)] = int(v)
      elif isinstance(v, int):
        clean_values[str(k)] = v
      else:
        return {"ok": False, "error": f"Expected integer for {k}, got {type(v).__name__}"}, []

    report_obj = {"assignment": str(args["assignment"]), "values": clean_values}
    (STAGING_DIR / "report.json").write_text(
        json.dumps(report_obj, indent=2) + "\n", encoding="utf-8"
    )
    (STAGING_DIR / "README.md").write_text(str(args["readme"]), encoding="utf-8")
    (STAGING_DIR / "extract.txt").write_text(str(args["extract_txt"]), encoding="utf-8")

    try:
      pub = publish.publish(STAGING_DIR)
    except Exception as exc:  # noqa: BLE001
      return {"ok": False, "stage": "publish", "error": ga6_core.sanitize_text(str(exc))}, []

    sub = ga6_core.submit_permalink(str(pub["permalink"]))
    score = sub.get("score")
    if isinstance(score, (int, float)) and score > float(state["best_score"]):
      state["best_score"] = float(score)
    if sub.get("ok") and score == 1:
      sub["note"] = "Full 1/1 achieved on Question 2! Call save_exam() now."
    return {"permalink": pub["permalink"], **sub}, []

  if name == "save_exam":
    try:
      res = ga6_core.save_exam(check_only=False)
      state["saved_ok"] = bool(res.get("saved_ok"))
      return res, []
    except Exception as exc:  # noqa: BLE001
      return {"error": ga6_core.sanitize_text(str(exc))}, []

  return {"error": f"Unknown tool: {name}"}, []


def run_smoke_test(api_key: str) -> int:
  ping_tool = [
      {
          "name": "ping",
          "description": "Echo a short test token to verify tool calling.",
          "parameters": {
              "type": "OBJECT",
              "properties": {"msg": {"type": "STRING"}},
              "required": ["msg"],
          },
      }
  ]
  resp = _call_gemini(
      api_key,
      [{"role": "user", "parts": [{"text": "Call the ping tool with msg='ok' right now."}]}],
      ping_tool,
  )
  parts = resp.get("candidates", [{}])[0].get("content", {}).get("parts", [])
  fn_calls = [p["functionCall"] for p in parts if "functionCall" in p]
  if not fn_calls or fn_calls[0].get("name") != "ping":
    raise RuntimeError(f"Expected ping functionCall, got: {parts}")
  print(json.dumps({"gemini_smoke_test": "OK", "model": resp.get("_model"), "call": fn_calls[0]}))
  return 0


def solve() -> int:
  api_key = os.environ.get("GEMINI_API_KEY", "").strip()
  if not api_key:
    raise RuntimeError("Missing GEMINI_API_KEY")

  summary = ga6_core.capture_chart(WORK_DIR)
  print("Captured chart:", json.dumps(summary), flush=True)

  chart_b64 = base64.b64encode((WORK_DIR / "chart.png").read_bytes()).decode("ascii")
  contents: list[dict] = [
      {
          "role": "user",
          "parts": [
              {
                  "text": (
                      f"The GA6 night chart is open! Initial capture summary:\n{json.dumps(summary)}\n\n"
                      "Attached is work/chart.png. Inspect work/chart_dump.json via read_work_file, "
                      "run Playwright hover/tooltip extraction if needed, publish & submit report.json, "
                      "and save the exam score."
                  )
              },
              {"inlineData": {"mimeType": "image/png", "data": chart_b64}},
          ],
      }
  ]

  state: dict[str, object] = {"best_score": 0.0, "saved_ok": False}
  for turn in range(1, 26):
    resp = _call_gemini(api_key, contents, TOOL_DECLARATIONS, SYSTEM_PROMPT)
    cand = resp.get("candidates", [{}])[0]
    model_content = cand.get("content", {"role": "model", "parts": []})
    contents.append(model_content)

    parts = model_content.get("parts", [])
    fn_calls = [p["functionCall"] for p in parts if "functionCall" in p]
    texts = [p["text"] for p in parts if "text" in p]
    if texts:
      print(f"[Turn {turn} | {resp.get('_model')}] {texts[-1][:500]}", flush=True)

    if not fn_calls:
      break

    response_parts: list[dict] = []
    for fc in fn_calls:
      fn_name = fc["name"]
      fn_args = fc.get("args") or {}
      print(f"[Tool {turn}] {fn_name}", flush=True)
      result, extra_images = _handle_tool_call(fn_name, fn_args, state)
      print(f"[Result {turn}] {fn_name} -> {json.dumps(result)[:300]}", flush=True)
      response_parts.append({"functionResponse": {"name": fn_name, "response": result}})
      response_parts.extend(extra_images)

    contents.append({"role": "user", "parts": response_parts})

  if float(state["best_score"]) > 0 and not state["saved_ok"]:
    print("Safety net: calling save_exam()", flush=True)
    save_res = ga6_core.save_exam(check_only=False)
    state["saved_ok"] = bool(save_res.get("saved_ok"))
    print("Save result:", json.dumps(save_res), flush=True)

  print("Final solver state:", json.dumps(state), flush=True)
  return 0 if float(state["best_score"]) == 1.0 and state["saved_ok"] else 1


def main() -> int:
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("--smoke-test", action="store_true")
  args = parser.parse_args()

  api_key = os.environ.get("GEMINI_API_KEY", "").strip()
  if not api_key:
    raise RuntimeError("Missing GEMINI_API_KEY")

  if args.smoke_test:
    return run_smoke_test(api_key)
  return solve()


if __name__ == "__main__":
  raise SystemExit(main())
