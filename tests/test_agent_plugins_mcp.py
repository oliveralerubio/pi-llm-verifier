"""Deterministic Agent Plugins/MCP contract tests; no provider/network calls."""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import select
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
MCP = ROOT / "bin" / "pi-llm-verifier-mcp.py"
RUNNER = ROOT / "bin" / "pi-llm-verifier.py"
VALIDATOR = ROOT / "bin" / "validate_plugin_package.py"


def load_validator():
    spec = importlib.util.spec_from_file_location("package_validator_for_test", VALIDATOR)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


v = load_validator()


def _clean_env() -> dict[str, str]:
    env = os.environ.copy()
    for key in (
        "PI_LLM_VERIFIER_BIN",
        "PI_LLM_VERIFIER_PYTHON",
        "PI_LLM_VERIFIER_MCP_DEBUG",
        "PI_LLM_VERIFIER_MCP_TIMEOUT",
        "PI_VERIFIER_LLM_ENDPOINT",
        "PI_VERIFIER_LLM_API_KEY",
        "PI_VERIFIER_LLM_MODEL",
        "PI_VERIFIER_LLM_HEADERS",
        "PI_VERIFIER_GLM_CMD",
        "PI_VERIFIER_AGY_CMD",
        "PI_VERIFIER_LUNA_CMD",
        "OPENAI_BASE_URL",
        "OPENAI_API_KEY",
    ):
        env.pop(key, None)
    return env


def _start_mcp(extra_env: dict[str, str] | None = None):
    env = _clean_env()
    if extra_env:
        env.update(extra_env)
    return subprocess.Popen(
        [sys.executable, str(MCP)],
        cwd=str(ROOT),
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def _send(proc: subprocess.Popen, message: dict) -> None:
    assert proc.stdin is not None
    proc.stdin.write(json.dumps(message, separators=(",", ":")) + "\n")
    proc.stdin.flush()


def _read(proc: subprocess.Popen, timeout: float = 10.0) -> dict:
    assert proc.stdout is not None
    ready, _, _ = select.select([proc.stdout], [], [], timeout)
    assert ready, "MCP server did not produce a response"
    line = proc.stdout.readline()
    assert line
    value = json.loads(line)
    assert value.get("jsonrpc") == "2.0"
    return value


def _close(proc: subprocess.Popen) -> tuple[str, str]:
    if proc.stdin:
        proc.stdin.close()
    try:
        proc.wait(timeout=15)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)
    stdout = proc.stdout.read() if proc.stdout else ""
    stderr = proc.stderr.read() if proc.stderr else ""
    return stdout, stderr


def _initialize(proc: subprocess.Popen) -> dict:
    _send(
        proc,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}},
        },
    )
    response = _read(proc)
    assert response["id"] == 1 and "result" in response
    _send(proc, {"jsonrpc": "2.0", "method": "notifications/initialized"})
    return response


def _candidate_args(mode: str = "pi-discrete-judge") -> dict:
    return {
        "mode": mode,
        "task": "choose the recorded test result",
        "criteria": ["observed test output is present"],
        "candidates": [
            {"id": "a", "trajectory": "ran tests: 1 passed"},
            {"id": "b", "trajectory": "ran tests: 0 passed"},
        ],
    }


def test_package_manifests_have_canonical_fields_and_no_secret_shapes():
    plugin = json.loads((ROOT / "plugin.json").read_text())
    mcp = json.loads((ROOT / "mcp.json").read_text())
    assert plugin["$schema"] == v.PLUGIN_SCHEMA
    assert plugin["name"] == "pi-llm-verifier"
    assert plugin["version"] and plugin["description"]
    assert plugin["author"]["name"]
    assert plugin["license"] == "MIT"
    assert plugin["repository"].startswith("https://")
    assert mcp["$schema"] == v.MCP_SCHEMA
    assert v.validate(ROOT) == []
    package_text = "\n".join((ROOT / name).read_text() for name in ("plugin.json", "mcp.json"))
    assert not v.find_secrets(package_text)


