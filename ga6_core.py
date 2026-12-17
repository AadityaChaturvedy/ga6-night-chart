#!/usr/bin/env python3
"""Shared GA6 auth, status polling, headless Chrome capture, submit, and save helpers."""

from __future__ import annotations

import argparse
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

GA6_URL = "https://exam.sanand.workers.dev/tds-2026-09-ga6"
IST = ZoneInfo("Asia/Kolkata")
FALLBACK_AUTH_PATH = Path.home() / ".config" / "ga6_night_chart_auth.json"


def load_auth() -> dict[str, str]:
  email = os.environ.get("GA6_EMAIL", "").strip()
  quiz_sign = os.environ.get("GA6_QUIZ_SIGN", "").strip()
  if not (email and quiz_sign) and FALLBACK_AUTH_PATH.is_file():
    data = json.loads(FALLBACK_AUTH_PATH.read_text(encoding="utf-8"))
    email = str(data.get("email", "")).strip()
    quiz_sign = str(data.get("quizSign", "")).strip()
  if not (email and quiz_sign):
    raise RuntimeError("Missing GA6_EMAIL / GA6_QUIZ_SIGN credentials")
  return {"email": email, "quizSign": quiz_sign}


def sanitize_text(text: str, auth: dict[str, str] | None = None) -> str:
  out = text
  secrets: list[str] = []
  if auth:
    secrets.extend([auth.get("quizSign", ""), auth.get("email", "")])
  for key in ("GA6_QUIZ_SIGN", "GA6_EMAIL", "GEMINI_API_KEY", "GITHUB_TOKEN"):
    val = os.environ.get(key, "")
    if val:
      secrets.append(val)
  for raw in secrets:
    if not raw:
      continue
    for variant in (raw, urllib.parse.quote(raw, safe=""), urllib.parse.quote_plus(raw)):
      if variant:
        out = out.replace(variant, "[REDACTED]")
  return out


def chart_url(auth: dict[str, str] | None = None) -> str:
  auth = auth or load_auth()
  qs = urllib.parse.urlencode({
      "email": auth["email"],
      "quizSign": auth["quizSign"],
      "questionId": "q-night-chart-server",
  })
  return f"https://exam.sanand.workers.dev/questionData?{qs}"


def _get_json(url: str, headers: dict[str, str] | None = None) -> dict:
  req = urllib.request.Request(
      url,
      headers={
          "Cache-Control": "no-store",
          "User-Agent": "Mozilla/5.0",
          **(headers or {}),
      },
  )
  with urllib.request.urlopen(req, timeout=20) as resp:
    return json.loads(resp.read().decode("utf-8"))


def _format_ist(value: object) -> str | None:
  if value is None or value == "":
    return None
  try:
    if isinstance(value, (int, float)):
      ts = value / 1000.0 if value > 1e12 else float(value)
      return datetime.fromtimestamp(ts, tz=IST).isoformat(timespec="seconds")
    if isinstance(value, str):
      dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
      if dt.tzinfo is None:
        dt = dt.replace(tzinfo=IST)
      return dt.astimezone(IST).isoformat(timespec="seconds")
  except Exception:  # noqa: BLE001
    return str(value)
  return str(value)


def check_status() -> dict[str, object]:
  auth = load_auth()
  email = auth["email"]
  quiz_sign = auth["quizSign"]

  qs_status = urllib.parse.urlencode(
      {"email": email, "quizSign": quiz_sign, "questionId": "q-night-chart-server"}
  )
  status = _get_json(f"https://exam.sanand.workers.dev/night-chart-status?{qs_status}")

  qs_filter = urllib.parse.urlencode(
      {"quiz": "tds-2026-09-ga6", "email": email, "history": "1", "limit": "3", "positives": "1"}
  )
  saved_resp = _get_json(
      f"https://exam.sanand.workers.dev/filter?{qs_filter}",
      headers={"Authorization": f"Bearer {quiz_sign}"},
  )
  saves = saved_resp.get("data") or []
  latest = saves[0] if saves else {}

  return {
      "checked_at_ist": datetime.now(IST).isoformat(timespec="seconds"),
      "active": bool(status.get("active", False)),
      "q2_score": status.get("score", 0),
      "deadline_ist": _format_ist(status.get("deadline")),
      "saved_total": latest.get("total"),
      "saved_max": latest.get("max"),
      "saved_time_ist": _format_ist(latest.get("time")),
      "history_count": len(status.get("history") or []),
  }


