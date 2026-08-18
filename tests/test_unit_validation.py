"""Unit tests: JSON extraction, strict schema validation, redaction, tally."""

from __future__ import annotations

import pytest

from conftest import load_runner_module, make_input

m = load_runner_module()


# --------------------------------------------------------------------------
# extract_json_object
# --------------------------------------------------------------------------


def test_extract_plain_object():
    assert m.extract_json_object('{"a": 1}') == {"a": 1}


def test_extract_fenced_json_with_prose():
    text = "Sure! Here you go:\n```json\n{\"verdicts\": []}\n```\nDone."
    assert m.extract_json_object(text) == {"verdicts": []}


def test_extract_prefers_first_valid_object():
    text = 'noise {"x": {"y": 1}} trailing {"z": 2}'
    assert m.extract_json_object(text) == {"x": {"y": 1}}


def test_extract_rejects_garbage():
    assert m.extract_json_object("no json here at all") is None
    assert m.extract_json_object("{broken") is None


def test_extract_rejects_nan_constant():
    assert m.extract_json_object('{"a": NaN}') is None


def test_extract_skips_unparseable_then_finds_valid():
    text = '{"a": unquoted} {"b": 2}'
    assert m.extract_json_object(text) == {"b": 2}


# --------------------------------------------------------------------------
# parse_input
# --------------------------------------------------------------------------


def test_parse_input_valid():
    payload = m.parse_input(make_input(), 6, 24_000)
    assert payload.ids() == ["cand-a", "cand-b", "cand-c"]
    assert payload.criteria == ["tests pass deterministically", "no assertion weakened"]


@pytest.mark.parametrize(
    "mutate,fragment",
    [
        (lambda p: p.update({"unexpected": 1}), "unknown keys"),
        (lambda p: p.update({"task": ""}), "task"),
        (lambda p: p.update({"candidates": p["candidates"][:1]}), "at least 2"),
        (lambda p: p["candidates"][0].update({"id": "cand-b"}), "duplicate"),
        (lambda p: p["candidates"][0].update({"id": "bad id!"}), "must match"),
        (lambda p: p["candidates"][0].update({"trajectory": "x" * 24_001}), "exceeds"),
        (lambda p: p["candidates"][0].update({"extra": True}), "unknown keys"),
        (lambda p: p.update({"criteria": ["c"] * 13}), "more than"),
        (lambda p: p.update({"task": "t" * 8_001}), "exceeds"),
    ],
)
def test_parse_input_rejects(mutate, fragment):
    raw = make_input()
    mutate(raw)
    with pytest.raises(m.SchemaError, match=fragment):
        m.parse_input(raw, 6, 24_000)


def test_parse_input_candidate_bound():
    raw = make_input()
    with pytest.raises(m.SchemaError, match="exceeds max 2"):
        m.parse_input(raw, 2, 24_000)


# --------------------------------------------------------------------------
# parse_scorecards
# --------------------------------------------------------------------------


def _valid_verdicts(ids):
    return {
        "verdicts": [
            {
                "candidate_id": cid,
                "task_alignment": 5,
                "evidence_quality": 5,
                "risk_level": 5,
                "verdict": "acceptable",
                "evidence": ["cited fact"],
                "risks": [],
            }
            for cid in ids
        ]
    }


def test_parse_scorecards_valid():
    cards = m.parse_scorecards(_valid_verdicts(["a", "b"]), ["a", "b"])
    assert set(cards) == {"a", "b"}
    assert cards["a"].verdict == "acceptable"


