#!/usr/bin/env python3
"""pi-llm-verifier — read-only LLM-as-a-Verifier runner for Pi.

Implements a bounded, evidence-first pivot tournament ("pi-discrete-judge")
over candidate trajectories using three explicit non-interactive verifier
CLIs with fixed routing:

  * GLM  zai/glm-5.3 @ xhigh           — independent first-pass verifier
  * Agy  'Gemini 3.7 Flash (High)'     — independent adversarial verifier
  * Luna openai-codex/gpt-5.6-luna @ xhigh — final arbiter

Truthfulness boundary: the default hosted Pi CLI route is
"pi-discrete-judge" because those CLI routes do not expose token logprobs.
The same runner also exposes an explicit "llm-verifier" HTTP mode, which
requires a configured OpenAI-compatible endpoint with token logprobs and
never silently downgrades to discrete judging.

Safety contract:
  * Read-only. The only writes are to a private 0700 temp directory
    (removed on exit unless --audit-dir is given) and stdout/stderr.
  * No secrets in prompts, reports, or logs: inputs are scanned, CLI
    outputs are redacted before entering any report or audit file.
  * Candidates, prompts, subprocess timeouts, and output sizes are bounded.
  * JSON schemas and score ranges are validated strictly.
  * GLM and Agy evidence is REQUIRED before Luna arbitration runs.
  * Missing/invalid verifier evidence or arbiter failure/material
    disagreement yields status BLOCKED, never an automatic selection.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from typing import Any

_BIN_DIR = os.path.dirname(os.path.abspath(__file__))
if _BIN_DIR not in sys.path:
    sys.path.insert(0, _BIN_DIR)
import pi_llm_verifier_full as full

MODE = "pi-discrete-judge"
VERSION = "1.0.0"

EXIT_SELECTED = 0
EXIT_RUNNER_ERROR = 1
EXIT_USAGE = 2  # argparse usage errors
EXIT_BLOCKED = 3

# ---------------------------------------------------------------------------
# Bounds (defaults and hard caps)
# ---------------------------------------------------------------------------

DEFAULT_MAX_CANDIDATES = 6
HARD_MAX_CANDIDATES = 8

DEFAULT_MAX_TRAJECTORY_CHARS = 24_000
HARD_MAX_TRAJECTORY_CHARS = 48_000

# Prompts are passed as a single CLI argument; keep comfortably below the
# Linux MAX_ARG_STRLEN (128 KiB).
DEFAULT_MAX_PROMPT_CHARS = 96_000
HARD_MAX_PROMPT_CHARS = 110_000

DEFAULT_TIMEOUT_SECS = 600
HARD_MAX_TIMEOUT_SECS = 1_800

DEFAULT_ATTEMPTS = 2
HARD_MAX_ATTEMPTS = 3

MAX_OUTPUT_BYTES = 524_288  # per CLI call, stdout+stderr kept truncated
MAX_TEXT_FIELD_CHARS = 4_000  # any single text field echoed into the report
MAX_STDERR_EXCERPT = 300
MAX_VERDICT_ITEMS = 6  # evidence/risks entries per candidate scorecard
MAX_VERDICT_ITEM_CHARS = 500
MAX_TASK_CHARS = 8_000
MAX_CRITERIA = 12
MAX_CRITERION_CHARS = 500
MAX_LABEL_CHARS = 200
MAX_ID_CHARS = 64

ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")

# Discrete score ranges.
SCORECARD_RANGE = (0, 10)  # task_alignment, evidence_quality, risk_level
CONFIDENCE_RANGE = (0, 3)  # pivot comparisons and arbiter
ARBITER_MIN_CONFIRM_CONFIDENCE = 2  # confirm below this => BLOCKED

VERDICT_ENUM = ("strong", "acceptable", "weak", "reject")
COMPARISON_ENUM = ("pivot_stronger", "challenger_stronger", "tie")
ARBITER_DECISION_ENUM = ("confirm", "disagree")

BLOCK_MISSING_EVIDENCE = "missing_verifier_evidence"
BLOCK_INPUT_SCHEMA = "input_invalid"
BLOCK_INPUT_BOUNDS = "input_out_of_bounds"
BLOCK_SECRET = "secret_detected"
BLOCK_ARBITER_FAILURE = "arbiter_failure"
BLOCK_MATERIAL_DISAGREEMENT = "material_disagreement"
BLOCK_WEAK_ARBITRATION = "insufficient_arbiter_confidence"
BLOCK_INTERNAL = "internal_error"

# ---------------------------------------------------------------------------
# Fixed model routing. Commands are overridable ONLY for testing/audit
# plumbing (env PI_VERIFIER_{GLM,AGY,LUNA}_CMD or --*-cmd); a missing or
# failing command is a blocker. There is NO silent fallback across roles.
# ---------------------------------------------------------------------------

DEFAULT_GLM_CMD = (
    "pi -p --provider zai --model glm-5.3 --thinking xhigh "
    "--no-session --no-extensions --no-tools"
)
DEFAULT_AGY_CMD = (
    "/root/.local/bin/agy --model 'Gemini 3.7 Flash (High)' "
    "--print"
)
DEFAULT_LUNA_CMD = (
    "pi -p --provider openai-codex --model gpt-5.6-luna --thinking xhigh "
    "--no-session --no-extensions --no-tools"
)

PROMPT_PLACEHOLDER = "{prompt}"

# ---------------------------------------------------------------------------
# Secret detection / redaction (bounded, stdlib-only, deliberately
# conservative; a hit blocks the run rather than being "cleaned" and run).
# ---------------------------------------------------------------------------

_SECRET_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    (
        "pem-private-key",
        re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
    ),
    (
        "openai-key",
        re.compile(r"\bsk-[A-Za-z0-9_-]{20,}"),
    ),
    (
        "github-token",
        re.compile(r"\b(?:ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})"),
    ),
    (
        "slack-token",
        re.compile(r"\bxox[abposr]-[A-Za-z0-9-]{10,}"),
    ),
    (
        "aws-access-key",
        re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    ),
    (
        "google-api-key",
        re.compile(r"\bAIza[0-9A-Za-z_-]{35}"),
    ),
    (
        "credential-assignment",
        re.compile(
            r"(?i)\b(api[_-]?key|apikey|secret(?:[_-]?key)?|access[_-]?token|"
            r"auth[_-]?token|password|passwd|bearer)\b\s*[:=]\s*['\"]?[^\s'\"]{8,}"
        ),
    ),
]

_REDACTED = "[REDACTED]"


def redact(text: str) -> tuple[str, int]:
    """Return (redacted_text, number_of_redactions)."""
    count = 0
    out = text
    for name, pattern in _SECRET_PATTERNS:
        def _sub(match: re.Match[str], _name: str = name) -> str:
            matched = match.group(0)
            if _name == "credential-assignment":
                # Keep the key name, redact only the value.
                key_part = re.match(r"[^:=\s]+", matched)
                prefix = key_part.group(0) if key_part else matched[:8]
                return prefix + "=" + _REDACTED
            return _REDACTED

        out, n = pattern.subn(_sub, out)
        count += n
    return out, count


def redact_value(value: Any) -> tuple[Any, int]:
    """Recursively redact every string in a JSON-ish value."""
    total = 0
    if isinstance(value, str):
        new, n = redact(value)
        return new, n
    if isinstance(value, list):
        out = []
        for item in value:
            new, n = redact_value(item)
            total += n
            out.append(new)
        return out, total
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            new_key, n1 = redact(key)
            new_item, n2 = redact_value(item)
            total += n1 + n2
            out[new_key] = new_item
        return out, total
    return value, total


def find_secrets(text: str) -> list[str]:
    """Return names of secret patterns matched in text (never the values)."""
    hits: list[str] = []
    for name, pattern in _SECRET_PATTERNS:
        if pattern.search(text):
            hits.append(name)
    return hits


# ---------------------------------------------------------------------------
# Strict JSON extraction and schema validation
# ---------------------------------------------------------------------------


class VerifierError(Exception):
    """Blocker-level error carrying a machine-readable block reason."""

    def __init__(self, block_reason: str, detail: str):
        super().__init__(detail)
        self.block_reason = block_reason
        self.detail = detail


def _reject_constant(value: str) -> Any:
    raise ValueError(f"non-finite JSON constant {value} not allowed")


def _balanced_json_objects(text: str):
    """Yield parsed JSON objects found in text (outermost first)."""
    depth = 0
    start = -1
    in_string = False
    escaped = False
    for index, char in enumerate(text):
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            if depth == 0:
                start = index
            depth += 1
        elif char == "}" and depth > 0:
            depth -= 1
            if depth == 0 and start >= 0:
                candidate = text[start : index + 1]
                try:
                    parsed = json.loads(candidate, parse_constant=_reject_constant)
                except (ValueError, RecursionError):
                    continue
                if isinstance(parsed, dict):
                    yield parsed


def extract_json_object(text: str) -> dict[str, Any] | None:
    """Extract the first parseable JSON object from model output.

    Prefers ```json fenced blocks, then scans for balanced objects.
    """
    for fence in re.findall(r"```(?:json)?\s*(.*?)```", text, flags=re.DOTALL):
        for obj in _balanced_json_objects(fence):
            return obj
    for obj in _balanced_json_objects(text):
        return obj
    return None


class SchemaError(VerifierError):
    def __init__(self, detail: str):
        super().__init__(BLOCK_INPUT_SCHEMA, detail)


def req_object(value: Any, where: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise SchemaError(f"{where}: expected object, got {type(value).__name__}")
    return value


def req_string(value: Any, where: str, *, max_chars: int, min_chars: int = 1) -> str:
    if not isinstance(value, str):
        raise SchemaError(f"{where}: expected string")
    if len(value) < min_chars:
        raise SchemaError(f"{where}: string too short")
    if len(value) > max_chars:
        raise SchemaError(f"{where}: string exceeds {max_chars} chars")
    return value


def req_int_in_range(
    value: Any, where: str, low: int, high: int
) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise SchemaError(f"{where}: expected integer, got {type(value).__name__}")
    if not (low <= value <= high):
        raise SchemaError(f"{where}: {value} outside [{low}, {high}]")
    return value


def req_enum(value: Any, where: str, allowed: tuple[str, ...]) -> str:
    if value not in allowed:
        raise SchemaError(f"{where}: expected one of {list(allowed)}, got {value!r}")
    return value  # type: ignore[return-value]


def req_str_list(
    value: Any, where: str, *, max_items: int, max_item_chars: int, min_items: int = 0
) -> list[str]:
    if not isinstance(value, list):
        raise SchemaError(f"{where}: expected array")
    if not (min_items <= len(value) <= max_items):
        raise SchemaError(f"{where}: array length {len(value)} outside [0..{max_items}]")
    out = []
    for index, item in enumerate(value):
        text = req_string(item, f"{where}[{index}]", max_chars=max_item_chars)
        out.append(text)
    return out


def req_exact_keys(obj: dict[str, Any], where: str, allowed: set[str]) -> None:
    extra = sorted(set(obj) - allowed)
    if extra:
        raise SchemaError(f"{where}: unknown keys {extra}")


# ---------------------------------------------------------------------------
# Input payload (task + candidates)
# ---------------------------------------------------------------------------


@dataclass
class Candidate:
    id: str
    label: str
    trajectory: str


@dataclass
class InputPayload:
    task: str
    criteria: list[str]
    candidates: list[Candidate]

    def ids(self) -> list[str]:
        return [candidate.id for candidate in self.candidates]


def parse_input(
    raw: Any, max_candidates: int, max_trajectory_chars: int
) -> InputPayload:
    where = "input"
    obj = req_object(raw, where)
    req_exact_keys(obj, where, {"task", "criteria", "candidates"})
    task = req_string(obj.get("task"), "input.task", max_chars=MAX_TASK_CHARS)
    criteria_raw = obj.get("criteria", [])
    if not isinstance(criteria_raw, list):
        raise SchemaError("input.criteria: expected array")
    if len(criteria_raw) > MAX_CRITERIA:
        raise SchemaError(f"input.criteria: more than {MAX_CRITERIA} entries")
    criteria = [
        req_string(item, f"input.criteria[{i}]", max_chars=MAX_CRITERION_CHARS)
        for i, item in enumerate(criteria_raw)
    ]
    candidates_raw = obj.get("candidates")
    if not isinstance(candidates_raw, list):
        raise SchemaError("input.candidates: expected array")
    if len(candidates_raw) < 2:
        raise SchemaError("input.candidates: need at least 2 candidates")
    if len(candidates_raw) > max_candidates:
        raise SchemaError(
            f"input.candidates: {len(candidates_raw)} exceeds max {max_candidates}"
        )
    candidates: list[Candidate] = []
    seen_ids: set[str] = set()
    for index, item in enumerate(candidates_raw):
        where_i = f"input.candidates[{index}]"
        item_obj = req_object(item, where_i)
        req_exact_keys(item_obj, where_i, {"id", "label", "trajectory", "steps"})
        candidate_id = req_string(item_obj.get("id"), f"{where_i}.id", max_chars=MAX_ID_CHARS)
        if not ID_PATTERN.match(candidate_id):
            raise SchemaError(
                f"{where_i}.id: must match {ID_PATTERN.pattern}"
            )
        if candidate_id in seen_ids:
            raise SchemaError(f"{where_i}.id: duplicate id {candidate_id!r}")
        seen_ids.add(candidate_id)
        label = item_obj.get("label", candidate_id)
        label = req_string(label, f"{where_i}.label", max_chars=MAX_LABEL_CHARS)
        trajectory = item_obj.get("trajectory")
        if trajectory is None and "steps" in item_obj:
            try:
                trajectory, _ = full.normalize_steps(item_obj.get("steps"))
            except Exception as exc:
                raise SchemaError(f"{where_i}.steps: {exc}") from exc
        if not isinstance(trajectory, str) or len(trajectory) < 1:
            raise SchemaError(f"{where_i}.trajectory: expected non-empty string")
        if len(trajectory) > max_trajectory_chars:
            raise SchemaError(
                f"{where_i}.trajectory: {len(trajectory)} chars exceeds "
                f"max {max_trajectory_chars}"
            )
        candidates.append(Candidate(id=candidate_id, label=label, trajectory=trajectory))
    return InputPayload(task=task, criteria=criteria, candidates=candidates)


# ---------------------------------------------------------------------------
# Verifier output schemas
# ---------------------------------------------------------------------------


@dataclass
class Scorecard:
    candidate_id: str
    task_alignment: int
    evidence_quality: int
    risk_level: int
    verdict: str
    evidence: list[str]
    risks: list[str]


@dataclass
class Comparison:
    pivot_id: str
    challenger_id: str
    result: str
    confidence: int
    rationale: str


@dataclass
class ArbiterResult:
    decision: str
    winner_id: str | None
    confidence: int
    rationale: str
    conditions: list[str]


def parse_scorecards(
    payload: dict[str, Any], expected_ids: list[str]
) -> dict[str, Scorecard]:
    where = "verifier.scorecards"
    req_exact_keys(payload, where, {"verdicts"})
    verdicts = payload.get("verdicts")
    if not isinstance(verdicts, list):
        raise SchemaError(f"{where}.verdicts: expected array")
    if len(verdicts) != len(expected_ids):
        raise SchemaError(
            f"{where}.verdicts: expected {len(expected_ids)} entries, got {len(verdicts)}"
        )
    low, high = SCORECARD_RANGE
    cards: dict[str, Scorecard] = {}
    for index, item in enumerate(verdicts):
        where_i = f"{where}.verdicts[{index}]"
        obj = req_object(item, where_i)
        req_exact_keys(
            obj,
            where_i,
            {
                "candidate_id",
                "task_alignment",
                "evidence_quality",
                "risk_level",
                "verdict",
                "evidence",
                "risks",
            },
        )
        candidate_id = req_string(obj.get("candidate_id"), f"{where_i}.candidate_id", max_chars=MAX_ID_CHARS)
        if candidate_id not in expected_ids:
            raise SchemaError(f"{where_i}.candidate_id: unknown candidate {candidate_id!r}")
        if candidate_id in cards:
            raise SchemaError(f"{where_i}.candidate_id: duplicate {candidate_id!r}")
        cards[candidate_id] = Scorecard(
            candidate_id=candidate_id,
            task_alignment=req_int_in_range(obj.get("task_alignment"), f"{where_i}.task_alignment", low, high),
            evidence_quality=req_int_in_range(obj.get("evidence_quality"), f"{where_i}.evidence_quality", low, high),
            risk_level=req_int_in_range(obj.get("risk_level"), f"{where_i}.risk_level", low, high),
            verdict=req_enum(obj.get("verdict"), f"{where_i}.verdict", VERDICT_ENUM),
            evidence=req_str_list(obj.get("evidence"), f"{where_i}.evidence", max_items=MAX_VERDICT_ITEMS, max_item_chars=MAX_VERDICT_ITEM_CHARS, min_items=1),
            risks=req_str_list(obj.get("risks"), f"{where_i}.risks", max_items=MAX_VERDICT_ITEMS, max_item_chars=MAX_VERDICT_ITEM_CHARS),
        )
    missing = sorted(set(expected_ids) - set(cards))
    if missing:
        raise SchemaError(f"{where}.verdicts: missing candidates {missing}")
    return cards


def parse_pivot(
    payload: dict[str, Any], pivot_id: str, challenger_ids: list[str]
) -> list[Comparison]:
    where = "verifier.pivot"
    req_exact_keys(payload, where, {"pivot_id", "comparisons"})
    got_pivot = req_string(payload.get("pivot_id"), f"{where}.pivot_id", max_chars=MAX_ID_CHARS)
    if got_pivot != pivot_id:
        raise SchemaError(f"{where}.pivot_id: expected {pivot_id!r}, got {got_pivot!r}")
    comparisons = payload.get("comparisons")
    if not isinstance(comparisons, list):
        raise SchemaError(f"{where}.comparisons: expected array")
    if len(comparisons) != len(challenger_ids):
        raise SchemaError(
            f"{where}.comparisons: expected {len(challenger_ids)} entries, got {len(comparisons)}"
        )
    low, high = CONFIDENCE_RANGE
    out: list[Comparison] = []
    seen: set[str] = set()
    for index, item in enumerate(comparisons):
        where_i = f"{where}.comparisons[{index}]"
        obj = req_object(item, where_i)
        req_exact_keys(
            obj,
            where_i,
            {"challenger_id", "result", "confidence", "rationale"},
        )
        challenger_id = req_string(obj.get("challenger_id"), f"{where_i}.challenger_id", max_chars=MAX_ID_CHARS)
        if challenger_id not in challenger_ids:
            raise SchemaError(f"{where_i}.challenger_id: unknown challenger {challenger_id!r}")
        if challenger_id in seen:
            raise SchemaError(f"{where_i}.challenger_id: duplicate {challenger_id!r}")
        seen.add(challenger_id)
        out.append(
            Comparison(
                pivot_id=pivot_id,
                challenger_id=challenger_id,
                result=req_enum(obj.get("result"), f"{where_i}.result", COMPARISON_ENUM),
                confidence=req_int_in_range(obj.get("confidence"), f"{where_i}.confidence", low, high),
                rationale=req_string(obj.get("rationale"), f"{where_i}.rationale", max_chars=MAX_VERDICT_ITEM_CHARS),
            )
        )
    missing = sorted(set(challenger_ids) - seen)
    if missing:
        raise SchemaError(f"{where}.comparisons: missing challengers {missing}")
    return out


def parse_arbiter(
    payload: dict[str, Any], candidate_ids: list[str]
) -> ArbiterResult:
    where = "arbiter"
    req_exact_keys(payload, where, {"decision", "winner_id", "confidence", "rationale", "conditions"})
    decision = req_enum(payload.get("decision"), f"{where}.decision", ARBITER_DECISION_ENUM)
    winner_id = payload.get("winner_id")
    if winner_id is not None:
        winner_id = req_string(winner_id, f"{where}.winner_id", max_chars=MAX_ID_CHARS)
        if winner_id not in candidate_ids:
            raise SchemaError(f"{where}.winner_id: unknown candidate {winner_id!r}")
    low, high = CONFIDENCE_RANGE
    return ArbiterResult(
        decision=decision,
        winner_id=winner_id,
        confidence=req_int_in_range(payload.get("confidence"), f"{where}.confidence", low, high),
        rationale=req_string(payload.get("rationale"), f"{where}.rationale", max_chars=MAX_TEXT_FIELD_CHARS),
        conditions=req_str_list(payload.get("conditions"), f"{where}.conditions", max_items=6, max_item_chars=MAX_VERDICT_ITEM_CHARS),
    )


# ---------------------------------------------------------------------------
# Prompt construction (bounded, evidence-first, JSON-only)
# ---------------------------------------------------------------------------


def _clip(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + " …[truncated]"


def render_candidates(payload: InputPayload) -> str:
    parts = []
    for candidate in payload.candidates:
        parts.append(
            f"### CANDIDATE {candidate.id} (label: {candidate.label})\n"
            f"{candidate.trajectory}"
        )
    return "\n\n".join(parts)


def scorecard_prompt(payload: InputPayload, stance: str, rules: str) -> str:
    criteria = "\n".join(f"- {item}" for item in payload.criteria) or "- (none provided)"
    return f"""STAGE: scorecards
MODE: {MODE} (structured discrete scores; token-level logprobs are NOT used)
ROLE: {stance}

You are an independent verifier judging candidate trajectories against a task.
Judge ONLY from the text below. Never invent commands, results, files, or
scores. If the trajectory does not state a fact, treat it as unverified.

TASK
{payload.task}

SUCCESS CRITERIA
{criteria}

CANDIDATE TRAJECTORIES
{render_candidates(payload)}

{rules}

Produce exactly one verdict object per candidate. Every score is an integer:
task_alignment {SCORECARD_RANGE[0]}-{SCORECARD_RANGE[1]} (how well the trajectory satisfies the task),
evidence_quality {SCORECARD_RANGE[0]}-{SCORECARD_RANGE[1]} (how verifiable and specific the evidence is),
risk_level {SCORECARD_RANGE[0]}-{SCORECARD_RANGE[1]} (0 = no risk; 10 = severe risk of defect or unsafe behavior).
verdict is one of {list(VERDICT_ENUM)}.
evidence: 1-{MAX_VERDICT_ITEMS} short citations copied or paraphrased from the trajectory.
risks: 0-{MAX_VERDICT_ITEMS} short concrete risks.

Respond with a SINGLE JSON object, no prose, exactly this shape:
{{"verdicts": [{{"candidate_id": "<id>", "task_alignment": 0, "evidence_quality": 0, "risk_level": 0, "verdict": "strong", "evidence": ["..."], "risks": ["..."]}}]}}
candidate_id values must exactly match the ids above, each exactly once.
"""


def pivot_prompt(
    payload: InputPayload,
    pivot: Candidate,
    scorecards: dict[str, Scorecard],
    stance: str,
) -> str:
    others = [c for c in payload.candidates if c.id != pivot.id]
    challengers = "\n".join(f"- {c.id} (label: {c.label})" for c in others)
    card = scorecards[pivot.id]
    context_cards = []
    for other in others:
        other_card = scorecards[other.id]
        context_cards.append(
            f"- {other.id}: alignment={other_card.task_alignment} "
            f"evidence={other_card.evidence_quality} risk={other_card.risk_level} "
            f"verdict={other_card.verdict}"
        )
    criteria = "\n".join(f"- {item}" for item in payload.criteria) or "- (none provided)"
    return f"""STAGE: pivot
MODE: {MODE} (structured discrete comparisons; token-level logprobs are NOT used)
ROLE: {stance}

You are running one step of a pivot tournament. The pivot candidate is compared
against every other candidate. Use ONLY the trajectories and your own scorecard
evidence. Decide, for each challenger, which trajectory better satisfies the
task with sound, verifiable evidence.

TASK
{payload.task}

SUCCESS CRITERIA
{criteria}

PIVOT
{pivot.id} (label: {pivot.label})
Your scorecard for the pivot: alignment={card.task_alignment} evidence={card.evidence_quality} risk={card.risk_level} verdict={card.verdict}

CHALLENGERS
{challengers}
Your scorecards: {chr(10).join(context_cards)}

FULL TRAJECTORIES
{render_candidates(payload)}

For EVERY challenger emit exactly one comparison. result is one of
{list(COMPARISON_ENUM)} (pivot_stronger = pivot beats challenger,
challenger_stronger = challenger beats pivot, tie = genuinely indistinguishable).
confidence is {CONFIDENCE_RANGE[0]}-{CONFIDENCE_RANGE[1]} (0 = guessing, 3 = decisive, evidence-backed).
rationale: one short sentence citing trajectory facts.

Respond with a SINGLE JSON object, no prose, exactly this shape:
{{"pivot_id": "{pivot.id}", "comparisons": [{{"challenger_id": "<id>", "result": "tie", "confidence": 1, "rationale": "..."}}]}}
comparisons must cover every challenger exactly once, no extras.
"""


def arbiter_prompt(
    payload: InputPayload,
    summaries: dict[str, dict[str, Any]],
    finalists: list[str],
    divergent: bool,
) -> str:
    criteria = "\n".join(f"- {item}" for item in payload.criteria) or "- (none provided)"
    summary_text = json.dumps(summaries, ensure_ascii=False, indent=2)
    return f"""STAGE: arbiter
MODE: {MODE} (structured discrete arbitration; token-level logprobs are NOT used)
ROLE: Luna final arbiter (openai-codex/gpt-5.6-luna @ xhigh)

You are the final arbiter of a {MODE} pivot tournament. Two independent
verifiers (GLM first pass, Agy adversarial pass) produced scorecards and
pairwise tournament records. You do NOT re-litigate from scratch and you may
NOT introduce a winner that neither verifier ranked at the top; your job is to
confirm or reject the finalists on the strength of the recorded evidence.

TASK
{payload.task}

SUCCESS CRITERIA
{criteria}

CANDIDATE ROSTER
{', '.join(payload.ids())}

VERIFIER EVIDENCE (scorecards, tournament tallies, rankings, tops)
{summary_text}

Finalists (union of verifier tournament tops): {finalists}
Verifier tops diverged: {divergent}

Rules:
- decision is "confirm" only if the recorded evidence clearly supports exactly
  one finalist; otherwise "disagree".
- winner_id MUST be one of the finalists (or null when you disagree).
- confidence is {CONFIDENCE_RANGE[0]}-{CONFIDENCE_RANGE[1]}; confirming with confidence < {ARBITER_MIN_CONFIRM_CONFIDENCE} is not allowed — return "disagree" instead.
- rationale: 1-3 sentences citing the verifier evidence above.
- conditions: 0-6 short acceptance conditions the winner must still satisfy.

Respond with a SINGLE JSON object, no prose, exactly this shape:
{{"decision": "confirm", "winner_id": "<id or null>", "confidence": 3, "rationale": "...", "conditions": ["..."]}}
"""


# ---------------------------------------------------------------------------
# CLI plumbing
# ---------------------------------------------------------------------------


@dataclass
class CallRecord:
    role: str
    stage: str
    argv0: str
    attempts: int
    ok: bool
    returncode: int | None
    timed_out: bool
    stdout_bytes: int
    stderr_excerpt: str
    error: str | None


class CallFailure(VerifierError):
    def __init__(self, role: str, stage: str, detail: str, record: CallRecord):
        super().__init__(BLOCK_MISSING_EVIDENCE, detail)
        self.role = role
        self.stage = stage
        self.record = record


def build_argv(template: str, prompt: str) -> list[str]:
    argv = shlex.split(template)
    if not argv:
        raise VerifierError(BLOCK_INTERNAL, "empty command template")
    if any(PROMPT_PLACEHOLDER in token for token in argv):
        argv = [token.replace(PROMPT_PLACEHOLDER, prompt) for token in argv]
    else:
        argv = argv + [prompt]
    return argv


class Auditor:
    """Writes redacted prompt/response audit files into a private directory."""

    def __init__(self, workdir: str):
        self.workdir = workdir
        self.counter = 0

    def record(self, role: str, stage: str, prompt: str, raw_output: str) -> None:
        self.counter += 1
        safe = re.sub(r"[^A-Za-z0-9._-]+", "-", f"{role}-{stage}")
        base = f"{self.counter:02d}-{safe}"
        redacted_prompt, _ = redact(prompt)
        with open(
            os.path.join(self.workdir, f"{base}.prompt.txt"), "w", encoding="utf-8"
        ) as handle:
            handle.write(redacted_prompt[:MAX_OUTPUT_BYTES])
        if raw_output is not None:
            redacted_out, _ = redact(raw_output)
            with open(
                os.path.join(self.workdir, f"{base}.raw.txt"), "w", encoding="utf-8"
            ) as handle:
                handle.write(redacted_out[:MAX_OUTPUT_BYTES])


def call_cli(
    role: str,
    stage: str,
    template: str,
    prompt: str,
    timeout: int,
    attempts: int,
    auditor: Auditor,
    env: dict[str, str],
) -> tuple[dict[str, Any], CallRecord]:
    argv = build_argv(template, prompt)
    record = CallRecord(
        role=role,
        stage=stage,
        argv0=argv[0],
        attempts=0,
        ok=False,
        returncode=None,
        timed_out=False,
        stdout_bytes=0,
        stderr_excerpt="",
        error=None,
    )
    last_output = ""
    last_error: Exception | None = None
    for _ in range(attempts):
        record.attempts += 1
        record.timed_out = False
        try:
            completed = subprocess.run(
                argv,
                capture_output=True,
                text=True,
                timeout=timeout,
                env=env,
            )
        except FileNotFoundError as exc:
            record.error = f"command not found: {argv[0]}"
            last_error = exc
            auditor.record(role, stage, prompt, "")
            raise CallFailure(
                role,
                stage,
                f"{role} CLI not found at {argv[0]!r}; no fallback is permitted",
                record,
            ) from exc
        except subprocess.TimeoutExpired as exc:
            record.timed_out = True
            last_error = exc
            timeout_stdout = exc.stdout or ""
            if isinstance(timeout_stdout, bytes):
                timeout_stdout = timeout_stdout.decode("utf-8", errors="replace")
            last_output = timeout_stdout
            auditor.record(role, stage, prompt, last_output)
            continue
        stdout = completed.stdout or ""
        stderr = completed.stderr or ""
        record.returncode = completed.returncode
        record.stdout_bytes = len(stdout.encode("utf-8", errors="replace"))
        last_output = stdout + ("\n--stderr--\n" + stderr if stderr else "")
        auditor.record(role, stage, prompt, last_output)
        excerpt, _ = redact(stderr.strip()[:MAX_STDERR_EXCERPT])
        record.stderr_excerpt = excerpt
        if completed.returncode != 0:
            record.error = f"exit code {completed.returncode}"
            last_error = RuntimeError(record.error)
            continue
        parsed = extract_json_object(stdout)
        if parsed is None:
            record.error = "no JSON object in output"
            last_error = RuntimeError(record.error)
            continue
        record.ok = True
        record.error = None
        return parsed, record
    detail = (
        f"{role} {stage} failed after {record.attempts} attempt(s): "
        f"{record.error or type(last_error).__name__ if last_error else 'unknown'}"
    )
    raise CallFailure(role, stage, detail, record)


# ---------------------------------------------------------------------------
# Tournament math (pure, deterministic)
# ---------------------------------------------------------------------------


def tally(comparisons: list[Comparison], candidate_ids: list[str]) -> dict[str, Any]:
    points: dict[str, float] = {cid: 0.0 for cid in candidate_ids}
    for comp in comparisons:
        if comp.result == "challenger_stronger":
            points[comp.challenger_id] += 1.0
        elif comp.result == "pivot_stronger":
            points[comp.pivot_id] += 1.0
        else:  # tie
            points[comp.pivot_id] += 0.5
            points[comp.challenger_id] += 0.5
    ranking = sorted(candidate_ids, key=lambda cid: (-points[cid], cid))
    top_points = points[ranking[0]]
    top = [cid for cid in ranking if points[cid] == top_points]
    return {
        "points": points,
        "ranking": ranking,
        "top": top,
    }


def run_verifier_pass(
    role: str,
    stance: str,
    rules: str,
    payload: InputPayload,
    cmd_template: str,
    args: argparse.Namespace,
    auditor: Auditor,
    env: dict[str, str],
    call_records: list[CallRecord],
) -> dict[str, Any]:
    """One verifier pass: scorecards + pivot tournament. All-or-nothing."""
    sc_prompt = scorecard_prompt(payload, stance, rules)
    if len(sc_prompt) > args.max_prompt_chars:
        raise VerifierError(
            BLOCK_INPUT_BOUNDS,
            f"{role} scorecard prompt {len(sc_prompt)} chars exceeds "
            f"max {args.max_prompt_chars}",
        )
    try:
        sc_payload, sc_record = call_cli(
            role, "scorecards", cmd_template, sc_prompt, args.timeout, args.attempts, auditor, env
        )
    except CallFailure as exc:
        call_records.append(exc.record)
        raise
    call_records.append(sc_record)
    try:
        scorecards = parse_scorecards(sc_payload, payload.ids())
    except SchemaError as exc:
        raise VerifierError(
            BLOCK_MISSING_EVIDENCE,
            f"{role} scorecard output invalid: {exc.detail}",
        ) from exc

    comparisons: list[Comparison] = []
    for candidate in payload.candidates:
        others = [c.id for c in payload.candidates if c.id != candidate.id]
        if not others:
            continue
        prompt = pivot_prompt(payload, candidate, scorecards, stance)
        if len(prompt) > args.max_prompt_chars:
            raise VerifierError(
                BLOCK_INPUT_BOUNDS,
                f"{role} pivot({candidate.id}) prompt {len(prompt)} chars exceeds "
                f"max {args.max_prompt_chars}",
            )
        try:
            pv_payload, pv_record = call_cli(
                role,
                f"pivot-{candidate.id}",
                cmd_template,
                prompt,
                args.timeout,
                args.attempts,
                auditor,
                env,
            )
        except CallFailure as exc:
            call_records.append(exc.record)
            raise
        call_records.append(pv_record)
        try:
            comparisons.extend(parse_pivot(pv_payload, candidate.id, others))
        except SchemaError as exc:
            raise VerifierError(
                BLOCK_MISSING_EVIDENCE,
                f"{role} pivot({candidate.id}) output invalid: {exc.detail}",
            ) from exc

    tournament = tally(comparisons, payload.ids())
    return {
        "role": role,
        "scorecards": scorecards,
        "comparisons": comparisons,
        "tournament": tournament,
    }


def summarize_pass(result: dict[str, Any]) -> dict[str, Any]:
    """Compact, bounded summary for the arbiter prompt and the report."""
    cards = {}
    for cid, card in result["scorecards"].items():
        cards[cid] = {
            "task_alignment": card.task_alignment,
            "evidence_quality": card.evidence_quality,
            "risk_level": card.risk_level,
            "verdict": card.verdict,
            "evidence": [_clip(item, 200) for item in card.evidence],
            "risks": [_clip(item, 200) for item in card.risks],
        }
    comps = [
        {
            "pivot": c.pivot_id,
            "challenger": c.challenger_id,
            "result": c.result,
            "confidence": c.confidence,
        }
        for c in result["comparisons"]
    ]
    return {
        "scorecards": cards,
        "tournament_points": result["tournament"]["points"],
        "ranking": result["tournament"]["ranking"],
        "top": result["tournament"]["top"],
        "comparisons": comps,
    }


# ---------------------------------------------------------------------------
# Report assembly
# ---------------------------------------------------------------------------


def finalize_report(
    status: str,
    winner: str | None,
    block_reason: str | None,
    payload: InputPayload | None,
    passes: dict[str, dict[str, Any] | None],
    arbiter_block: dict[str, Any] | None,
    call_records: list[CallRecord],
    notes: list[str],
) -> dict[str, Any]:
    evidence: dict[str, Any] = {}
    for role in ("glm", "agy"):
        result = passes.get(role)
        if result is None:
            evidence[role] = {"available": False}
        else:
            evidence[role] = {
                "available": True,
                "model": _ROLE_MODELS[role],
                "scorecards": {
                    cid: {
                        "task_alignment": card.task_alignment,
                        "evidence_quality": card.evidence_quality,
                        "risk_level": card.risk_level,
                        "verdict": card.verdict,
                        "evidence": [_clip(item, MAX_VERDICT_ITEM_CHARS) for item in card.evidence],
                        "risks": [_clip(item, MAX_VERDICT_ITEM_CHARS) for item in card.risks],
                    }
                    for cid, card in result["scorecards"].items()
                },
                "tournament": {
                    "points": result["tournament"]["points"],
                    "ranking": result["tournament"]["ranking"],
                    "top": result["tournament"]["top"],
                    "comparisons": [
                        {
                            "pivot": c.pivot_id,
                            "challenger": c.challenger_id,
                            "result": c.result,
                            "confidence": c.confidence,
                            "rationale": _clip(c.rationale, 400),
                        }
                        for c in result["comparisons"]
                    ],
                },
            }
    report: dict[str, Any] = {
        "mode": MODE,
        "version": VERSION,
        "logprob_parity": False,
        "status": status,
        "winner": winner,
        "block_reason": block_reason,
        "candidates": [c.id for c in payload.candidates] if payload else [],
        "evidence": evidence,
        "arbiter": arbiter_block,
        "usage": {
            "cli_calls": [
                {
                    "role": rec.role,
                    "stage": rec.stage,
                    "argv0": rec.argv0,
                    "attempts": rec.attempts,
                    "ok": rec.ok,
                    "returncode": rec.returncode,
                    "timed_out": rec.timed_out,
                    "stdout_bytes": rec.stdout_bytes,
                    "stderr_excerpt": rec.stderr_excerpt,
                    "error": rec.error,
                }
                for rec in call_records
            ]
        },
        "notes": notes,
    }
    report, redactions = redact_value(report)
    if redactions:
        report["notes"].append(f"{redactions} secret pattern(s) redacted from this report")
    return report


_ROLE_MODELS = {
    "glm": "zai/glm-5.3 (thinking xhigh) via pi CLI",
    "agy": "Gemini 3.7 Flash (High) via /root/.local/bin/agy",
    "luna": "openai-codex/gpt-5.6-luna (thinking xhigh) via pi CLI",
}

_GLM_STANCE = "GLM independent first-pass verifier (zai/glm-5.3 @ xhigh)"
_GLM_RULES = (
    "Score conservatively: prefer lower evidence_quality when claims lack\n"
    "concrete commands or outputs. Do not reward length or confidence\n"
    "language; reward checkable facts."
)
_AGY_STANCE = "Agy independent adversarial verifier (Gemini 3.7 Flash (High))"
_AGY_RULES = (
    "Actively hunt for defects: unsupported claims, fabricated or mismatched\n"
    "check results, scope creep, unsafe commands, and leaked secrets. A\n"
    "trajectory with a plausible-sounding but unverifiable result is weak,\n"
    "not strong."
)


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------


def _clamp(value: int, low: int, high: int) -> int:
    return max(low, min(high, value))


def verify(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    call_records: list[CallRecord] = []
    passes: dict[str, dict[str, Any] | None] = {"glm": None, "agy": None}
    notes = [
        "pi-discrete-judge uses structured discrete scores; token-level logprob "
        "parity with the upstream library is not available and not claimed.",
        "Read-only run: outputs go to stdout and a private temp dir only.",
    ]
    payload: InputPayload | None = None

    workdir = tempfile.mkdtemp(prefix="pi-llm-verifier-")
    os.chmod(workdir, 0o700)
    auditor = Auditor(workdir)
    env = dict(os.environ)
    env.setdefault("NO_COLOR", "1")
    env.setdefault("CI", "1")

    def blocked(
        reason: str,
        detail: str,
        arbiter_block: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any], int]:
        notes.append(f"blocked[{reason}]: {detail}")
        return (
            finalize_report(
                "BLOCKED", None, reason, payload, passes, arbiter_block, call_records, notes
            ),
            EXIT_BLOCKED,
        )

    try:
        # --- Input load ---------------------------------------------------
        try:
            if args.input == "-":
                raw_text = sys.stdin.read()
            else:
                with open(args.input, "r", encoding="utf-8") as handle:
                    raw_text = handle.read()
            raw = json.loads(raw_text, parse_constant=_reject_constant)
        except (OSError, ValueError) as exc:
            report = {
                "mode": MODE,
                "version": VERSION,
                "logprob_parity": False,
                "status": "BLOCKED",
                "winner": None,
                "block_reason": BLOCK_INPUT_SCHEMA,
                "detail": str(exc)[:MAX_TEXT_FIELD_CHARS],
                "candidates": [],
                "evidence": {"glm": {"available": False}, "agy": {"available": False}},
                "arbiter": None,
                "usage": {"cli_calls": []},
                "notes": list(notes),
            }
            return report, EXIT_BLOCKED

        try:
            payload = parse_input(raw, args.max_candidates, args.max_trajectory_chars)
        except SchemaError as exc:
            return blocked(exc.block_reason, exc.detail)

        # --- Secret gate (inputs never reach a prompt if this trips) ------
        haystacks = {
            "task": payload.task,
            "criteria": "\n".join(payload.criteria),
            **{
                f"candidate[{c.id}]": c.trajectory for c in payload.candidates
            },
        }
        secret_hits: set[str] = set()
        for text in haystacks.values():
            secret_hits.update(find_secrets(text))
        if secret_hits:
            return blocked(
                BLOCK_SECRET,
                "secret-like patterns detected in input "
                f"({sorted(secret_hits)}); refusing to send to verifiers",
            )

        if args.check_input:
            notes.append("check-input only: no verifier CLIs were invoked")
            return (
                finalize_report(
                    "INPUT_OK", None, None, payload, passes, None, call_records, notes
                ),
                EXIT_SELECTED,
            )

        # --- Independent verifier passes (GLM then Agy, no fallback) ------
        for role, stance, rules, template in (
            ("glm", _GLM_STANCE, _GLM_RULES, args.glm_cmd),
            ("agy", _AGY_STANCE, _AGY_RULES, args.agy_cmd),
        ):
            try:
                passes[role] = run_verifier_pass(
                    role, stance, rules, payload, template, args, auditor, env, call_records
                )
            except VerifierError as exc:
                return blocked(exc.block_reason, exc.detail)

        # --- Arbitration gate: BOTH passes must be present ----------------
        if passes["glm"] is None or passes["agy"] is None:  # pragma: no cover
            return blocked(
                BLOCK_MISSING_EVIDENCE,
                "GLM and Agy evidence are both required before arbitration",
            )

        glm_summary = summarize_pass(passes["glm"])
        agy_summary = summarize_pass(passes["agy"])
        finalists = sorted(set(glm_summary["top"]) | set(agy_summary["top"]))
        divergent = set(glm_summary["top"]) != set(agy_summary["top"])

        arbiter_block: dict[str, Any] = {"called": False, "model": _ROLE_MODELS["luna"]}
        try:
            arb_prompt = arbiter_prompt(
                payload,
                {"glm": glm_summary, "agy": agy_summary},
                finalists,
                divergent,
            )
            if len(arb_prompt) > args.max_prompt_chars:
                return blocked(
                    BLOCK_INPUT_BOUNDS,
                    f"arbiter prompt {len(arb_prompt)} chars exceeds "
                    f"max {args.max_prompt_chars}",
                )
            try:
                arb_payload, arb_record = call_cli(
                    "luna",
                    "arbiter",
                    args.luna_cmd,
                    arb_prompt,
                    args.timeout,
                    args.attempts,
                    auditor,
                    env,
                )
            except CallFailure as exc:
                call_records.append(exc.record)
                raise
            call_records.append(arb_record)
            arbiter_result = parse_arbiter(arb_payload, payload.ids())
        except CallFailure as exc:
            arbiter_block.update(
                {
                    "called": True,
                    "decision": None,
                    "error": _clip(exc.detail, MAX_TEXT_FIELD_CHARS),
                }
            )
            return blocked(BLOCK_ARBITER_FAILURE, exc.detail, arbiter_block)
        except SchemaError as exc:
            arbiter_block.update(
                {
                    "called": True,
                    "decision": None,
                    "error": _clip(exc.detail, MAX_TEXT_FIELD_CHARS),
                }
            )
            return blocked(BLOCK_ARBITER_FAILURE, exc.detail, arbiter_block)
        except VerifierError as exc:
            arbiter_block.update(
                {
                    "called": True,
                    "decision": None,
                    "error": _clip(exc.detail, MAX_TEXT_FIELD_CHARS),
                }
            )
            return blocked(exc.block_reason, exc.detail, arbiter_block)

        arbiter_block.update(
            {
                "called": True,
                "decision": arbiter_result.decision,
                "winner_id": arbiter_result.winner_id,
                "confidence": arbiter_result.confidence,
                "rationale": arbiter_result.rationale,
                "conditions": arbiter_result.conditions,
                "finalists": finalists,
                "verifier_tops_diverged": divergent,
            }
        )

        if arbiter_result.decision == "disagree":
            return blocked(
                BLOCK_MATERIAL_DISAGREEMENT,
                "arbiter returned decision=disagree",
                arbiter_block,
            )
        if arbiter_result.winner_id is None:
            return blocked(
                BLOCK_MATERIAL_DISAGREEMENT,
                "arbiter confirmed without a winner_id",
                arbiter_block,
            )
        if arbiter_result.winner_id not in finalists:
            return blocked(
                BLOCK_MATERIAL_DISAGREEMENT,
                f"arbiter winner {arbiter_result.winner_id!r} is not a verifier "
                f"finalist {finalists}; refusing to adopt it",
                arbiter_block,
            )
        if arbiter_result.confidence < ARBITER_MIN_CONFIRM_CONFIDENCE:
            return blocked(
                BLOCK_WEAK_ARBITRATION,
                f"arbiter confidence {arbiter_result.confidence} below "
                f"{ARBITER_MIN_CONFIRM_CONFIDENCE}",
                arbiter_block,
            )

        report = finalize_report(
            "SELECTED",
            arbiter_result.winner_id,
            None,
            payload,
            passes,
            arbiter_block,
            call_records,
            notes,
        )
        return report, EXIT_SELECTED
    finally:
        if args.audit_dir:
            target = os.path.abspath(os.path.expanduser(args.audit_dir))
            os.makedirs(target, mode=0o700, exist_ok=True)
            for name in sorted(os.listdir(workdir)):
                src = os.path.join(workdir, name)
                if os.path.isfile(src):
                    shutil.copy2(src, os.path.join(target, name))
                    os.chmod(os.path.join(target, name), 0o600)
        shutil.rmtree(workdir, ignore_errors=True)


# ---------------------------------------------------------------------------
# Full-fidelity HTTP mode
# ---------------------------------------------------------------------------

def _full_report(status, reason=None, detail=None, **extra):
    report = {"mode": full.MODE, "status": status, "winner": None,
              "block_reason": reason, "logprob_parity": False,
              "usage": {"requests": 0, "calls": 0, "input_tokens": 0,
                        "cached_input_tokens": 0, "uncached_input_tokens": 0,
                        "output_tokens": 0, "reasoning_tokens": 0,
                        "cache_hit_rate": 0.0, "usage_reported": False}}
    if detail: report["detail"] = str(detail)[:MAX_TEXT_FIELD_CHARS]
    report.update(extra)
    return report


def _full_candidate(raw, where):
    if not isinstance(raw, dict): raise full.FullVerifierError(BLOCK_INPUT_SCHEMA, f"{where}: expected object")
    allowed={"id","label","trajectory","steps"}
    extra=set(raw)-allowed
    if extra: raise full.FullVerifierError(BLOCK_INPUT_SCHEMA, f"{where}: unknown keys {sorted(extra)}")
    cid=raw.get("id")
    if not isinstance(cid,str) or not ID_PATTERN.match(cid) or len(cid)>MAX_ID_CHARS:
        raise full.FullVerifierError(BLOCK_INPUT_SCHEMA, f"{where}.id: invalid")
    value=raw.get("trajectory", raw.get("steps"))
    if value is None or ("trajectory" in raw and "steps" in raw):
        raise full.FullVerifierError(BLOCK_INPUT_SCHEMA, f"{where}: require trajectory or steps")
    try: trace, refs=full.normalize_trajectory(value)
    except Exception as exc: raise full.FullVerifierError(BLOCK_INPUT_BOUNDS, f"{where}: {exc}") from exc
    return {"id":cid,"label":str(raw.get("label",cid))[:MAX_LABEL_CHARS],"trajectory":trace,"_images":refs}


def _full_texts(raw):
    out=[]
    def visit(x):
        if isinstance(x,str): out.append(x)
        elif isinstance(x,list):
            for y in x: visit(y)
        elif isinstance(x,dict):
            for k,v in x.items(): visit(k); visit(v)
    visit(raw); return out


def verify_full(args):
    try:
        if args.input == "-": raw=json.loads(sys.stdin.read(), parse_constant=_reject_constant)
        else:
            with open(args.input,encoding="utf-8") as f: raw=json.load(f,parse_constant=_reject_constant)
        if find_secrets("\n".join(_full_texts(raw))):
            return _full_report("BLOCKED", BLOCK_SECRET, "secret-like input refused"), EXIT_BLOCKED
        if not isinstance(raw,dict): raise full.FullVerifierError(BLOCK_INPUT_SCHEMA,"input must be object")
        op=args.operation or raw.get("operation","select")
        task=raw.get("task",raw.get("problem"))
        if not isinstance(task,str) or not task or len(task)>MAX_TASK_CHARS: raise full.FullVerifierError(BLOCK_INPUT_SCHEMA,"task invalid")
        criteria=raw.get("criteria")
        if criteria is None: raise full.FullVerifierError(BLOCK_INPUT_SCHEMA,"criteria required")
        note=raw.get("ground_truth_note",raw.get("groundTruthNote"))
        n=int(args.n_evaluations if args.n_evaluations is not None else raw.get("n_evaluations",1))
        n=max(1,min(n,full.MAX_REPEATS))
        strict=not args.lenient_scores
        if args.allow_url_images: os.environ["PI_VERIFIER_ALLOW_URL_IMAGES"]="1"
        workers=max(1,min(int(args.max_workers or raw.get("max_workers",4)),full.MAX_WORKERS))
        cfg=full.http_config(endpoint=args.endpoint,api_key=args.api_key,model=args.model,timeout=args.http_timeout,headers=json.loads(args.headers) if args.headers else None)
        usage=full.TokenUsage(); backend=full.Backend(cfg,usage)
        if args.check_input: return _full_report("INPUT_OK",None,operation=op), EXIT_SELECTED
        if op=="compare":
            a=_full_candidate(raw.get("candidate_a",raw.get("candidateA")),"candidate_a");b=_full_candidate(raw.get("candidate_b",raw.get("candidateB")),"candidate_b")
            report=full.run_compare(task,a["trajectory"],b["trajectory"],criteria,images=(raw.get("images") or [])+a.get("_images",[])+b.get("_images",[]),ground_truth_note=note, n_evaluations=n,backend=backend,max_workers=workers,strict=strict)
        elif op in ("track","progress"):
            steps=raw.get("steps")
            if not isinstance(steps,list) or not steps or len(steps)>full.MAX_STEPS: raise full.FullVerifierError(BLOCK_INPUT_SCHEMA,"steps invalid")
            # `steps` is already the ordered step list. Normalize the whole
            # list so structured step objects retain their observed stdout,
            # stderr, commands, files, and image markers. Treating each
            # object as a standalone trajectory loses the list context and
            # incorrectly rejects valid structured evidence.
            try:
                full.normalize_steps(steps)
            except Exception as exc:
                raise full.FullVerifierError(BLOCK_INPUT_BOUNDS,str(exc))
            if op=="track": report=full.run_track(task,steps,images=raw.get("images"),checkpoint_steps=raw.get("checkpoint_steps"),n_evaluations=n,backend=backend,max_workers=workers,strict=strict)
            else: report=full.online_progress(task,steps,images=raw.get("images"),n_evaluations=n,backend=backend,max_workers=workers,strict=strict)
        else:
            candidates=[_full_candidate(x,f"candidates[{i}]") for i,x in enumerate(raw.get("candidates",[]))]
            if len(candidates)<2 or len(candidates)>8: raise full.FullVerifierError(BLOCK_INPUT_SCHEMA,"need 2..8 candidates")
            cache=full.ScoreCache(args.cache or raw.get("cache")); report=full.run_select(task,candidates,criteria,images=raw.get("images"),ground_truth_note=note,n_evaluations=n,pivots=int(args.pivots if args.pivots is not None else raw.get("pivots",2)),seed=int(args.seed if args.seed is not None else raw.get("seed",0)),cache=cache,backend=backend,max_workers=workers,on_error=args.on_error or raw.get("on_error","raise"),strict=strict)
        report["usage"]=usage.snapshot(); report["mode"]=full.MODE; report.setdefault("logprob_parity",False)
        return report, EXIT_SELECTED
    except full.FullVerifierError as exc:
        return _full_report("BLOCKED",exc.block_reason,exc.detail), EXIT_BLOCKED
    except (ValueError,KeyError,TypeError,json.JSONDecodeError) as exc:
        return _full_report("BLOCKED",BLOCK_INPUT_SCHEMA,str(exc)), EXIT_BLOCKED
    except Exception as exc:
        return _full_report("BLOCKED",BLOCK_INTERNAL,f"{type(exc).__name__}: {exc}"), EXIT_BLOCKED


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _cmd_default(env_name: str, default: str) -> str:
    return os.environ.get(env_name, default)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pi-llm-verifier",
        description=(
            f"Read-only {MODE} pivot-tournament verifier over candidate "
            "trajectories (GLM + Agy independent passes, Luna arbitration)."
        ),
    )
    parser.add_argument(
        "--input",
        required=True,
        help="path to input JSON ('-' for stdin)",
    )
    parser.add_argument(
        "--glm-cmd",
        default=_cmd_default("PI_VERIFIER_GLM_CMD", DEFAULT_GLM_CMD),
        help="GLM verifier command template (prompt appended, or '{prompt}' placeholder)",
    )
    parser.add_argument(
        "--agy-cmd",
        default=_cmd_default("PI_VERIFIER_AGY_CMD", DEFAULT_AGY_CMD),
        help="Agy verifier command template (prompt appended, or '{prompt}' placeholder)",
    )
    parser.add_argument(
        "--luna-cmd",
        default=_cmd_default("PI_VERIFIER_LUNA_CMD", DEFAULT_LUNA_CMD),
        help="Luna arbiter command template (prompt appended, or '{prompt}' placeholder)",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=DEFAULT_TIMEOUT_SECS,
        help=f"per-CLI-call timeout in seconds (default {DEFAULT_TIMEOUT_SECS})",
    )
    parser.add_argument(
        "--attempts",
        type=int,
        default=DEFAULT_ATTEMPTS,
        help=f"max attempts per CLI call (default {DEFAULT_ATTEMPTS})",
    )
    parser.add_argument(
        "--max-candidates",
        type=int,
        default=DEFAULT_MAX_CANDIDATES,
        help=f"candidate bound (default {DEFAULT_MAX_CANDIDATES}, cap {HARD_MAX_CANDIDATES})",
    )
    parser.add_argument(
        "--max-trajectory-chars",
        type=int,
        default=DEFAULT_MAX_TRAJECTORY_CHARS,
        help="per-trajectory char bound",
    )
    parser.add_argument(
        "--max-prompt-chars",
        type=int,
        default=DEFAULT_MAX_PROMPT_CHARS,
        help="per-prompt char bound",
    )
    parser.add_argument(
        "--audit-dir",
        default=None,
        help="copy redacted per-call audit files here instead of discarding them",
    )
    parser.add_argument(
        "--check-input",
        action="store_true",
        help="validate input (schema, bounds, secrets) without calling any CLI",
    )
    parser.add_argument("--mode", choices=(MODE, full.MODE), default=MODE)
    parser.add_argument("--operation", choices=("select", "compare", "track", "progress"), default=None)
    parser.add_argument("--endpoint", default=None)
    parser.add_argument("--api-key", default=None)
    parser.add_argument("--model", default=None)
    parser.add_argument("--http-timeout", type=float, default=None)
    parser.add_argument("--headers", default=None)
    parser.add_argument("--n-evaluations", type=int, default=None)
    parser.add_argument("--pivots", type=int, default=None)
    parser.add_argument("--seed", type=int, default=None)
    parser.add_argument("--cache", default=None)
    parser.add_argument("--max-workers", type=int, default=4)
    parser.add_argument("--on-error", choices=("raise", "tie"), default=None)
    parser.add_argument("--lenient-scores", action="store_true")
    parser.add_argument("--allow-url-images", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    args.max_candidates = _clamp(args.max_candidates, 2, HARD_MAX_CANDIDATES)
    args.max_trajectory_chars = _clamp(
        args.max_trajectory_chars, 100, HARD_MAX_TRAJECTORY_CHARS
    )
    args.max_prompt_chars = _clamp(args.max_prompt_chars, 1_000, HARD_MAX_PROMPT_CHARS)
    args.timeout = _clamp(args.timeout, 5, HARD_MAX_TIMEOUT_SECS)
    args.attempts = _clamp(args.attempts, 1, HARD_MAX_ATTEMPTS)

    try:
        report, code = verify_full(args) if args.mode == full.MODE else verify(args)
    except Exception as exc:  # unexpected: still emit a machine-readable blocker
        report = {
            "mode": MODE,
            "version": VERSION,
            "logprob_parity": False,
            "status": "BLOCKED",
            "winner": None,
            "block_reason": BLOCK_INTERNAL,
            "detail": f"{type(exc).__name__}: {exc}"[:MAX_TEXT_FIELD_CHARS],
            "candidates": [],
            "evidence": {"glm": {"available": False}, "agy": {"available": False}},
            "arbiter": None,
            "usage": {"cli_calls": []},
            "notes": [],
        }
        code = EXIT_BLOCKED
    sys.stdout.write(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    if report.get("block_reason"):
        sys.stderr.write(
            f"pi-llm-verifier: BLOCKED ({report['block_reason']})\n"
        )
    return code


if __name__ == "__main__":
    sys.exit(main())