def launch_chrome(playwright):
  try:
    return playwright.chromium.launch(channel="chrome", headless=True)
  except Exception:  # noqa: BLE001
    return playwright.chromium.launch(headless=True)


def open_ga6_page(playwright, auth: dict[str, str]):
  browser = launch_chrome(playwright)
  context = browser.new_context(viewport={"width": 1440, "height": 900})
  context.add_init_script(
      f"localStorage.setItem('user', {json.dumps(json.dumps(auth))});"
  )
  page = context.new_page()
  page.goto(GA6_URL, wait_until="domcontentloaded", timeout=30000)
  page.wait_for_selector("#logged-in-email", timeout=20000)
  page.wait_for_selector("#q-night-chart-server-status", timeout=20000)
  page.wait_for_function(
      """() => {
        const el = document.getElementById('q-night-chart-server-status');
        return el && el.textContent && el.textContent.trim().length > 0;
      }""",
      timeout=20000,
  )
  page.wait_for_timeout(1500)
  return browser, context, page


def test_ga6() -> dict[str, object]:
  from playwright.sync_api import sync_playwright

  auth = load_auth()
  with sync_playwright() as p:
    browser, _context, page = open_ga6_page(p, auth)
    try:
      logged_in_text = page.locator("#logged-in-email").inner_text()
      status_text = page.locator("#q-night-chart-server-status").inner_text().strip()
      controls_hidden = page.locator("#q-night-chart-server-controls").evaluate(
          "el => Boolean(el.hidden)"
      )
      saved_text = page.locator("#saved-score").inner_text().strip()
      return {
          "logged_in": auth["email"] in logged_in_text,
          "status_text": sanitize_text(status_text, auth),
          "controls_hidden": controls_hidden,
          "saved_text": sanitize_text(saved_text, auth),
      }
    finally:
      browser.close()


