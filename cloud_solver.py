#!/usr/bin/env python3
"""Multimodal Gemini + Playwright autonomous solver for GA6 Question 2."""

from __future__ import annotations

import argparse
import base64
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

import ga6_core
import publish

WORK_DIR = Path("work")
STAGING_DIR = Path("staging")
MODELS = ["gemini-3.1-pro-preview", "gemini-2.5-pro", "gemini-3-flash-preview"]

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
        "name": "view_image",
        "description": "Inspect a PNG screenshot inside work/ (e.g. chart.png or a zoomed hover screenshot).",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "filename": {"type": "STRING", "description": "Relative PNG filename inside work/"},
            },
            "required": ["filename"],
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
        "description": "Click the GA6 exam Save button in headless Chrome and verify Saved: 2 / 2.",
        "parameters": {"type": "OBJECT", "properties": {}},
    },
]

SYSTEM_PROMPT = """You are solving TDS 2026 Sep GA6 Question 2 ("The chart without a CSV") autonomously.
Goal:
1. Extract the exact `assignment` ID and EVERY date code mapped to its exact whole-dollar integer revenue value from the interactive chart. Missing or wrong dates score zero.
2. Inspect `work/chart_dump.json` (`read_work_file`) and `work/chart.png` (`view_image`) first.
3. If the numbers are in Chart.js/Plotly/ECharts/Highcharts/D3 data, scripts, SVG text, or network payloads, verify them BOTH programmatically AND visually. If hover/click/zoom/legend/pan interactions are needed to reveal exact tooltips or all dates, write a Playwright script via `run_playwright_script` that imports `ga6_core`, opens `ga6_core.chart_url()`, hovers/clicks every data point or bar, logs exact tooltip/DOM values, and saves verification screenshots to `work/`.
4. Call `publish_and_submit` with exact integer values (`int`, never floats/strings), a clean `README.md`, and `extract.txt` (NO student email, NO quizSign, NO tokens, NO /questionData? URLs).
5. If `score < 1` (`correct < total`), inspect what could be missing, rounded, or shifted, fix it, and call `publish_and_submit` again (retries are allowed; best score counts).
6. As soon as `score == 1` (or on your final best attempt if near deadline), call `save_exam()` to record `Saved: 2 / 2` on the GA6 exam, then summarize the result concisely."""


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
      if exc.code in (404, 429, 500, 502, 503, 504):
        print(f"Model fallback from {model} (HTTP {exc.code})", flush=True)
        continue
      raise last_err from exc
    except Exception as exc:  # noqa: BLE001
      last_err = exc
      print(f"Model fallback from {model} ({type(exc).__name__})", flush=True)
      continue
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
) -> tuple[dict, dict | None]:
  if name == "read_work_file":
    path = _resolve_work_file(str(args["filename"]))
    if not path.is_file():
      return {"error": f"File not found: {args['filename']}"}, None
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
    }, None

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
      }, None
    except subprocess.TimeoutExpired:
      return {"error": "Script timed out after 90s"}, None

  if name == "view_image":
    path = _resolve_work_file(str(args["filename"]))
    if not path.is_file():
      return {"error": f"Image not found: {args['filename']}"}, None
    b64 = base64.b64encode(path.read_bytes()).decode("ascii")
    return {"attached": path.name, "bytes": path.stat().st_size}, {
        "inlineData": {"mimeType": "image/png", "data": b64}
    }

  if name == "publish_and_submit":
    STAGING_DIR.mkdir(parents=True, exist_ok=True)
    raw_values = args.get("values") or {}
    clean_values: dict[str, int] = {}
    for k, v in raw_values.items():
      if isinstance(v, bool):
        return {"ok": False, "error": f"Boolean value not allowed for {k}"}, None
      if isinstance(v, float):
        if not v.is_integer():
          return {"ok": False, "error": f"Non-integer float {v} for {k}"}, None
        clean_values[str(k)] = int(v)
      elif isinstance(v, int):
        clean_values[str(k)] = v
      else:
        return {"ok": False, "error": f"Expected integer for {k}, got {type(v).__name__}"}, None

    report_obj = {"assignment": str(args["assignment"]), "values": clean_values}
    (STAGING_DIR / "report.json").write_text(
        json.dumps(report_obj, indent=2) + "\n", encoding="utf-8"
    )
    (STAGING_DIR / "README.md").write_text(str(args["readme"]), encoding="utf-8")
    (STAGING_DIR / "extract.txt").write_text(str(args["extract_txt"]), encoding="utf-8")

    try:
      pub = publish.publish(STAGING_DIR)
    except Exception as exc:  # noqa: BLE001
      return {"ok": False, "stage": "publish", "error": ga6_core.sanitize_text(str(exc))}, None

    sub = ga6_core.submit_permalink(str(pub["permalink"]))
    score = sub.get("score")
    if isinstance(score, (int, float)) and score > float(state["best_score"]):
      state["best_score"] = float(score)
    if sub.get("ok") and score == 1:
      sub["note"] = "Full 1/1 achieved on Question 2! Call save_exam() now."
    return {"permalink": pub["permalink"], **sub}, None

  if name == "save_exam":
    try:
      res = ga6_core.save_exam(check_only=False)
      state["saved_2_of_2"] = bool(res.get("saved_is_2_of_2"))
      return res, None
    except Exception as exc:  # noqa: BLE001
      return {"error": ga6_core.sanitize_text(str(exc))}, None

  return {"error": f"Unknown tool: {name}"}, None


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

  state: dict[str, object] = {"best_score": 0.0, "saved_2_of_2": False}
  for turn in range(1, 17):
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
      result, extra_image = _handle_tool_call(fn_name, fn_args, state)
      print(f"[Result {turn}] {fn_name} -> {json.dumps(result)[:300]}", flush=True)
      response_parts.append({"functionResponse": {"name": fn_name, "response": result}})
      if extra_image:
        response_parts.append(extra_image)

    contents.append({"role": "user", "parts": response_parts})

  if float(state["best_score"]) > 0 and not state["saved_2_of_2"]:
    print("Safety net: calling save_exam()", flush=True)
    save_res = ga6_core.save_exam(check_only=False)
    state["saved_2_of_2"] = bool(save_res.get("saved_is_2_of_2"))
    print("Save result:", json.dumps(save_res), flush=True)

  print("Final solver state:", json.dumps(state), flush=True)
  return 0 if float(state["best_score"]) == 1.0 and state["saved_2_of_2"] else 1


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
