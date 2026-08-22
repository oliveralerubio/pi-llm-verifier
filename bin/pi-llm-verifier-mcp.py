#!/usr/bin/env python3
"""Bounded stdio MCP adapter for the Pi LLM-as-a-Verifier runner.

This process owns the JSON-RPC transport only.  It validates MCP/tool input,
invokes ``bin/pi-llm-verifier.py`` in a private temporary directory, and
returns the runner's bounded report.  It deliberately contains no scoring
implementation of its own.

stdout is reserved for one JSON-RPC response per request.  Diagnostics are
only written to stderr when ``PI_LLM_VERIFIER_MCP_DEBUG`` is set.
"""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
from typing import Any, Callable

SERVER_NAME = "pi-llm-verifier"
SUPPORTED_PROTOCOL_VERSIONS = ("2024-11-05", "2025-03-26", "2025-06-18")
DEFAULT_PROTOCOL_VERSION = "2024-11-05"

MODE_DISCRETE = "pi-discrete-judge"
MODE_LOGPROB = "llm-verifier"
# Compatibility aliases for callers that used the audited partial wrapper.
MODE_FULL = MODE_LOGPROB
MODES = (MODE_DISCRETE, MODE_LOGPROB)
STATUSES = ("SELECTED", "OK", "INPUT_OK", "BLOCKED")
VERIFIER_STATUSES = STATUSES

# JSON-RPC/MCP error codes.
PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603
MESSAGE_TOO_LARGE = -32001
INPUT_TOO_LARGE = MESSAGE_TOO_LARGE
NOT_INITIALIZED = -32002

MAX_MESSAGE_BYTES = 4_000_000
MAX_RUNNER_OUTPUT_BYTES = 4_000_000
MAX_ERROR_CHARS = 400
MAX_STDERR_CHARS = 300
MAX_TEXT_CHARS = 4_000
MAX_IMAGES = 16
MAX_IMAGE_REF_CHARS = 2_000_000
MAX_TOOL_CANDIDATES = 8
MIN_TIMEOUT = 30
MAX_TIMEOUT = 3_600
DEFAULT_TIMEOUT = 1_800

_BIN_DIR = os.path.dirname(os.path.abspath(__file__))
_PLUGIN_ROOT = os.path.dirname(_BIN_DIR)
_DEFAULT_RUNNER = os.path.join(_BIN_DIR, "pi-llm-verifier.py")


def _load_runner_module():
    """Load runner constants/helpers without importing or duplicating scoring."""
    if not os.path.isfile(_DEFAULT_RUNNER):
        sys.stderr.write(f"{SERVER_NAME}: runner not found: {_DEFAULT_RUNNER}\n")
        raise SystemExit(2)
    spec = importlib.util.spec_from_file_location(
        "_pi_llm_verifier_mcp_runner", _DEFAULT_RUNNER
    )
    if spec is None or spec.loader is None:  # pragma: no cover - import failure
        sys.stderr.write(f"{SERVER_NAME}: cannot load runner\n")
        raise SystemExit(2)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


_R = _load_runner_module()
_F = _R.full
SERVER_VERSION = _R.VERSION


class JsonRpcError(Exception):
    def __init__(self, code: int, message: str, data: dict[str, Any] | None = None):
        super().__init__(message)
        self.code = code
        self.message = message[:MAX_ERROR_CHARS]
        self.data = data


class ToolArgumentError(Exception):
    pass


class ToolExecutionError(Exception):
    def __init__(self, reason: str, detail: str):
        super().__init__(detail)
        self.reason = reason
        self.detail = detail[:MAX_ERROR_CHARS]


def _clip(value: Any, limit: int) -> str:
    text = str(value)
    return text if len(text) <= limit else text[:limit] + "…[truncated]"


def _reject_constant(value: str) -> Any:
    raise ValueError(f"non-finite JSON constant {value} is not allowed")


def _require(condition: Any, detail: str) -> None:
    if not condition:
        raise ToolArgumentError(detail)


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _check_allowed_keys(value: dict[str, Any], allowed: set[str], where: str) -> None:
    extra = sorted(set(value) - allowed)
    _require(not extra, f"{where}: unknown keys {extra}")


def _check_task(value: Any) -> str:
    _require(
        isinstance(value, str) and 1 <= len(value) <= _R.MAX_TASK_CHARS,
        f"task: required non-empty string of at most {_R.MAX_TASK_CHARS} chars",
    )
    return value


def _check_mode(value: Any, *, default: str = MODE_DISCRETE) -> str:
    if value is None:
        return default
    _require(
        isinstance(value, str) and value in MODES,
        f"mode: expected one of {list(MODES)}; no mode downgrade is permitted",
    )
    return value


