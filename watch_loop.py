#!/usr/bin/env python3
"""Zero-token 30-second poller for GitHub Actions GA6 night-chart watcher."""

from __future__ import annotations

import argparse
import os
import time
import urllib.error

import ga6_core


def _set_output(name: str, value: str) -> None:
  out_path = os.environ.get("GITHUB_OUTPUT", "").strip()
  if not out_path:
    return
  with open(out_path, "a", encoding="utf-8") as f:
    f.write(f"{name}={value}\n")


def main() -> int:
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("--once", action="store_true", help="Check once and exit")
  args = parser.parse_args()

  poll_interval = int(os.environ.get("POLL_INTERVAL", "30"))
  max_duration = int(os.environ.get("MAX_DURATION", "1140"))
  start = time.monotonic()
  checks = 0

  while True:
    checks += 1
    try:
      st = ga6_core.check_status()
      active = bool(st.get("active"))
      q2_score = st.get("q2_score", 0)
      saved_total = st.get("saved_total")
      saved_max = st.get("saved_max")
      deadline = st.get("deadline_ist") or ""

      if q2_score == 1 and saved_total == 2:
        print(f"[{st['checked_at_ist']}] Already solved and saved ({saved_total}/{saved_max}).")
        _set_output("action", "none")
        _set_output("deadline_ist", str(deadline))
        return 0

      if q2_score == 1 and saved_total != 2:
        print(
            f"[{st['checked_at_ist']}] Q2 already scored 1 (saved={saved_total}/{saved_max}); "
            "triggering save_only."
        )
        _set_output("action", "save_only")
        _set_output("deadline_ist", str(deadline))
        return 0

      if active:
        print(f"[{st['checked_at_ist']}] CHART OPEN! Deadline: {deadline}")
        _set_output("action", "solve")
        _set_output("deadline_ist", str(deadline))
        return 0

      print(
          f"[{st['checked_at_ist']}] Check #{checks}: closed "
          f"(q2_score={q2_score}, saved={saved_total}/{saved_max}, history={st.get('history_count')}).",
          flush=True,
      )
    except urllib.error.HTTPError as exc:
      print(f"Check #{checks}: transient HTTP {exc.code} ({exc.reason})", flush=True)
    except Exception as exc:  # noqa: BLE001
      print(f"Check #{checks}: transient {type(exc).__name__}", flush=True)

    elapsed = time.monotonic() - start
    if args.once or elapsed + poll_interval > max_duration:
      print(f"Window finished after {checks} check(s); no open chart.", flush=True)
      _set_output("action", "none")
      _set_output("deadline_ist", "")
      return 0

    time.sleep(poll_interval)


if __name__ == "__main__":
  raise SystemExit(main())