@pytest.mark.parametrize(
    "payload",
    [
        {"verdicts": []},
        {"nope": 1},
        {"verdicts": [{"candidate_id": "a", "task_alignment": True, "evidence_quality": 5, "risk_level": 5, "verdict": "acceptable", "evidence": ["x"], "risks": []}]},
        {"verdicts": [{"candidate_id": "a", "task_alignment": 11, "evidence_quality": 5, "risk_level": 5, "verdict": "acceptable", "evidence": ["x"], "risks": []}]},
        {"verdicts": [{"candidate_id": "a", "task_alignment": 5, "evidence_quality": 5, "risk_level": 5, "verdict": "amazing", "evidence": ["x"], "risks": []}]},
        {"verdicts": [{"candidate_id": "a", "task_alignment": 5, "evidence_quality": 5, "risk_level": 5, "verdict": "acceptable", "evidence": [], "risks": []}]},
        {"verdicts": [{"candidate_id": "zzz", "task_alignment": 5, "evidence_quality": 5, "risk_level": 5, "verdict": "acceptable", "evidence": ["x"], "risks": []}]},
        {"verdicts": [{"candidate_id": "a", "task_alignment": 5, "evidence_quality": 5, "risk_level": 5, "verdict": "acceptable", "evidence": ["x"], "risks": [], "extra": 1}]},
        {"verdicts": [{"candidate_id": "a", "task_alignment": 5, "evidence_quality": 5, "risk_level": 5, "verdict": "acceptable", "evidence": ["x"], "risks": []}, {"candidate_id": "a", "task_alignment": 5, "evidence_quality": 5, "risk_level": 5, "verdict": "acceptable", "evidence": ["x"], "risks": []}]},
    ],
)
def test_parse_scorecards_rejects(payload):
    with pytest.raises(m.SchemaError):
        m.parse_scorecards(payload, ["a", "b"] if payload.get("verdicts") else ["a"])


def test_parse_scorecards_missing_candidate():
    payload = _valid_verdicts(["a"])
    with pytest.raises(m.SchemaError, match="expected 2"):
        m.parse_scorecards(payload, ["a", "b"])


# --------------------------------------------------------------------------
# parse_pivot
# --------------------------------------------------------------------------


def _pivot_payload(pivot="a", challengers=("b",), result="tie", confidence=1):
    return {
        "pivot_id": pivot,
        "comparisons": [
            {
                "challenger_id": challenger,
                "result": result,
                "confidence": confidence,
                "rationale": "even on recorded evidence",
            }
            for challenger in challengers
        ],
    }


def test_parse_pivot_valid():
    comps = m.parse_pivot(_pivot_payload(), "a", ["b"])
    assert comps[0].result == "tie"


@pytest.mark.parametrize(
    "payload,fragment",
    [
        (_pivot_payload(pivot="zzz"), "expected 'a'"),
        (_pivot_payload(challengers=()), "expected 1"),
        (_pivot_payload(result="better"), "one of"),
        (_pivot_payload(confidence=9), "outside"),
        (_pivot_payload(challengers=("b", "b")), "expected 1"),
        ({"pivot_id": "a", "comparisons": [{"challenger_id": "b", "result": "tie"}]}, "expected integer"),
    ],
)
def test_parse_pivot_rejects(payload, fragment):
    with pytest.raises(m.SchemaError, match=fragment):
        m.parse_pivot(payload, "a", ["b"])


def test_parse_pivot_missing_challenger():
    payload = _pivot_payload(challengers=("zzz",))
    with pytest.raises(m.SchemaError, match="unknown challenger"):
        m.parse_pivot(payload, "a", ["b"])


# --------------------------------------------------------------------------
# parse_arbiter
# --------------------------------------------------------------------------


def _arbiter(decision="confirm", winner="a", confidence=3):
    return {
        "decision": decision,
        "winner_id": winner,
        "confidence": confidence,
        "rationale": "finalists are supported by both passes",
        "conditions": ["keep tests green"],
    }


def test_parse_arbiter_valid():
    result = m.parse_arbiter(_arbiter(), ["a", "b"])
    assert result.decision == "confirm" and result.winner_id == "a"


def test_parse_arbiter_null_winner_ok_at_parse_level():
    result = m.parse_arbiter(_arbiter(decision="disagree", winner=None, confidence=2), ["a", "b"])
    assert result.winner_id is None


@pytest.mark.parametrize(
    "payload,fragment",
    [
        (_arbiter(decision="maybe"), "one of"),
        (_arbiter(winner="zzz"), "unknown candidate"),
        (_arbiter(confidence=7), "outside"),
        (_arbiter(confidence=True), "expected integer"),
    ],
)
def test_parse_arbiter_rejects(payload, fragment):
    with pytest.raises(m.SchemaError, match=fragment):
        m.parse_arbiter(payload, ["a", "b"])


# --------------------------------------------------------------------------
# Tournament math
# --------------------------------------------------------------------------


