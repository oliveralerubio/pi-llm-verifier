"""Unit tests for CLI plumbing: call_cli retries, timeouts, missing binaries,
audit redaction — all with monkeypatched subprocess (no real CLIs)."""

from __future__ import annotations

import json
import subprocess

import pytest

from conftest import load_runner_module

m = load_runner_module()


def _auditor(tmp_path):
    return m.Auditor(str(tmp_path))


def test_call_cli_parses_json_output(tmp_path, monkeypatch):
    calls = []

    def fake_run(argv, **kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout='{"ok": true}', stderr="")

    monkeypatch.setattr(m.subprocess, "run", fake_run)
    payload, record = m.call_cli(
        "glm", "scorecards", "glm-bin --flag", "PROMPT", 60, 2, _auditor(tmp_path), {}
    )
    assert payload == {"ok": True}
    assert record.ok and record.attempts == 1 and record.returncode == 0
    # prompt appended as final argv element
    assert calls[0][-1] == "PROMPT"


def test_call_cli_retries_after_garbage_then_succeeds(tmp_path, monkeypatch):
    outputs = ["not json", '```json\n{"ok": 1}\n```']

    def fake_run(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 0, stdout=outputs.pop(0), stderr="")

    monkeypatch.setattr(m.subprocess, "run", fake_run)
    payload, record = m.call_cli(
        "agy", "scorecards", "agy-bin", "PROMPT", 60, 2, _auditor(tmp_path), {}
    )
    assert payload == {"ok": 1}
    assert record.attempts == 2 and record.ok


def test_call_cli_retries_on_nonzero_exit(tmp_path, monkeypatch):
    codes = [1, 0]

    def fake_run(argv, **kwargs):
        code = codes.pop(0)
        return subprocess.CompletedProcess(argv, code, stdout="{}", stderr="boom")

    monkeypatch.setattr(m.subprocess, "run", fake_run)
    payload, record = m.call_cli(
        "agy", "pivot-x", "agy-bin", "PROMPT", 60, 2, _auditor(tmp_path), {}
    )
    assert payload == {} and record.attempts == 2
    assert record.stderr_excerpt == "boom"


def test_call_cli_timeout_raises_after_attempts(tmp_path, monkeypatch):
    def fake_run(argv, **kwargs):
        raise subprocess.TimeoutExpired(cmd=argv[0], timeout=kwargs.get("timeout"))

    monkeypatch.setattr(m.subprocess, "run", fake_run)
    with pytest.raises(m.CallFailure) as excinfo:
        m.call_cli("luna", "arbiter", "luna-bin", "PROMPT", 30, 2, _auditor(tmp_path), {})
    assert "failed after 2 attempt" in excinfo.value.detail
    assert excinfo.value.record.timed_out


def test_call_cli_missing_binary_never_retries(tmp_path, monkeypatch):
    attempts = []

    def fake_run(argv, **kwargs):
        attempts.append(argv)
        raise FileNotFoundError("no such binary")

    monkeypatch.setattr(m.subprocess, "run", fake_run)
    with pytest.raises(m.CallFailure) as excinfo:
        m.call_cli("glm", "scorecards", "definitely-missing-bin", "P", 30, 3, _auditor(tmp_path), {})
    # no fallback, no retry: a missing verifier binary is an immediate blocker
    assert len(attempts) == 1
    assert "no fallback is permitted" in excinfo.value.detail


def test_call_cli_persists_timeout_after_later_success(tmp_path, monkeypatch):
    """timed_out flag must reflect only the final attempt."""
    state = {"timed_out_once": False}

    def fake_run(argv, **kwargs):
        if not state["timed_out_once"]:
            state["timed_out_once"] = True
            raise subprocess.TimeoutExpired(cmd=argv[0], timeout=1)
        return subprocess.CompletedProcess(argv, 0, stdout='{"a": 1}', stderr="")

    monkeypatch.setattr(m.subprocess, "run", fake_run)
    _, record = m.call_cli("glm", "scorecards", "glm-bin", "P", 5, 2, _auditor(tmp_path), {})
    assert record.ok and record.timed_out is False


def test_auditor_redacts_prompts_and_outputs(tmp_path):
    auditor = _auditor(tmp_path)
    redacted_openai = "«redacted:" + "s" + "k-" + "AbCdef1234567890123456»"
    github_token = "g" + "hp_" + "A1" * 20
    auditor.record("glm", "scorecards", "prompt with " + redacted_openai, "out with " + github_token)
    files = sorted(p.name for p in tmp_path.iterdir())
    assert files == ["01-glm-scorecards.prompt.txt", "01-glm-scorecards.raw.txt"]
    prompt_text = (tmp_path / "01-glm-scorecards.prompt.txt").read_text()
    raw_text = (tmp_path / "01-glm-scorecards.raw.txt").read_text()
    assert redacted_openai not in prompt_text
    assert github_token[:3] not in raw_text
    assert m._REDACTED in prompt_text and m._REDACTED in raw_text


def test_report_redaction_and_truncation():
    report = {
        "mode": m.MODE,
        "status": "BLOCKED",
        "evidence": {"glm": {"available": False}, "agy": {"available": False}},
        "usage": {"cli_calls": []},
        "notes": [],
        "candidates": ["x" * 5000],
    }
    out, count = m.redact_value(report)
    assert count == 0
    assert m._clip("short", 10) == "short"
    assert m._clip("x" * 20, 10).endswith("…[truncated]")


def test_prompt_templates_are_bounded_and_labeled():
    from conftest import make_input

    payload = m.parse_input(make_input(), 6, 24_000)
    cards = {
        c.id: m.Scorecard(
            candidate_id=c.id,
            task_alignment=5,
            evidence_quality=5,
            risk_level=5,
            verdict="acceptable",
            evidence=["cited fact"],
            risks=[],
        )
        for c in payload.candidates
    }
    sc = m.scorecard_prompt(payload, "GLM test stance", "rules")
    pv = m.pivot_prompt(payload, payload.candidates[0], cards, "GLM test stance")
    assert "STAGE: scorecards" in sc and "pi-discrete-judge" in sc
    assert "STAGE: pivot" in pv
    assert "logprobs are NOT used" in sc
    # arbiter prompt requires summaries; build minimal ones
    summaries = {
        "glm": {"top": ["cand-a"], "ranking": ["cand-a"], "tournament_points": {}, "scorecards": {}, "comparisons": []},
        "agy": {"top": ["cand-a"], "ranking": ["cand-a"], "tournament_points": {}, "scorecards": {}, "comparisons": []},
    }
    ap = m.arbiter_prompt(payload, summaries, ["cand-a"], False)
    assert "STAGE: arbiter" in ap and "MUST be one of the finalists" in ap