def _check_full_mode(args: dict[str, Any]) -> None:
    if "mode" in args:
        _require(args["mode"] == MODE_LOGPROB, "mode: this tool requires llm-verifier")


def _check_id(value: Any, where: str) -> str:
    _require(
        isinstance(value, str)
        and 1 <= len(value) <= _R.MAX_ID_CHARS
        and _R.ID_PATTERN.fullmatch(value),
        f"{where}.id: 1..{_R.MAX_ID_CHARS} chars matching {_R.ID_PATTERN.pattern}",
    )
    return value


def _check_structured_steps(value: list[Any], where: str) -> list[Any]:
    _require(value, f"{where}: non-empty array")
    _require(len(value) <= _F.MAX_STEPS, f"{where}: at most {_F.MAX_STEPS} entries")
    for index, item in enumerate(value):
        if isinstance(item, str):
            _require(
                1 <= len(item) <= 8_000,
                f"{where}[{index}]: string of at most 8000 chars",
            )
        else:
            _require(isinstance(item, dict), f"{where}[{index}]: string or object")
    try:
        _F.normalize_steps(value)
    except Exception as exc:
        raise ToolArgumentError(f"{where}: invalid structured steps: {exc}") from exc
    return value


def _check_candidate(value: Any, where: str) -> dict[str, Any]:
    _require(isinstance(value, dict), f"{where}: expected object")
    _check_allowed_keys(value, {"id", "label", "trajectory", "steps"}, where)
    _check_id(value.get("id"), where)
    label = value.get("label")
    _require(
        label is None or (isinstance(label, str) and len(label) <= _R.MAX_LABEL_CHARS),
        f"{where}.label: string of at most {_R.MAX_LABEL_CHARS} chars",
    )
    has_trajectory = "trajectory" in value
    has_steps = "steps" in value
    _require(
        has_trajectory != has_steps,
        f"{where}: provide exactly one of trajectory or steps",
    )
    if has_trajectory:
        trajectory = value["trajectory"]
        _require(
            isinstance(trajectory, str)
            and 1 <= len(trajectory) <= _R.HARD_MAX_TRAJECTORY_CHARS,
            f"{where}.trajectory: non-empty string of at most {_R.HARD_MAX_TRAJECTORY_CHARS} chars",
        )
    else:
        _check_structured_steps(value["steps"], f"{where}.steps")
    return value