def capture_chart(work_dir: Path) -> dict[str, object]:
  from playwright.sync_api import sync_playwright

  auth = load_auth()
  work_dir.mkdir(parents=True, exist_ok=True)
  captured_responses: list[dict[str, object]] = []

  with sync_playwright() as p:
    browser = launch_chrome(p)
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    context.add_init_script(
        f"localStorage.setItem('user', {json.dumps(json.dumps(auth))});\n"
        """(() => {
          window.__canvasTextLog = [];
          const proto = window.CanvasRenderingContext2D && window.CanvasRenderingContext2D.prototype;
          if (!proto) return;
          for (const fn of ['fillText', 'strokeText']) {
            const orig = proto[fn];
            if (typeof orig !== 'function') continue;
            proto[fn] = function(text, x, y, ...rest) {
              try {
                if (window.__canvasTextLog.length < 5000) {
                  window.__canvasTextLog.push({ text: String(text), x: Number(x), y: Number(y) });
                }
              } catch {}
              return orig.call(this, text, x, y, ...rest);
            };
          }
        })();"""
    )
    page = context.new_page()

    def on_response(resp) -> None:
      if "exam.sanand.workers.dev" not in resp.url:
        return
      ctype = (resp.headers.get("content-type") or "").lower()
      if "json" not in ctype and "text" not in ctype and "javascript" not in ctype:
        return
      try:
        body = resp.text()
      except Exception:  # noqa: BLE001
        return
      if len(body) > 200000:
        body = body[:200000] + "...[TRUNCATED]"
      captured_responses.append({
          "url": sanitize_text(resp.url, auth),
          "status": resp.status,
          "content_type": ctype,
          "body": sanitize_text(body, auth),
      })

    page.on("response", on_response)
    page.goto(chart_url(auth), wait_until="networkidle", timeout=30000)
    page.wait_for_timeout(2000)

    screenshot_path = work_dir / "chart.png"
    html_path = work_dir / "chart.html"
    dump_path = work_dir / "chart_dump.json"

    page.screenshot(path=str(screenshot_path), full_page=True)
    html_path.write_text(sanitize_text(page.content(), auth), encoding="utf-8")

    dom_info = page.evaluate("""() => {
      const scripts = Array.from(document.querySelectorAll('script')).map(s => ({
        src: s.src || null,
        text: s.src ? null : (s.textContent || '').slice(0, 50000)
      }));
      const svgs = Array.from(document.querySelectorAll('svg')).map((svg, i) => {
        const rect = svg.getBoundingClientRect();
        const texts = Array.from(svg.querySelectorAll('text, tspan'))
          .map(t => (t.textContent || '').trim()).filter(Boolean);
        return {
          index: i,
          width: rect.width,
          height: rect.height,
          text_count: texts.length,
          texts: texts.slice(0, 200),
          d3_data_count: svg.querySelectorAll('*').length
        };
      });
      const canvases = Array.from(document.querySelectorAll('canvas')).map((c, i) => {
        const rect = c.getBoundingClientRect();
        return { index: i, id: c.id || null, width: rect.width, height: rect.height };
      });
      const libs = {};
      if (window.Chart && window.Chart.instances) {
        try {
          libs.chartjs = Object.values(window.Chart.instances).map(ch => ({
            type: ch.config?.type,
            data: ch.data
          }));
        } catch {}
      }
      const plotlyDivs = Array.from(document.querySelectorAll('.js-plotly-plot'));
      if (plotlyDivs.length) {
        libs.plotly = plotlyDivs.map(d => ({ data: d.data, layout: d.layout }));
      }
      if (window.echarts) {
        try {
          libs.echarts = Array.from(document.querySelectorAll('[_echarts_instance_]')).map(el => {
            const inst = window.echarts.getInstanceByDom(el);
            return inst ? inst.getOption() : null;
          });
        } catch {}
      }
      if (window.Highcharts && window.Highcharts.charts) {
        try {
          libs.highcharts = window.Highcharts.charts.filter(Boolean).map(c =>
            c.series.map(s => ({
              name: s.name,
              data: s.options?.data || s.data.map(p => ({ name: p.name, category: p.category, x: p.x, y: p.y }))
            }))
          );
        } catch {}
      }
      if (window.d3) {
        try {
          const bound = [];
          document.querySelectorAll('svg *').forEach(el => {
            if (el.__data__ !== undefined) bound.push(el.__data__);
          });
          if (bound.length) libs.d3_bound = bound.slice(0, 500);
        } catch {}
      }
      return {
        title: document.title,
        body_text: document.body ? document.body.innerText : '',
        scripts,
        svgs,
        canvases,
        canvas_texts: (window.__canvasTextLog || []).slice(0, 1000),
        libs
      };
    }""")

    browser.close()

  dump = {
      "title": sanitize_text(str(dom_info.get("title", "")), auth),
      "body_text": sanitize_text(str(dom_info.get("body_text", "")), auth),
      "scripts": json.loads(sanitize_text(json.dumps(dom_info.get("scripts", [])), auth)),
      "svgs": json.loads(sanitize_text(json.dumps(dom_info.get("svgs", [])), auth)),
      "canvases": dom_info.get("canvases", []),
      "canvas_texts": json.loads(sanitize_text(json.dumps(dom_info.get("canvas_texts", [])), auth)),
      "libs": json.loads(sanitize_text(json.dumps(dom_info.get("libs", {}), default=str), auth)),
      "network_responses": captured_responses,
  }
  dump_path.write_text(json.dumps(dump, indent=2) + "\n", encoding="utf-8")

  return {
      "screenshot": str(screenshot_path),
      "html": str(html_path),
      "dump": str(dump_path),
      "svg_count": len(dump["svgs"]),
      "canvas_count": len(dump["canvases"]),
      "canvas_text_count": len(dump["canvas_texts"]),
      "script_count": len(dump["scripts"]),
      "network_count": len(captured_responses),
      "detected_libs": sorted(dump["libs"].keys()),
  }