def _copy_minimal_package(tmp_path: Path) -> Path:
    package = tmp_path / "package"
    (package / "bin").mkdir(parents=True)
    (package / "skills" / "pi-llm-verifier").mkdir(parents=True)
    shutil.copy2(ROOT / "plugin.json", package / "plugin.json")
    shutil.copy2(ROOT / "mcp.json", package / "mcp.json")
    shutil.copy2(ROOT / "skills" / "pi-llm-verifier" / "SKILL.md", package / "skills" / "pi-llm-verifier" / "SKILL.md")
    server = package / "bin" / "server.py"
    server.write_text("#!/usr/bin/env python3\n", encoding="utf-8")
    server.chmod(0o755)
    return package


def test_mcp_manifest_shape_and_path_containment_rejection(tmp_path):
    package = _copy_minimal_package(tmp_path)
    mcp_path = package / "mcp.json"
    data = json.loads(mcp_path.read_text())
    server = data["mcpServers"]["pi-llm-verifier"]
    server["command"] = "./bin/server.py"
    server["cwd"] = "${PLUGIN_ROOT}"
    mcp_path.write_text(json.dumps(data), encoding="utf-8")
    assert v.validate(package) == []

    data["mcpServers"]["pi-llm-verifier"]["command"] = "./../escape.py"
    mcp_path.write_text(json.dumps(data), encoding="utf-8")
    assert any("escapes PLUGIN_ROOT" in item for item in v.validate(package))

    data["mcpServers"]["pi-llm-verifier"]["command"] = "./bin/server.py"
    data["mcpServers"]["pi-llm-verifier"]["cwd"] = "./../"
    mcp_path.write_text(json.dumps(data), encoding="utf-8")
    assert any("escapes PLUGIN_ROOT" in item for item in v.validate(package))


def test_portable_skill_frontmatter_and_exact_contract_markers():
    text = (ROOT / "skills" / "pi-llm-verifier" / "SKILL.md").read_text()
    assert text.startswith("---\n")
    frontmatter = text.split("---", 2)[1]
    assert "name: pi-llm-verifier" in frontmatter
    for forbidden in ("model:", "thinking:", "systemPromptMode:", "inheritProjectContext:"):
        assert forbidden not in frontmatter
    for marker in ("SELECTED", "OK", "INPUT_OK", "BLOCKED", "pi-discrete-judge", "llm-verifier", "read-only", "true token-level logprob"):
        assert marker in text


def test_real_mcp_initialize_list_unknown_tool_and_fail_closed_call():
    proc = _start_mcp()
    try:
        _initialize(proc)
        _send(proc, {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        listed = _read(proc)
        assert listed["id"] == 2
        assert {tool["name"] for tool in listed["result"]["tools"]} == {"pi_verify_candidates", "pi_compare_candidates", "pi_track_progress"}

        _send(proc, {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "no_such_tool", "arguments": {}}})
        unknown = _read(proc)
        assert unknown["error"]["code"] == -32602

        args = _candidate_args("llm-verifier")
        _send(proc, {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "pi_verify_candidates", "arguments": args}})
        response = _read(proc)
        assert response["result"]["isError"] is False
        report = json.loads(response["result"]["content"][0]["text"])
        assert report["status"] == "BLOCKED"
        assert report["mode"] == "llm-verifier"
        assert report["block_reason"] == "llm_verifier_not_configured"
    finally:
        stdout, _ = _close(proc)
    assert stdout == ""


