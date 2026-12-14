#!/usr/bin/env python3
"""Validate, commit, push, and verify GA6 night-chart deliverables to GitHub."""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

REQUIRED_FILES = ("report.json", "README.md", "extract.txt")
DEFAULT_STAGING = "staging"
DEFAULT_BRANCH = "report"


def default_repo_url() -> str:
  gh_repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
  if gh_repo:
    return f"https://github.com/{gh_repo}"
  return "https://github.com/AadityaChaturvedy/ga6-night-chart"


LEAK_PATTERNS = (
    ("student domain", re.compile(r"ds\.study\.iitm\.ac\.in", re.IGNORECASE)),
    ("quizSign parameter", re.compile(r"quizSign", re.IGNORECASE)),
    ("questionData query link", re.compile(r"questionData\?", re.IGNORECASE)),
    ("id_token parameter", re.compile(r"id_token", re.IGNORECASE)),
    ("Bearer token", re.compile(r"Bearer\s+\S+", re.IGNORECASE)),
    ("JWT token", re.compile(r"eyJ[A-Za-z0-9_-]{10,}")),
    ("Google API key", re.compile(r"AIza[0-9A-Za-z_-]{20,}")),
    ("GitHub token", re.compile(r"(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9_]{20,}")),
    ("email address", re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")),
)


def _redact(text: str, github_token: str | None = None) -> str:
  out = text
  for secret in (
      github_token or "",
      os.environ.get("GITHUB_TOKEN", ""),
      os.environ.get("GA6_QUIZ_SIGN", ""),
      os.environ.get("GA6_EMAIL", ""),
      os.environ.get("GEMINI_API_KEY", ""),
  ):
    if secret:
      out = out.replace(secret, "[REDACTED]")
  return out


def _run_git(
    args: list[str],
    cwd: Path | None = None,
    github_token: str | None = None,
) -> str:
  cmd = ["git"]
  if github_token and args and args[0] in ("ls-remote", "clone", "push", "fetch"):
    basic = base64.b64encode(f"x-access-token:{github_token}".encode("utf-8")).decode("ascii")
    cmd.extend(["-c", f"http.https://github.com/.extraheader=AUTHORIZATION: basic {basic}"])
  cmd.extend(args)

  env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
  if github_token:
    env["GIT_CONFIG_GLOBAL"] = "/dev/null"
    env["GIT_CONFIG_SYSTEM"] = "/dev/null"

  proc = subprocess.run(
      cmd,
      cwd=cwd,
      check=False,
      text=True,
      capture_output=True,
      env=env,
  )
  if proc.returncode != 0:
    msg = _redact(proc.stderr.strip() or proc.stdout.strip(), github_token)
    raise RuntimeError(f"git {' '.join(args)} failed: {msg}")
  return _redact(proc.stdout.strip(), github_token)


def _extract_owner_repo(repo_url: str) -> str:
  cleaned = repo_url.strip().rstrip("/")
  if cleaned.endswith(".git"):
    cleaned = cleaned[:-4]
  if cleaned.startswith("git@github.com:"):
    owner_repo = cleaned.split("git@github.com:", 1)[1]
  elif "github.com/" in cleaned:
    owner_repo = cleaned.split("github.com/", 1)[1]
  else:
    raise ValueError(f"Unsupported GitHub repo URL: {repo_url}")
  parts = [p for p in owner_repo.split("/") if p]
  if len(parts) != 2:
    raise ValueError(f"Expected owner/repo in URL, got: {repo_url}")
  return f"{parts[0]}/{parts[1]}"


def validate_staging(staging_dir: Path) -> tuple[dict, dict[str, str]]:
  """Validate required files, report.json schema/types, and absence of secrets."""
  if not staging_dir.is_dir():
    raise ValueError(f"Staging directory does not exist: {staging_dir}")

  env_secrets = {
      key: os.environ.get(key, "").strip()
      for key in ("GA6_EMAIL", "GA6_QUIZ_SIGN", "GEMINI_API_KEY", "GITHUB_TOKEN")
  }

  raw_texts: dict[str, str] = {}
  for name in REQUIRED_FILES:
    path = staging_dir / name
    if not path.is_file():
      raise ValueError(f"Missing required file: {path}")
    text = path.read_text(encoding="utf-8")
    if not text.strip():
      raise ValueError(f"Required file is empty: {path}")
    for label, pattern in LEAK_PATTERNS:
      if pattern.search(text):
        raise ValueError(f"Sensitive content ({label}) detected in {name}")
    for env_key, secret_val in env_secrets.items():
      if secret_val and secret_val in text:
        raise ValueError(f"Sensitive env secret ({env_key}) detected in {name}")
    raw_texts[name] = text

  try:
    data = json.loads(raw_texts["report.json"])
  except json.JSONDecodeError as exc:
    raise ValueError(f"Invalid JSON in report.json: {exc}") from exc

  if not isinstance(data, dict) or set(data.keys()) != {"assignment", "values"}:
    raise ValueError("report.json must be a JSON object with exact keys 'assignment' and 'values'")

  assignment = data["assignment"]
  if not isinstance(assignment, str) or not assignment.strip():
    raise ValueError("'assignment' must be a non-empty string")

  values = data["values"]
  if not isinstance(values, dict) or not values:
    raise ValueError("'values' must be a non-empty object")

  for k, v in values.items():
    if not isinstance(k, str) or not k.strip():
      raise ValueError(f"Invalid date key in values: {k!r}")
    if type(v) is not int:
      raise ValueError(f"Value for {k!r} must be an exact int, got {type(v).__name__}: {v!r}")

  return data, raw_texts


def _verify_public_raw(raw_url: str, expected_data: dict) -> None:
  last_err: Exception | None = None
  for attempt in range(5):
    try:
      req = urllib.request.Request(raw_url, headers={"Cache-Control": "no-cache"})
      with urllib.request.urlopen(req, timeout=15) as resp:
        body = resp.read().decode("utf-8")
      fetched = json.loads(body)
      if fetched != expected_data:
        raise RuntimeError(f"Public raw JSON mismatch at {raw_url}")
      return
    except urllib.error.HTTPError as exc:
      last_err = exc
      if exc.code == 404 and attempt < 4:
        time.sleep(1.5)
        continue
      raise RuntimeError(f"Public raw fetch failed ({exc.code}) at {raw_url}") from exc
    except Exception as exc:  # noqa: BLE001
      last_err = exc
      if attempt < 4:
        time.sleep(1.5)
        continue
      raise RuntimeError(f"Public raw verification failed for {raw_url}: {exc}") from exc
  raise RuntimeError(f"Public raw verification failed: {last_err}")


def publish(
    staging_dir: Path,
    repo_url: str | None = None,
    branch: str = DEFAULT_BRANCH,
    dry_run: bool = False,
) -> dict[str, object]:
  """Validate staging files, commit to clean branch in temp dir, and push."""
  repo_url = repo_url or default_repo_url()
  data, raw_texts = validate_staging(staging_dir)
  owner_repo = _extract_owner_repo(repo_url)
  github_token = os.environ.get("GITHUB_TOKEN", "").strip() or None

  with tempfile.TemporaryDirectory(prefix="ga6_publish_") as tmp:
    tmp_path = Path(tmp)
    repo_dir = tmp_path / "repo"

    remote_heads = _run_git(
        ["ls-remote", "--heads", repo_url, branch],
        cwd=tmp_path,
        github_token=github_token,
    )
    if remote_heads:
      _run_git(
          ["clone", "--depth=1", "--branch", branch, repo_url, str(repo_dir)],
          cwd=tmp_path,
          github_token=github_token,
      )
      _run_git(["rm", "-rf", "--ignore-unmatch", "."], cwd=repo_dir)
    else:
      repo_dir.mkdir(parents=True, exist_ok=True)
      _run_git(["init", "-b", branch], cwd=repo_dir)
      _run_git(["remote", "add", "origin", repo_url], cwd=repo_dir)

    _run_git(["config", "user.name", "github-actions[bot]"], cwd=repo_dir)
    _run_git(
        ["config", "user.email", "41898282+github-actions[bot]@users.noreply.github.com"],
        cwd=repo_dir,
    )

    (repo_dir / "report.json").write_text(
        json.dumps(data, indent=2, sort_keys=False) + "\n", encoding="utf-8"
    )
    (repo_dir / "README.md").write_text(raw_texts["README.md"], encoding="utf-8")
    (repo_dir / "extract.txt").write_text(raw_texts["extract.txt"], encoding="utf-8")

    _run_git(["add", *REQUIRED_FILES], cwd=repo_dir)
    staged_files = set(_run_git(["ls-files"], cwd=repo_dir).splitlines())
    if staged_files != set(REQUIRED_FILES):
      raise RuntimeError(f"Unexpected staged files: {sorted(staged_files)}")

    _run_git(
        ["commit", "-m", f"GA6 night chart report ({data['assignment']})"],
        cwd=repo_dir,
    )
    sha = _run_git(["rev-parse", "HEAD"], cwd=repo_dir)

    push_args = ["push"]
    if dry_run:
      push_args.append("--dry-run")
    push_args.extend(["origin", f"HEAD:refs/heads/{branch}"])
    _run_git(push_args, cwd=repo_dir, github_token=github_token)

  permalink = f"https://github.com/{owner_repo}/blob/{sha}/report.json"
  raw_url = f"https://raw.githubusercontent.com/{owner_repo}/{sha}/report.json"

  if not dry_run:
    _verify_public_raw(raw_url, data)

  return {
      "commit": sha,
      "permalink": permalink,
      "raw_url": raw_url,
      "verified_public": not dry_run,
  }


def _write_test_staging(
    root: Path,
    report_obj: object,
    readme_text: str = "# GA6 Night Chart\n",
    extract_text: str = "# Extraction steps\n",
) -> Path:
  root.mkdir(parents=True, exist_ok=True)
  (root / "report.json").write_text(json.dumps(report_obj), encoding="utf-8")
  (root / "README.md").write_text(readme_text, encoding="utf-8")
  (root / "extract.txt").write_text(extract_text, encoding="utf-8")
  return root


def _assert_raises_value_error(fn, label: str) -> None:
  try:
    fn()
  except ValueError:
    return
  raise AssertionError(f"Expected ValueError for: {label}")


def run_self_test(repo_url: str | None = None, branch: str = DEFAULT_BRANCH) -> None:
  repo_url = repo_url or default_repo_url()
  owner_repo = _extract_owner_repo(repo_url)
  with tempfile.TemporaryDirectory(prefix="ga6_selftest_") as tmp:
    base = Path(tmp)

    valid_dir = _write_test_staging(
        base / "valid",
        {"assignment": "TEST-ID", "values": {"D01": 12345, "D02": 67890}},
    )
    parsed, _ = validate_staging(valid_dir)
    assert parsed["assignment"] == "TEST-ID"

    for label, bad_payload in (
        ("float value", {"assignment": "TEST-ID", "values": {"D01": 123.45}}),
        ("bool value", {"assignment": "TEST-ID", "values": {"D01": True}}),
        ("string value", {"assignment": "TEST-ID", "values": {"D01": "123"}}),
        ("extra top key", {"assignment": "TEST-ID", "values": {"D01": 1}, "extra": 2}),
    ):
      bad_dir = _write_test_staging(base / label.replace(" ", "_"), bad_payload)
      _assert_raises_value_error(lambda d=bad_dir: validate_staging(d), label)

    leak_cases = (
        ("email in README", "Contact user@ds.study.iitm.ac.in", "ok"),
        ("quizSign in extract.txt", "# ok", "https://exam.sanand.workers.dev/?quizSign=abc"),
        ("questionData link", "# ok", "open /questionData?email=foo"),
    )
    for label, readme, extract in leak_cases:
      leak_dir = _write_test_staging(
          base / label.replace(" ", "_"),
          {"assignment": "TEST-ID", "values": {"D01": 100}},
          readme_text=readme,
          extract_text=extract,
      )
      _assert_raises_value_error(lambda d=leak_dir: validate_staging(d), label)

    result = publish(valid_dir, repo_url=repo_url, branch=branch, dry_run=True)
    sha = str(result["commit"])
    assert len(sha) == 40 and all(c in "0123456789abcdef" for c in sha)
    assert result["permalink"] == f"https://github.com/{owner_repo}/blob/{sha}/report.json"
    assert result["verified_public"] is False
    print(json.dumps(result))
    print("SELF_TEST_OK")


def main() -> int:
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("--staging-dir", default=DEFAULT_STAGING)
  parser.add_argument("--repo", default=None)
  parser.add_argument("--branch", default=DEFAULT_BRANCH)
  parser.add_argument("--dry-run", action="store_true")
  parser.add_argument("--self-test", action="store_true")
  args = parser.parse_args()

  if args.self_test:
    run_self_test(repo_url=args.repo, branch=args.branch)
    return 0

  result = publish(
      Path(args.staging_dir),
      repo_url=args.repo,
      branch=args.branch,
      dry_run=args.dry_run,
  )
  print(json.dumps(result))
  return 0


if __name__ == "__main__":
  raise SystemExit(main())