def _check_candidate_pair(args: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    first = _check_candidate(args.get("candidate_a"), "candidate_a")
    second = _check_candidate(args.get("candidate_b"), "candidate_b")
    _require(first["id"] != second["id"], "candidate_a and candidate_b must have different ids")
    return first, second


def _check_criteria(value: Any, mode: str) -> Any:
    if value is None:
        _require(mode == MODE_DISCRETE, "criteria: required for llm-verifier mode")
        return []
    if mode == MODE_DISCRETE:
        _require(isinstance(value, list), "criteria: array of strings required in pi-discrete-judge mode")
        _require(len(value) <= _R.MAX_CRITERIA, f"criteria: at most {_R.MAX_CRITERIA} entries")
        for index, item in enumerate(value):
            _require(
                isinstance(item, str) and 1 <= len(item) <= _R.MAX_CRITERION_CHARS,
                f"criteria[{index}]: 1..{_R.MAX_CRITERION_CHARS} chars",
            )
        return value
    if isinstance(value, str):
        _require(1 <= len(value) <= 1_024, "criteria: 1..1024 chars")
    elif isinstance(value, (list, dict)):
        _require(bool(value), "criteria: non-empty value required")
        _require(len(value) <= _R.MAX_CRITERIA, f"criteria: at most {_R.MAX_CRITERIA} entries")
    else:
        raise ToolArgumentError("criteria: expected string, array, or object")
    return value


def _check_image_ref(value: Any, where: str) -> Any:
    if isinstance(value, str):
        _require(1 <= len(value) <= MAX_IMAGE_REF_CHARS, f"{where}: bounded string reference")
        return value
    if isinstance(value, list):
        _require(len(value) <= _F.MAX_IMAGE_BYTES, f"{where}: byte array is too large")
        _require(
            all(_is_int(item) and 0 <= item <= 255 for item in value),
            f"{where}: byte array must contain integers in 0..255",
        )
        return value
    if isinstance(value, dict):
        _check_allowed_keys(value, {"base64"}, where)
        encoded = value.get("base64")
        _require(
            isinstance(encoded, str) and 1 <= len(encoded) <= MAX_IMAGE_REF_CHARS,
            f"{where}.base64: bounded string required",
        )
        return value
    raise ToolArgumentError(f"{where}: expected path, URL, base64 object, or byte array")


def _check_images(value: Any) -> list[Any] | None:
    if value is None:
        return None
    _require(isinstance(value, list), "images: array of image references")
    _require(len(value) <= MAX_IMAGES, f"images: at most {MAX_IMAGES} entries")
    return [_check_image_ref(item, f"images[{index}]") for index, item in enumerate(value)]


def _check_note(value: Any) -> str | None:
    if value is None:
        return None
    _require(isinstance(value, str) and len(value) <= MAX_TEXT_CHARS, "ground_truth_note: bounded string")
    return value


def _check_steps(value: Any) -> list[Any]:
    _require(isinstance(value, list), "steps: array of strings or structured step objects")
    return _check_structured_steps(value, "steps")


def _check_checkpoint_steps(value: Any) -> list[int] | None:
    if value is None:
        return None
    _require(isinstance(value, list), "checkpoint_steps: array of integers")
    _require(len(value) <= _F.MAX_STEPS, "checkpoint_steps: bounded array")
    for index, item in enumerate(value):
        _require(
            _is_int(item) and 1 <= item <= _F.MAX_STEPS,
            f"checkpoint_steps[{index}]: integer in 1..{_F.MAX_STEPS}",
        )
    return value


_DISCRETE_OPTIONS = {
    "checkInput": ("bool", 1, 1),
    "timeoutSeconds": ("int", 5, _R.HARD_MAX_TIMEOUT_SECS),
    "attempts": ("int", 1, _R.HARD_MAX_ATTEMPTS),
    "maxCandidates": ("int", 2, _R.HARD_MAX_CANDIDATES),
}
_LOGPROB_OPTIONS = {
    "checkInput": ("bool", 1, 1),
    "nEvaluations": ("int", 1, _F.MAX_REPEATS),
    "seed": ("int", -(2**31), 2**31 - 1),
    "pivots": ("int", 1, 8),
}


def _check_options(value: Any, mode: str) -> dict[str, Any]:
    if value is None:
        return {}
    _require(isinstance(value, dict), "options: expected object")
    table = _DISCRETE_OPTIONS if mode == MODE_DISCRETE else _LOGPROB_OPTIONS
    for key, item in value.items():
        _require(key in table, f"options.{key}: unsupported for {mode}")
        kind, low, high = table[key]
        if kind == "bool":
            _require(isinstance(item, bool), f"options.{key}: boolean required")
        else:
            _require(_is_int(item) and low <= item <= high, f"options.{key}: integer in [{low}, {high}]")
    return value


def _base(args: dict[str, Any], mode: str) -> tuple[str, Any, dict[str, Any]]:
    return _check_task(args.get("task")), _check_criteria(args.get("criteria"), mode), _check_options(args.get("options"), mode)


def _add_full_fields(payload: dict[str, Any], args: dict[str, Any]) -> None:
    images = _check_images(args.get("images"))
    if images is not None:
        payload["images"] = images
    note = _check_note(args.get("ground_truth_note"))
    if note is not None:
        payload["ground_truth_note"] = note


def _timeout_seconds() -> int:
    raw = os.environ.get("PI_LLM_VERIFIER_MCP_TIMEOUT")
    try:
        requested = int(raw) if raw else DEFAULT_TIMEOUT
    except ValueError:
        requested = DEFAULT_TIMEOUT
    return max(MIN_TIMEOUT, min(MAX_TIMEOUT, requested))


def _exec_token(value: str, where: str) -> str:
    _require(isinstance(value, str) and value and "\x00" not in value, f"{where}: invalid executable path")
    _require("\n" not in value and "\r" not in value, f"{where}: invalid executable path")
    return value


def _invoke_runner(payload: dict[str, Any], flags: list[str]) -> dict[str, Any]:
    runner = _exec_token(os.environ.get("PI_LLM_VERIFIER_BIN") or _DEFAULT_RUNNER, "runner")
    python = _exec_token(os.environ.get("PI_LLM_VERIFIER_PYTHON") or sys.executable, "python")
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    if len(encoded.encode("utf-8")) > MAX_MESSAGE_BYTES:
        raise ToolExecutionError("input_too_large", "runner input exceeds the message size bound")

    workdir = tempfile.mkdtemp(prefix="pi-llm-verifier-mcp-")
    try:
        os.chmod(workdir, 0o700)
        input_path = os.path.join(workdir, "input.json")
        with open(input_path, "w", encoding="utf-8") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(input_path, 0o600)
        try:
            completed = subprocess.run(
                [python, runner, "--input", input_path, *flags],
                capture_output=True,
                text=True,
                timeout=_timeout_seconds(),
                cwd=_PLUGIN_ROOT,
                env=dict(os.environ),
            )
        except subprocess.TimeoutExpired as exc:
            raise ToolExecutionError("verifier_timeout", f"verifier exceeded {_timeout_seconds()}s") from exc
        except FileNotFoundError as exc:
            raise ToolExecutionError("runner_missing", "configured verifier runner was not found") from exc
        except OSError as exc:
            raise ToolExecutionError("runner_launch_failed", f"could not launch verifier: {type(exc).__name__}") from exc
    finally:
        shutil.rmtree(workdir, ignore_errors=True)

    stdout = completed.stdout or ""
    if len(stdout.encode("utf-8", errors="replace")) > MAX_RUNNER_OUTPUT_BYTES:
        raise ToolExecutionError("output_too_large", "verifier report exceeds the output bound")
    try:
        report = json.loads(stdout, parse_constant=_reject_constant)
    except (ValueError, TypeError) as exc:
        raise ToolExecutionError("verifier_output_invalid", f"verifier stdout was not JSON: {exc}") from exc
    if not isinstance(report, dict):
        raise ToolExecutionError("verifier_output_invalid", "verifier stdout was not a JSON object")
    if report.get("status") not in STATUSES:
        raise ToolExecutionError("verifier_output_invalid", f"unknown verifier status {report.get('status')!r}")
    if report.get("status") == "BLOCKED" and not (isinstance(report.get("block_reason"), str) and report.get("block_reason")):
        raise ToolExecutionError("verifier_output_invalid", "BLOCKED report must include block_reason")
    if completed.returncode not in (getattr(_R, "EXIT_SELECTED", 0), getattr(_R, "EXIT_BLOCKED", 3)):
        stderr = _clip((completed.stderr or "").strip(), MAX_STDERR_CHARS)
        raise ToolExecutionError("verifier_failed", f"verifier exited {completed.returncode}: {stderr}")
    return report


def _fail_closed_logprob_report(report: dict[str, Any], detail: str) -> dict[str, Any]:
    """Turn an unproven successful full-mode result into a safe blocker."""
    blocked = dict(report)
    blocked["status"] = "BLOCKED"
    blocked["winner"] = None
    blocked["block_reason"] = "missing_logprob_evidence"
    blocked["detail"] = _clip(detail, _R.MAX_TEXT_FIELD_CHARS)
    notes = blocked.get("notes")
    if not isinstance(notes, list):
        notes = []
    blocked["notes"] = [*notes, "MCP requires explicit valid token-level logprob evidence; no mode downgrade was attempted."]
    return blocked


def _has_true_logprob_evidence(report: dict[str, Any]) -> bool:
    sources = report.get("logprob_sources")
    if not isinstance(sources, dict):
        return False
    logprob = sources.get("logprob")
    fallback = sources.get("text_fallback", 0)
    missing = sources.get("missing", 0)
    if not _is_int(logprob) or not _is_int(fallback) or not _is_int(missing):
        return False
    if logprob < 1 or fallback != 0 or missing != 0:
        return False
    # Selection exposes this aggregate marker; when present it must agree.
    parity = report.get("logprob_parity")
    return parity is not False


def _call_runner(payload: dict[str, Any], flags: list[str], expected_mode: str) -> dict[str, Any]:
    report = _invoke_runner(payload, flags)
    if report.get("mode") != expected_mode:
        raise ToolExecutionError(
            "mode_mismatch",
            f"verifier returned mode {report.get('mode')!r}, expected {expected_mode!r}; refusing downgrade",
        )
    if expected_mode == MODE_LOGPROB and report.get("status") not in ("BLOCKED", "INPUT_OK"):
        if not _has_true_logprob_evidence(report):
            return _fail_closed_logprob_report(report, "successful report did not contain valid logprob source evidence")
    return report


# ---------------------------------------------------------------------------
# Tool handlers.  Names intentionally describe the portable MCP surface;
# runner operation/scoring semantics remain in pi-llm-verifier.py.
# ---------------------------------------------------------------------------


def handle_verify_candidates(args: dict[str, Any]) -> dict[str, Any]:
    _check_allowed_keys(args, {"mode", "task", "criteria", "candidates", "images", "ground_truth_note", "options"}, "arguments")
    mode = _check_mode(args.get("mode"))
    task, criteria, options = _base(args, mode)
    raw_candidates = args.get("candidates")
    _require(isinstance(raw_candidates, list) and 2 <= len(raw_candidates) <= MAX_TOOL_CANDIDATES, "candidates: array of 2..8 objects")
    candidates = [_check_candidate(item, f"candidates[{i}]") for i, item in enumerate(raw_candidates)]
    ids = [item["id"] for item in candidates]
    _require(len(ids) == len(set(ids)), "candidates: ids must be unique")
    payload = {"task": task, "criteria": criteria, "candidates": candidates}
    if mode == MODE_DISCRETE:
        flags: list[str] = []
        for key, flag in (("timeoutSeconds", "--timeout"), ("attempts", "--attempts"), ("maxCandidates", "--max-candidates")):
            if key in options:
                flags += [flag, str(options[key])]
        if options.get("checkInput"):
            flags.append("--check-input")
    else:
        _add_full_fields(payload, args)
        if "nEvaluations" in options:
            payload["n_evaluations"] = options["nEvaluations"]
        if "seed" in options:
            payload["seed"] = options["seed"]
        if "pivots" in options:
            payload["pivots"] = options["pivots"]
        flags = ["--mode", MODE_LOGPROB, "--operation", "select"]
        if options.get("checkInput"):
            flags.append("--check-input")
    return _call_runner(payload, flags, mode)


def handle_compare_candidates(args: dict[str, Any]) -> dict[str, Any]:
    _check_allowed_keys(args, {"mode", "task", "criteria", "candidate_a", "candidate_b", "images", "ground_truth_note", "options"}, "arguments")
    _check_full_mode(args)
    task, criteria, options = _base(args, MODE_LOGPROB)
    first, second = _check_candidate_pair(args)
    payload = {"task": task, "criteria": criteria, "candidate_a": first, "candidate_b": second}
    _add_full_fields(payload, args)
    if "nEvaluations" in options:
        payload["n_evaluations"] = options["nEvaluations"]
    flags = ["--mode", MODE_LOGPROB, "--operation", "compare"]
    if options.get("checkInput"):
        flags.append("--check-input")
    return _call_runner(payload, flags, MODE_LOGPROB)


def handle_track_progress(args: dict[str, Any]) -> dict[str, Any]:
    _check_allowed_keys(args, {"mode", "task", "criteria", "steps", "operation", "checkpoint_steps", "images", "ground_truth_note", "options"}, "arguments")
    _check_full_mode(args)
    task, criteria, options = _base(args, MODE_LOGPROB)
    steps = _check_steps(args.get("steps"))
    operation = args.get("operation", "track")
    _require(operation in ("track", "progress"), "operation: expected track or progress")
    payload = {"task": task, "criteria": criteria, "steps": steps}
    checkpoints = _check_checkpoint_steps(args.get("checkpoint_steps"))
    if checkpoints is not None:
        payload["checkpoint_steps"] = checkpoints
    _add_full_fields(payload, args)
    if "nEvaluations" in options:
        payload["n_evaluations"] = options["nEvaluations"]
    flags = ["--mode", MODE_LOGPROB, "--operation", operation]
    if options.get("checkInput"):
        flags.append("--check-input")
    return _call_runner(payload, flags, MODE_LOGPROB)


TOOL_HANDLERS: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
    "pi_verify_candidates": handle_verify_candidates,
    "pi_compare_candidates": handle_compare_candidates,
    "pi_track_progress": handle_track_progress,
}

