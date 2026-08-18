"""Shared helpers for pi-llm-verifier tests.

All tests are deterministic and offline: verifier CLIs are replaced by
tests/fixtures/fake_cli.py through PI_VERIFIER_{GLM,AGY,LUNA}_CMD overrides.
No real API or model call is ever made from this suite.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
RUNNER = ROOT / "bin" / "pi-llm-verifier.py"
FAKE_CLI = Path(__file__).resolve().parent / "fixtures" / "fake_cli.py"

EXIT_SELECTED = 0
EXIT_RUNNER_ERROR = 1
EXIT_BLOCKED = 3


def load_runner_module():
    """Import bin/pi-llm-verifier.py as a module for unit tests."""
    import sys as _sys

    if "pi_llm_verifier" in _sys.modules:
        return _sys.modules["pi_llm_verifier"]
    spec = importlib.util.spec_from_file_location("pi_llm_verifier", RUNNER)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    _sys.modules["pi_llm_verifier"] = module
    spec.loader.exec_module(module)
    return module


def make_input(
    task: str = "Fix the flaky login test without weakening assertions.",
    candidates: list[str] | None = None,
    criteria: list[str] | None = None,
) -> dict[str, Any]:
    """Build a valid input payload; candidates defaults to three ids."""
    ids = candidates if candidates is not None else ["cand-a", "cand-b", "cand-c"]
    return {
        "task": task,
        "criteria": criteria
        if criteria is not None
        else ["tests pass deterministically", "no assertion weakened"],
        "candidates": [
            {
                "id": cid,
                "label": f"Candidate {cid}",
                "trajectory": (
                    f"[{cid}] Replaced the sleep-based wait with an explicit "
                    "condition poll; ran python3 -m pytest -q tests/login: "
                    "8 passed; verified no assertion changes via git diff."
                ),
            }
            for cid in ids
        ],
    }


def run_runner(
    tmp_path: Path,
    payload: dict[str, Any] | None = None,
    *,
    scenario: str = "agree",
    extra_flags: list[str] | None = None,
    raw_text: str | None = None,
    flaky_file: bool = False,
    env_extra: dict[str, str] | None = None,
) -> tuple[int, dict[str, Any], str]:
    """Run the runner end-to-end against the fake CLIs. Returns (code, report, stderr)."""
    env = os.environ.copy()
    for role in ("glm", "agy", "luna"):
        env[f"PI_VERIFIER_{role.upper()}_CMD"] = (
            f"{sys.executable} {FAKE_CLI} --role {role}"
        )
    env["FAKE_SCENARIO"] = scenario
    env["FAKE_TOUCH"] = str(tmp_path / "calls.txt")
    if flaky_file:
        env["FAKE_FLAKY_FILE"] = str(tmp_path / "flaky.marker")
    if env_extra:
        env.update(env_extra)

    if raw_text is not None:
        input_path = tmp_path / "input.json"
        input_path.write_text(raw_text, encoding="utf-8")
    else:
        input_path = tmp_path / "input.json"
        input_path.write_text(json.dumps(payload or make_input()), encoding="utf-8")

    argv = [sys.executable, str(RUNNER), "--input", str(input_path)]
    argv.extend(["--attempts", "2"])
    argv.extend(extra_flags or [])
    proc = subprocess.run(
        argv,
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
        cwd=str(ROOT),
    )
    report = json.loads(proc.stdout)
    return proc.returncode, report, proc.stderr


def calls_made(tmp_path: Path) -> list[str]:
    touch = tmp_path / "calls.txt"
    if not touch.exists():
        return []
    return [
        line
        for line in touch.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