def submit_permalink(permalink: str) -> dict[str, object]:
  auth = load_auth()
  body = json.dumps({
      "email": auth["email"],
      "quizSign": auth["quizSign"],
      "url": permalink,
  }).encode("utf-8")
  req = urllib.request.Request(
      "https://exam.sanand.workers.dev/night-chart-submit",
      data=body,
      method="POST",
      headers={"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"},
  )
  try:
    with urllib.request.urlopen(req, timeout=30) as resp:
      data = json.loads(resp.read().decode("utf-8"))
      return {
          "ok": True,
          "correct": data.get("correct"),
          "total": data.get("total"),
          "score": data.get("score"),
      }
  except urllib.error.HTTPError as exc:
    raw = exc.read().decode("utf-8", errors="replace")
    try:
      err = json.loads(raw).get("error", raw)
    except Exception:  # noqa: BLE001
      err = raw
    return {"ok": False, "status": exc.code, "error": sanitize_text(str(err), auth)}


def save_exam(check_only: bool = False) -> dict[str, object]:
  from playwright.sync_api import sync_playwright

  auth = load_auth()
  with sync_playwright() as p:
    browser, _context, page = open_ga6_page(p, auth)
    try:
      btn = page.locator("button.save-action:not(.d-none)").first
      if btn.count() == 0:
        btn = page.locator("button:has-text('Save')").first
      btn.wait_for(state="visible", timeout=15000)
      enabled = btn.is_enabled()
      saved_navbar = sanitize_text(page.locator("#saved-score").inner_text().strip(), auth)
      if check_only:
        return {
            "save_button_visible": True,
            "save_button_enabled": enabled,
            "saved_navbar": saved_navbar,
        }

      btn.click()
      page.wait_for_selector("#submission-status .alert", timeout=30000)
      heading = page.locator("#submission-status .alert-heading").first.inner_text().strip()
      saved_navbar_after = sanitize_text(page.locator("#saved-score").inner_text().strip(), auth)
      match = re.search(r"Saved:\s*(\d+(?:\.\d+)?)\s*/\s*(\d+(?:\.\d+)?)", heading)
      saved_total = float(match.group(1)) if match else None
      saved_max = float(match.group(2)) if match else None
      return {
          "saved_heading": sanitize_text(heading, auth),
          "saved_navbar": saved_navbar_after,
          "saved_total": saved_total,
          "saved_max": saved_max,
          "saved_ok": bool(match),
      }
    finally:
      browser.close()


def main() -> int:
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("--check-status", action="store_true")
  parser.add_argument("--test-ga6", action="store_true")
  parser.add_argument("--check-save-ui", action="store_true")
  parser.add_argument("--save-only", action="store_true")
  args = parser.parse_args()

  if args.check_status:
    print(json.dumps(check_status()))
    return 0
  if args.test_ga6:
    print(json.dumps(test_ga6()))
    return 0
  if args.check_save_ui:
    print(json.dumps(save_exam(check_only=True)))
    return 0
  if args.save_only:
    res = save_exam(check_only=False)
    print(json.dumps(res))
    return 0 if res.get("saved_ok") else 1

  parser.error("Specify one of --check-status, --test-ga6, --check-save-ui, --save-only")
  return 2


if __name__ == "__main__":
  raise SystemExit(main())
