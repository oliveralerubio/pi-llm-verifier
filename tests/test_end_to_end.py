"""End-to-end runner tests against the deterministic fake verifier CLIs.

Every verifier route is replaced via PI_VERIFIER_{GLM,AGY,LUNA}_CMD; no test
in this file performs a real API or model call.
"""

from __future__ import annotations

import json

import pytest

from conftest import EXIT_BLOCKED, EXIT_SELECTED, calls_made, make_input, run_runner


def test_selected_when_verifiers_and_arbiter_agree(tmp_path):
    code, report, stderr = run_runner(tmp_path, scenario="agree")
    assert code == EXIT_SELECTED
    assert report["status"] == "SELECTED"
    assert report["winner"] == "cand-a"
    assert report["block_reason"] is None
    assert report["mode"] == "pi-discrete-judge"
    assert report["logprob_parity"] is False
    assert report["evidence"]["glm"]["available"] is True
    assert report["evidence"]["agy"]["available"] is True
    assert report["evidence"]["glm"]["tournament"]["top"] == ["cand-a"]
    assert report["evidence"]["agy"]["tournament"]["top"] == ["cand-a"]
    assert report["arbiter"]["decision"] == "confirm"
    assert report["arbiter"]["confidence"] == 3
    assert report["arbiter"]["conditions"] == ["keep the deterministic tests green"]
    # call plan: 2 verifiers * (1 scorecard + 3 pivots) + 1 arbiter = 9 calls
    stages = [call["role"] + ":" + call["stage"] for call in report["usage"]["cli_calls"]]
    assert stages.count("glm:scorecards") == 1
    assert stages.count("agy:scorecards") == 1
    assert stages.count("luna:arbiter") == 1
    assert stderr == ""
    # both independent passes happened, in order, before arbitration
    made = calls_made(tmp_path)
    assert made[0].startswith("glm:")
    assert any(call.startswith("agy:") for call in made)
    assert made[-1] == "luna:arbiter"


def test_selected_with_divergent_verifier_tops_confirmed_by_arbiter(tmp_path):
    code, report, _ = run_runner(tmp_path, scenario="diverge_then_confirm")
    assert code == EXIT_SELECTED
    assert report["winner"] == "cand-a"
    assert report["evidence"]["glm"]["tournament"]["top"] == ["cand-a"]
    assert report["evidence"]["agy"]["tournament"]["top"] == ["cand-b"]
    assert report["arbiter"]["verifier_tops_diverged"] is True
    assert report["arbiter"]["finalists"] == ["cand-a", "cand-b"]


def test_blocked_when_agy_output_is_not_json(tmp_path):
    code, report, _ = run_runner(tmp_path, scenario="agy_invalid_scorecard")
    assert code == EXIT_BLOCKED
    assert report["status"] == "BLOCKED"
    assert report["block_reason"] == "missing_verifier_evidence"
    assert report["winner"] is None
    assert report["evidence"]["agy"]["available"] is False
    # Luna must never run without BOTH verifier passes
    assert calls_made(tmp_path).count("luna:arbiter") == 0
    assert report["arbiter"] is None


def test_blocked_when_verifier_schema_violated(tmp_path):
    code, report, _ = run_runner(tmp_path, scenario="glm_partial_schema")
    assert code == EXIT_BLOCKED
    assert report["block_reason"] == "missing_verifier_evidence"
    detail = [n for n in report["notes"] if "scorecard output invalid" in n]
    assert detail and "expected 3 entries, got 2" in detail[0]
    assert calls_made(tmp_path).count("luna:arbiter") == 0


def test_retry_recovers_from_one_bad_agy_response(tmp_path):
    code, report, _ = run_runner(tmp_path, scenario="agy_flaky_once", flaky_file=True)
    assert code == EXIT_SELECTED
    assert report["winner"] == "cand-a"
    agy_call = [
        call
        for call in report["usage"]["cli_calls"]
        if call["role"] == "agy" and call["stage"] == "scorecards"
    ][0]
    assert agy_call["attempts"] == 2 and agy_call["ok"] is True


def test_blocked_when_arbiter_disagrees(tmp_path):
    code, report, _ = run_runner(tmp_path, scenario="luna_disagree")
    assert code == EXIT_BLOCKED
    assert report["block_reason"] == "material_disagreement"
    assert report["arbiter"]["decision"] == "disagree"
    assert report["winner"] is None


def test_blocked_when_arbiter_picks_non_finalist(tmp_path):
    code, report, _ = run_runner(tmp_path, scenario="luna_overreach")
    assert code == EXIT_BLOCKED
    assert report["block_reason"] == "material_disagreement"
    # finalist guard: arbiter's cand-c was ranked top by neither verifier
    assert report["arbiter"]["winner_id"] == "cand-c"
    assert report["arbiter"]["finalists"] == ["cand-a"]
    assert report["winner"] is None


def test_blocked_when_arbiter_confidence_too_low(tmp_path):
    code, report, _ = run_runner(tmp_path, scenario="luna_low_confidence")
    assert code == EXIT_BLOCKED
    assert report["block_reason"] == "insufficient_arbiter_confidence"
    assert report["arbiter"]["confidence"] == 1