_STEP_SCHEMA = {
    "type": "object",
    "properties": {
        "step": {"type": "integer", "minimum": 1, "maximum": 200},
        "action": {"type": "string", "maxLength": 2_000},
        "command": {"type": "string", "maxLength": 2_000},
        "stdout": {"type": "string", "maxLength": 8_000},
        "stderr": {"type": "string", "maxLength": 8_000},
        "files_changed": {"type": "array", "maxItems": 32, "items": {"type": "string", "maxLength": 400}},
        "images": {"type": "array", "maxItems": 8, "items": {"type": "string"}},
    },
    "additionalProperties": False,
}
_CANDIDATE_SCHEMA = {
    "type": "object",
    "properties": {
        "id": {"type": "string", "maxLength": 64, "pattern": "^[A-Za-z0-9][A-Za-z0-9._-]*$"},
        "label": {"type": "string", "maxLength": 200},
        "trajectory": {"type": "string", "minLength": 1, "maxLength": 48_000},
        "steps": {"type": "array", "minItems": 1, "maxItems": 200, "items": {"oneOf": [{"type": "string", "maxLength": 8_000}, _STEP_SCHEMA]}},
    },
    "required": ["id"],
    "additionalProperties": False,
    "oneOf": [{"required": ["trajectory"]}, {"required": ["steps"]}],
}
_IMAGE_SCHEMA = {
    "oneOf": [
        {"type": "string", "minLength": 1, "maxLength": MAX_IMAGE_REF_CHARS},
        {"type": "array", "maxItems": _F.MAX_IMAGE_BYTES, "items": {"type": "integer", "minimum": 0, "maximum": 255}},
        {"type": "object", "properties": {"base64": {"type": "string", "minLength": 1, "maxLength": MAX_IMAGE_REF_CHARS}}, "required": ["base64"], "additionalProperties": False},
    ]
}
_OPTIONS_SCHEMA = {
    "type": "object",
    "properties": {
        "checkInput": {"type": "boolean"},
        "timeoutSeconds": {"type": "integer", "minimum": 5, "maximum": _R.HARD_MAX_TIMEOUT_SECS},
        "attempts": {"type": "integer", "minimum": 1, "maximum": _R.HARD_MAX_ATTEMPTS},
        "maxCandidates": {"type": "integer", "minimum": 2, "maximum": _R.HARD_MAX_CANDIDATES},
        "nEvaluations": {"type": "integer", "minimum": 1, "maximum": _F.MAX_REPEATS},
        "seed": {"type": "integer"},
        "pivots": {"type": "integer", "minimum": 1, "maximum": 8},
    },
    "additionalProperties": False,
    "description": "Provider endpoints, models, credentials, and headers come from server environment variables, not tool arguments.",
}
_CRITERIA_SCHEMA = {
    "oneOf": [
        {"type": "string", "minLength": 1, "maxLength": 1_024},
        {"type": "array", "minItems": 1, "maxItems": _R.MAX_CRITERIA},
        {"type": "object", "minProperties": 1},
    ]
}
_COMMON_PROPERTIES = {
    "mode": {"type": "string", "enum": list(MODES)},
    "task": {"type": "string", "minLength": 1, "maxLength": _R.MAX_TASK_CHARS},
    "criteria": _CRITERIA_SCHEMA,
    "images": {"type": "array", "maxItems": MAX_IMAGES, "items": _IMAGE_SCHEMA},
    "ground_truth_note": {"type": "string", "maxLength": MAX_TEXT_CHARS},
    "options": _OPTIONS_SCHEMA,
}

