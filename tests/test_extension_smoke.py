"""Pytest wrapper for the offline Node smoke of the Pi extension.

Runs tests/smoke_extension.mjs through Node's TypeScript type stripping
(no packages, no network; verifier CLIs are the deterministic fakes).
Skipped when node or type stripping is unavailable.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SMOKE = ROOT / "tests" / "smoke_extension.mjs"

pytestmark = pytest.mark.skipif(
    shutil.which("node") is None, reason="node is not available for the TS smoke"
)


def test_extension_smoke():
    proc = subprocess.run(
        ["node", "--experimental-strip-types", str(SMOKE)],
        capture_output=True,
        text=True,
        timeout=300,
        cwd=str(ROOT),
    )
    if proc.returncode != 0:
        print(proc.stdout, file=sys.stderr)
        print(proc.stderr, file=sys.stderr)
    assert proc.returncode == 0, "extension smoke failed"
    assert "SMOKE OK" in proc.stdout