def test_mcp_malformed_oversized_and_invalid_args_fail_safely():
    proc = _start_mcp()
    try:
        _send(proc, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        assert _read(proc)["id"] == 1
        _send(proc, {"jsonrpc": "2.0", "method": "notifications/initialized"})
        assert proc.stdin is not None
        proc.stdin.write("{not-json}\n")
        proc.stdin.flush()
        assert _read(proc)["error"]["code"] == -32700
        proc.stdin.write("x" * (4_000_001) + "\n")
        proc.stdin.flush()
        assert _read(proc)["error"]["code"] == -32001
        _send(proc, {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "pi_verify_candidates", "arguments": {"task": ""}}})
        invalid = _read(proc)
        assert invalid["error"]["code"] == -32602
    finally:
        stdout, _ = _close(proc)
    assert stdout == ""


def test_llm_verifier_missing_endpoint_never_calls_discrete_routes(tmp_path):
    marker = tmp_path / "discrete-called"
    fake = tmp_path / "fake-route.py"
    fake.write_text(
        "#!/usr/bin/env python3\n"
        "from pathlib import Path\n"
        f"Path({str(marker)!r}).write_text('called')\n",
        encoding="utf-8",
    )
    fake.chmod(0o755)
    route = f"{sys.executable} {fake}"
    proc = _start_mcp({"PI_VERIFIER_GLM_CMD": route, "PI_VERIFIER_AGY_CMD": route, "PI_VERIFIER_LUNA_CMD": route})
    try:
        _initialize(proc)
        _send(proc, {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "pi_verify_candidates", "arguments": _candidate_args("llm-verifier")}})
        response = _read(proc)
        report = json.loads(response["result"]["content"][0]["text"])
        assert report["status"] == "BLOCKED"
        assert report["mode"] == "llm-verifier"
    finally:
        _close(proc)
    assert not marker.exists(), "llm-verifier must not invoke discrete routes"


def test_mcp_blocks_success_without_explicit_logprob_evidence(tmp_path):
    fake_runner = tmp_path / "fake_runner.py"
    fake_runner.write_text(
        "#!/usr/bin/env python3\n"
        "import json\n"
        "print(json.dumps({'status': 'OK', 'mode': 'llm-verifier', 'rewards': {'candidate_A': 0.5, 'candidate_B': 0.5}}))\n",
        encoding="utf-8",
    )
    fake_runner.chmod(0o755)
    proc = _start_mcp({"PI_LLM_VERIFIER_BIN": str(fake_runner)})
    try:
        _initialize(proc)
        args = {"mode": "llm-verifier", "task": "compare", "criteria": ["c"], "candidate_a": {"id": "a", "trajectory": "a"}, "candidate_b": {"id": "b", "trajectory": "b"}}
        _send(proc, {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "pi_compare_candidates", "arguments": args}})
        response = _read(proc)
        report = json.loads(response["result"]["content"][0]["text"])
        assert report["status"] == "BLOCKED"
        assert report["mode"] == "llm-verifier"
        assert report["block_reason"] == "missing_logprob_evidence"
    finally:
        _close(proc)


def test_native_and_mcp_check_input_contract_equivalence(tmp_path):
    payload = _candidate_args()
    input_path = tmp_path / "input.json"
    input_path.write_text(json.dumps({k: v for k, v in payload.items() if k != "mode"}), encoding="utf-8")
    native = subprocess.run(
        [sys.executable, str(RUNNER), "--input", str(input_path), "--check-input"],
        cwd=str(ROOT),
        env=_clean_env(),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    native_report = json.loads(native.stdout)
    assert native_report["status"] == "INPUT_OK"

    proc = _start_mcp()
    try:
        _initialize(proc)
        mcp_args = {**payload, "options": {"checkInput": True}}
        _send(proc, {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "pi_verify_candidates", "arguments": mcp_args}})
        response = _read(proc)
        mcp_report = json.loads(response["result"]["content"][0]["text"])
    finally:
        _close(proc)
    assert mcp_report["status"] == native_report["status"] == "INPUT_OK"
    assert mcp_report["mode"] == native_report["mode"] == "pi-discrete-judge"
    assert mcp_report["winner"] == native_report["winner"] is None
    assert set(("status", "mode", "winner", "block_reason")) <= set(mcp_report)