TOOLS = [
    {
        "name": "pi_verify_candidates",
        "description": "Read-only bounded candidate selection. Default mode pi-discrete-judge uses structured scorecards; llm-verifier is explicit and never downgrades.",
        "inputSchema": {
            "type": "object",
            "properties": {**_COMMON_PROPERTIES, "candidates": {"type": "array", "minItems": 2, "maxItems": MAX_TOOL_CANDIDATES, "items": _CANDIDATE_SCHEMA}},
            "required": ["task", "candidates"],
            "additionalProperties": False,
        },
    },
    {
        "name": "pi_compare_candidates",
        "description": "Read-only true-logprob pairwise comparison. It returns BLOCKED when endpoint or explicit token-level evidence is unavailable; it never downgrades to pi-discrete-judge.",
        "inputSchema": {
            "type": "object",
            "properties": {**_COMMON_PROPERTIES, "mode": {"type": "string", "const": MODE_LOGPROB}, "candidate_a": _CANDIDATE_SCHEMA, "candidate_b": _CANDIDATE_SCHEMA},
            "required": ["task", "criteria", "candidate_a", "candidate_b"],
            "additionalProperties": False,
        },
    },
    {
        "name": "pi_track_progress",
        "description": "Read-only true-logprob progress scoring for finished checkpoints or a prefix-only progress operation. Missing evidence is BLOCKED.",
        "inputSchema": {
            "type": "object",
            "properties": {**_COMMON_PROPERTIES, "mode": {"type": "string", "const": MODE_LOGPROB}, "steps": {"type": "array", "minItems": 1, "maxItems": _F.MAX_STEPS, "items": {"oneOf": [{"type": "string", "maxLength": 8_000}, _STEP_SCHEMA]}}, "operation": {"type": "string", "enum": ["track", "progress"]}, "checkpoint_steps": {"type": "array", "maxItems": _F.MAX_STEPS, "items": {"type": "integer", "minimum": 1, "maximum": _F.MAX_STEPS}}},
            "required": ["task", "criteria", "steps"],
            "additionalProperties": False,
        },
    },
]
_TOOL_NAMES = tuple(tool["name"] for tool in TOOLS)

