"""Packaging contract for the official Pi package catalog."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
REQUIRED_TARBALL_PATHS = {
    "package.json",
    "README.md",
    "LICENSE",
    "extensions/llm-as-a-verifier.ts",
    "skills/pi-llm-verifier/SKILL.md",
    "bin/pi-llm-verifier.py",
    "bin/pi_llm_verifier_full.py",
}


def _manifest() -> dict:
    return json.loads((ROOT / "package.json").read_text(encoding="utf-8"))


def test_pi_manifest_declares_installable_extension_and_skill():
    manifest = _manifest()

    assert manifest["name"] == "pi-llm-verifier"
    assert manifest["version"]
    assert manifest["repository"]["url"].startswith("git+https://")
    assert "pi-package" in manifest["keywords"]
    assert manifest["pi"]["extensions"] == ["./extensions/llm-as-a-verifier.ts"]
    assert manifest["pi"]["skills"] == ["./skills"]
    assert manifest["peerDependencies"]["@earendil-works/pi-coding-agent"] == "*"

    for relative in (
        "extensions/llm-as-a-verifier.ts",
        "skills/pi-llm-verifier/SKILL.md",
        "bin/pi-llm-verifier.py",
        "bin/pi_llm_verifier_full.py",
    ):
        assert (ROOT / relative).is_file(), relative


def test_npm_pack_contains_runtime_and_excludes_private_or_test_state():
    result = subprocess.run(
        ["npm", "pack", "--dry-run", "--json"],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    records = json.loads(result.stdout)
    assert len(records) == 1
    paths = {entry["path"] for entry in records[0]["files"]}

    assert REQUIRED_TARBALL_PATHS <= paths
    assert not any(path.startswith((".git/", ".pi-subagents/", "tests/")) for path in paths)
    assert not any(
        "__pycache__/" in path or path.endswith((".pyc", ".sqlite3", ".db", ".log"))
        for path in paths
    )