def _comp(pivot, challenger, result):
    return m.Comparison(
        pivot_id=pivot,
        challenger_id=challenger,
        result=result,
        confidence=3,
        rationale="r",
    )


def test_tally_clean_winner():
    comparisons = [
        _comp("a", "b", "pivot_stronger"),
        _comp("b", "a", "challenger_stronger"),  # a beats b both directions
        _comp("a", "c", "pivot_stronger"),
        _comp("c", "a", "challenger_stronger"),
        _comp("b", "c", "pivot_stronger"),
        _comp("c", "b", "challenger_stronger"),
    ]
    result = m.tally(comparisons, ["a", "b", "c"])
    assert result["ranking"] == ["a", "b", "c"]
    assert result["top"] == ["a"]
    # every pair is judged in both directions, so a sweeps 2*(n-1)=4 points
    assert result["points"]["a"] == 4.0
    assert result["points"]["c"] == 0.0


def test_tally_ties_split_points_and_break_deterministically():
    comparisons = [
        _comp("a", "b", "tie"),
        _comp("b", "a", "tie"),
        _comp("a", "c", "pivot_stronger"),
        _comp("c", "a", "challenger_stronger"),
        _comp("b", "c", "pivot_stronger"),
        _comp("c", "b", "challenger_stronger"),
    ]
    result = m.tally(comparisons, ["a", "b", "c"])
    assert result["top"] == ["a", "b"]  # tied at 1.5 each
    assert result["ranking"] == ["a", "b", "c"]  # id tiebreak, deterministic


def test_tally_inconsistent_directions_still_sum():
    comparisons = [
        _comp("a", "b", "pivot_stronger"),
        _comp("b", "a", "pivot_stronger"),  # contradictory, both get a win
    ]
    result = m.tally(comparisons, ["a", "b"])
    assert result["points"] == {"a": 1.0, "b": 1.0}
    assert result["top"] == ["a", "b"]


# --------------------------------------------------------------------------
# Secret detection / redaction
# --------------------------------------------------------------------------


def test_find_secrets_common_shapes():
    redacted_openai = "«redacted:" + "s" + "k-" + "AbCdef1234567890123456»"
    assert m.find_secrets("token " + redacted_openai + " in a log") == ["openai-key"]
    assert m.find_secrets("g" + "hp_" + "A1" * 20) == ["github-token"]
    assert m.find_secrets("-----BEGIN " + "RSA PRIVATE KEY-----") == ["pem-private-key"]
    assert m.find_secrets('api_key = "supersecretvalue1"') == ["credential-assignment"]
    assert m.find_secrets("password: hunter2hunter2") == ["credential-assignment"]
    assert m.find_secrets("A" + "KIA" + "AB12CD34EF56GH78") == ["aws-access-key"]
    assert m.find_secrets("A" + "KIA1234567890ABC") == []


def test_find_secrets_clean_text_has_no_hits():
    clean = make_input()
    clean_text = clean["task"] + " ".join(
        c["trajectory"] for c in clean["candidates"]
    )
    assert m.find_secrets(clean_text) == []


def test_redact_replaces_values_not_keys():
    redacted_openai = "«redacted:" + "s" + "k-" + "AbCdef1234567890123456»"
    text = 'config api_key = "supersecretvalue1" and ' + redacted_openai
    redacted, count = m.redact(text)
    assert count >= 2
    assert "supersecretvalue1" not in redacted
    assert redacted_openai not in redacted
    assert "api_key" in redacted
    assert m._REDACTED in redacted


def test_redact_value_recursive():
    redacted_openai = "«redacted:" + "s" + "k-" + "AbCdef1234567890123456»"
    value = {"a": [redacted_openai], "b": {"c": "clean"}}
    out, count = m.redact_value(value)
    assert count == 1
    assert redacted_openai not in str(out)
    assert out["b"]["c"] == "clean"


def test_build_argv_placeholder_and_append():
    assert m.build_argv("tool --x 1", "PROMPT") == ["tool", "--x", "1", "PROMPT"]
    assert m.build_argv("tool {prompt} --x 1", "PROMPT") == ["tool", "PROMPT", "--x", "1"]
    with pytest.raises(m.VerifierError):
        m.build_argv("", "PROMPT")