INSTRUCTIONS = (
    "Read-only verifier. Reports use exactly SELECTED, OK, INPUT_OK, or BLOCKED. "
    "pi-discrete-judge uses structured discrete scorecards and makes no token-logprob claim. "
    "llm-verifier requires explicit token-level logprob evidence and never downgrades."
)


def _debug(message: str) -> None:
    if os.environ.get("PI_LLM_VERIFIER_MCP_DEBUG"):
        sys.stderr.write(f"{SERVER_NAME}: {message}\n")
        sys.stderr.flush()


def _send(message: dict[str, Any]) -> None:
    # allow_nan=False is a second stdout-safety boundary.
    sys.stdout.write(json.dumps(message, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n")
    sys.stdout.flush()


def _send_result(request_id: Any, result: dict[str, Any]) -> None:
    _send({"jsonrpc": "2.0", "id": request_id, "result": result})


def _send_error(request_id: Any, code: int, message: str, data: dict[str, Any] | None = None) -> None:
    error: dict[str, Any] = {"code": code, "message": _clip(message, 200)}
    if data is not None:
        error["data"] = data
    _send({"jsonrpc": "2.0", "id": request_id, "error": error})


def _initialize(params: Any) -> dict[str, Any]:
    if not isinstance(params, dict):
        raise JsonRpcError(INVALID_PARAMS, "initialize params must be an object", {"reason": "invalid_params"})
    _check_allowed_keys(params, {"protocolVersion", "capabilities", "clientInfo"}, "initialize params")
    requested = params.get("protocolVersion")
    if requested is not None and (not isinstance(requested, str) or len(requested) > 64):
        raise JsonRpcError(INVALID_PARAMS, "protocolVersion must be a bounded string", {"reason": "invalid_protocol_version"})
    version = requested if requested in SUPPORTED_PROTOCOL_VERSIONS else DEFAULT_PROTOCOL_VERSION
    return {
        "protocolVersion": version,
        "capabilities": {"tools": {"listChanged": False}},
        "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
        "instructions": INSTRUCTIONS,
    }


def _tools_list(params: Any) -> dict[str, Any]:
    if not isinstance(params, dict):
        raise JsonRpcError(INVALID_PARAMS, "tools/list params must be an object", {"reason": "invalid_params"})
    _check_allowed_keys(params, {"cursor"}, "tools/list params")
    if "cursor" in params:
        if not isinstance(params["cursor"], str) or len(params["cursor"]) > 256:
            raise JsonRpcError(INVALID_PARAMS, "cursor must be a bounded string", {"reason": "invalid_cursor"})
    return {"tools": TOOLS}


def _tools_call(params: Any) -> dict[str, Any]:
    if not isinstance(params, dict):
        raise JsonRpcError(INVALID_PARAMS, "tools/call params must be an object", {"reason": "invalid_params"})
    _check_allowed_keys(params, {"name", "arguments"}, "tools/call params")
    name = params.get("name")
    if not isinstance(name, str) or not name:
        raise JsonRpcError(INVALID_PARAMS, "params.name must be a non-empty string", {"reason": "invalid_tool_name"})
    handler = TOOL_HANDLERS.get(name)
    if handler is None:
        raise JsonRpcError(INVALID_PARAMS, f"unknown tool {name!r}", {"reason": "unknown_tool", "known_tools": list(_TOOL_NAMES)})
    arguments = params.get("arguments", {})
    if not isinstance(arguments, dict):
        raise JsonRpcError(INVALID_PARAMS, "params.arguments must be an object", {"reason": "invalid_arguments", "tool": name})
    try:
        report = handler(arguments)
    except ToolArgumentError as exc:
        raise JsonRpcError(INVALID_PARAMS, "invalid tool arguments", {"reason": "invalid_arguments", "tool": name, "detail": _clip(exc, MAX_ERROR_CHARS)}) from exc
    encoded = json.dumps(report, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    if len(encoded.encode("utf-8")) > MAX_RUNNER_OUTPUT_BYTES:
        raise JsonRpcError(INTERNAL_ERROR, "verifier report exceeds output bound", {"reason": "output_too_large", "tool": name})
    return {"content": [{"type": "text", "text": encoded}], "isError": False}


# Stable handler names are useful to small offline contract tests.
handle_initialize = _initialize
handle_tools_list = _tools_list
handle_tools_call = _tools_call


def _ping(params: Any) -> dict[str, Any]:
    if not isinstance(params, dict):
        raise JsonRpcError(INVALID_PARAMS, "ping params must be an object", {"reason": "invalid_params"})
    _check_allowed_keys(params, set(), "ping params")
    return {}


_REQUEST_HANDLERS: dict[str, Callable[[Any], dict[str, Any]]] = {
    "initialize": _initialize,
    "ping": _ping,
    "tools/list": _tools_list,
    "tools/call": _tools_call,
}
REQUEST_METHODS = _REQUEST_HANDLERS


def _valid_request_shape(message: dict[str, Any]) -> tuple[bool, Any, str, Any]:
    try:
        _check_allowed_keys(message, {"jsonrpc", "id", "method", "params"}, "JSON-RPC message")
    except ToolArgumentError as exc:
        raise JsonRpcError(INVALID_REQUEST, "unknown JSON-RPC request fields", {"reason": "unknown_fields"}) from exc
    if message.get("jsonrpc") != "2.0" or not isinstance(message.get("method"), str) or not message["method"]:
        raise JsonRpcError(INVALID_REQUEST, "request must contain jsonrpc=2.0 and a method", {"reason": "invalid_request"})
    notification = "id" not in message
    request_id = message.get("id")
    if not notification and (request_id is None or isinstance(request_id, bool) or not isinstance(request_id, (str, int, float))):
        raise JsonRpcError(INVALID_REQUEST, "request id must be a non-null string or number", {"reason": "invalid_request_id"})
    params = message.get("params", {})
    if params is None:
        params = {}
    if not isinstance(params, dict):
        raise JsonRpcError(INVALID_PARAMS, "params must be an object", {"reason": "invalid_params"})
    return notification, request_id, message["method"], params


def serve() -> int:
    initialized = False
    initialize_seen = False
    while True:
        line = sys.stdin.readline()
        if not line:
            break
        if len(line.encode("utf-8", errors="replace")) > MAX_MESSAGE_BYTES:
            _send_error(None, MESSAGE_TOO_LARGE, "inbound message exceeds size bound", {"reason": "message_too_large", "limit_bytes": MAX_MESSAGE_BYTES})
            continue
        if not line.strip():
            continue
        try:
            message = json.loads(line, parse_constant=_reject_constant)
        except (ValueError, TypeError) as exc:
            _send_error(None, PARSE_ERROR, f"parse error: {exc}", {"reason": "invalid_json"})
            continue
        if not isinstance(message, dict):
            _send_error(None, INVALID_REQUEST, "JSON-RPC message must be an object", {"reason": "not_an_object"})
            continue
        try:
            notification, request_id, method, params = _valid_request_shape(message)
        except JsonRpcError as exc:
            # A malformed notification has no response by JSON-RPC rules.
            if "id" not in message:
                continue
            _send_error(message.get("id") if isinstance(message.get("id"), (str, int, float)) and not isinstance(message.get("id"), bool) else None, exc.code, exc.message, exc.data)
            continue
        if notification:
            if method == "notifications/initialized":
                if initialize_seen:
                    initialized = True
                    _debug("client completed initialization")
                else:
                    _debug("ignored initialized notification before initialize")
            else:
                _debug(f"ignored notification {method}")
            continue
        if method not in _REQUEST_HANDLERS:
            _send_error(request_id, METHOD_NOT_FOUND, f"method not found: {method}", {"reason": "unknown_method", "method": method})
            continue
        if method == "initialize":
            if initialize_seen:
                _send_error(request_id, INVALID_REQUEST, "initialize may only be called once", {"reason": "already_initialized"})
                continue
        elif not initialized:
            _send_error(request_id, NOT_INITIALIZED, "call initialize and notifications/initialized first", {"reason": "not_initialized"})
            continue
        try:
            result = _REQUEST_HANDLERS[method](params)
        except JsonRpcError as exc:
            _send_error(request_id, exc.code, exc.message, exc.data)
            continue
        except ToolExecutionError as exc:
            _send_error(request_id, INTERNAL_ERROR, f"verifier tool failed: {exc.detail}", {"reason": exc.reason})
            continue
        except ToolArgumentError as exc:
            _send_error(request_id, INVALID_PARAMS, "invalid parameters", {"reason": "invalid_params", "detail": _clip(exc, MAX_ERROR_CHARS)})
            continue
        except Exception as exc:  # fail closed without leaking exception data
            _send_error(request_id, INTERNAL_ERROR, f"internal error: {type(exc).__name__}", {"reason": "internal_error"})
            continue
        if method == "initialize":
            initialize_seen = True
        _send_result(request_id, result)
    return 0


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args == ["--version"]:
        sys.stdout.write(json.dumps({"name": SERVER_NAME, "version": SERVER_VERSION}, separators=(",", ":")) + "\n")
        return 0
    if args:
        sys.stderr.write(f"usage: {os.path.basename(sys.argv[0])} [--version]\n")
        return 2
    return serve()


if __name__ == "__main__":
    raise SystemExit(main())