def test_missing_verifier_binary_blocks_without_fallback(tmp_path):
    code, report, _ = run_runner(
        tmp_path,
        scenario="agree",
        env_extra={"PI_VERIFIER_AGY_CMD": "/nonexistent/agy-binary --print"},
    )
    assert code == EXIT_BLOCKED
    assert report["block_reason"] == "missing_verifier_evidence"
    assert calls_made(tmp_path).count("luna:arbiter") == 0
    agy_call = [
        call for call in report["usage"]["cli_calls"] if call["role"] == "agy"
    ][0]
    assert agy_call["argv0"] == "/nonexistent/agy-binary"


def test_secret_in_input_blocks_before_any_cli_call(tmp_path):
    payload = make_input()
    payload["candidates"][1]["trajectory"] += (
        " config: api_key = \"supersecretvalue1\""
    )
    code, report, _ = run_runner(tmp_path, payload, scenario="agree")
    assert code == EXIT_BLOCKED
    assert report["block_reason"] == "secret_detected"
    assert report["usage"]["cli_calls"] == []
    assert calls_made(tmp_path) == []
    assert "supersecretvalue1" not in json.dumps(report)


def test_secret_in_verifier_output_is_redacted_from_report(tmp_path):
    code, report, _ = run_runner(tmp_path, scenario="secret_leak_in_response")
    assert code == EXIT_SELECTED
    dumped = json.dumps(report)
    assert "sk-TESTTESTTESTTESTTEST" not in dumped
    assert "[REDACTED]" in dumped
    assert any("redacted" in note for note in report["notes"])


def test_check_input_mode_validates_without_cli_calls(tmp_path):
    code, report, _ = run_runner(
        tmp_path, make_input(), extra_flags=["--check-input"]
    )
    assert code == EXIT_SELECTED
    assert report["status"] == "INPUT_OK"
    assert report["usage"]["cli_calls"] == []
    assert calls_made(tmp_path) == []


def test_check_input_mode_rejects_bad_payload(tmp_path):
    code, report, _ = run_runner(
        tmp_path,
        raw_text='{"task": "t", "candidates": []}',
        extra_flags=["--check-input"],
    )
    assert code == EXIT_BLOCKED
    assert report["block_reason"] == "input_invalid"
    assert calls_made(tmp_path) == []


def test_malformed_input_json_is_machine_readable_block(tmp_path):
    code, report, _ = run_runner(tmp_path, raw_text="{not json", scenario="agree")
    assert code == EXIT_BLOCKED
    assert report["status"] == "BLOCKED"
    assert report["block_reason"] == "input_invalid"


def test_candidate_count_bound_enforced(tmp_path):
    code, report, _ = run_runner(
        tmp_path, make_input(), extra_flags=["--max-candidates", "2"]
    )
    assert code == EXIT_BLOCKED
    assert report["block_reason"] == "input_invalid"
    assert calls_made(tmp_path) == []


def test_prompt_bound_blocks_rather_than_truncating(tmp_path):
    code, report, _ = run_runner(
        tmp_path,
        make_input(),
        extra_flags=["--max-prompt-chars", "1000"],
    )
    assert code == EXIT_BLOCKED
    assert report["block_reason"] == "input_out_of_bounds"
    # GLM scorecard prompt tripped the bound before any verifier call completed
    assert calls_made(tmp_path).count("luna:arbiter") == 0


def test_audit_dir_receives_redacted_call_files(tmp_path):
    audit = tmp_path / "audit"
    code, report, _ = run_runner(
        tmp_path, scenario="agree", extra_flags=["--audit-dir", str(audit)]
    )
    assert code == EXIT_SELECTED
    files = sorted(p.name for p in audit.iterdir())
    assert any(".prompt.txt" in name for name in files)
    assert any(".raw.txt" in name for name in files)
    joined = "".join((audit / name).read_text() for name in files)
    assert "sk-" not in joined
    # mode and stage tags survive for auditability
    assert "STAGE: scorecards" in joined
    assert "pi-discrete-judge" in joined


def test_stdin_input_path(tmp_path):
    import os
    import subprocess
    import sys
    from pathlib import Path

    from conftest import FAKE_CLI, RUNNER

    env = os.environ.copy()
    for role in ("glm", "agy", "luna"):
        env[f"PI_VERIFIER_{role.upper()}_CMD"] = f"{sys.executable} {FAKE_CLI} --role {role}"
    env["FAKE_SCENARIO"] = "agree"
    env["FAKE_TOUCH"] = str(tmp_path / "calls.txt")
    proc = subprocess.run(
        [sys.executable, str(RUNNER), "--input", "-", "--attempts", "1"],
        input=json.dumps(make_input()),
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
        cwd=str(Path(__file__).resolve().parents[1]),
    )
    assert proc.returncode == EXIT_SELECTED
    assert json.loads(proc.stdout)["status"] == "SELECTED"


def test_report_never_contains_prompt_text_or_secrets(tmp_path):
    code, report, _ = run_runner(tmp_path, scenario="agree")
    assert code == EXIT_SELECTED
    dumped = json.dumps(report)
    # trajectories and prompts must not be echoed into the report
    assert "Replaced the sleep-based wait" not in dumped
    for forbidden in ("api_key", "password", "bearer "):
        assert forbidden not in dumped
