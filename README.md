# Pi LLM-as-a-Verifier

A bounded, read-only Pi integration inspired by [LLM-as-a-Verifier](https://github.com/llm-as-a-verifier/llm-as-a-verifier).

This integration deliberately uses the mode `pi-discrete-judge`. The upstream library computes fine-grained rewards from token-level logprobs. Pi's hosted Luna and GLM CLI routes do not expose a documented logprob interface, so this adapter uses strict structured discrete comparisons instead. It does **not** claim logprob parity.

## Routing

Every non-check run requires all three independent roles:

1. **GLM**: `zai/glm-5.3`, `xhigh`, first-pass pivot comparisons.
2. **Agy**: `Gemini 3.7 Flash (High)` via `/root/.local/bin/agy`, adversarial pivot comparisons. The model label selects the High tier. Do not add `--effort high`.
3. **Luna**: `openai-codex/gpt-5.6-luna`, `xhigh`, final arbiter.

There is no silent fallback. Missing or invalid GLM/Agy evidence, an unavailable arbiter, material disagreement, or insufficient arbiter confidence returns `BLOCKED`, never an automatic winner.

## Files

- `extensions/llm-as-a-verifier.ts`: Pi extension exposing `llm_verify_candidates`.
- `bin/pi-llm-verifier.py`: stdlib-only verifier runner and CLI.
- `agents/llm-verifier.md`: read-only Pi role. It explicitly requires the independent Agy pass.
- `tests/`: deterministic unit, end-to-end, and extension smoke tests. No real model calls.

## Install into global Pi

From this integration directory, back up the target files, then copy only the intended artifacts:

```bash
set -eu
stamp=$(date -u +%Y%m%dT%H%M%SZ)
backup="$HOME/.pi/agent/backups/pi-llm-verifier-$stamp"
mkdir -p "$backup"
for path in extensions/llm-as-a-verifier.ts bin/pi-llm-verifier.py agents/llm-verifier.md; do
  target="$HOME/.pi/agent/$path"
  if [ -e "$target" ]; then
    mkdir -p "$backup/$(dirname "$path")"
    cp -p "$target" "$backup/$path"
  fi
done
mkdir -p "$HOME/.pi/agent/extensions" "$HOME/.pi/agent/bin" "$HOME/.pi/agent/agents"
cp -p extensions/llm-as-a-verifier.ts "$HOME/.pi/agent/extensions/llm-as-a-verifier.ts"
cp -p bin/pi-llm-verifier.py "$HOME/.pi/agent/bin/pi-llm-verifier.py"
chmod 0755 "$HOME/.pi/agent/bin/pi-llm-verifier.py"
cp -p agents/llm-verifier.md "$HOME/.pi/agent/agents/llm-verifier.md"
```

Pi can load the extension explicitly for a smoke test:

```bash
pi -e "$HOME/.pi/agent/extensions/llm-as-a-verifier.ts" \
  --no-session --no-tools --mode json -p 'Describe the llm_verify_candidates tool.'
```

The normal global extension discovery can be enabled separately with Pi's extension settings. This integration does not edit Pi settings or install packages automatically.

## CLI input

Input is a JSON object with two to six candidates by default:

```json
{
  "task": "Fix the flaky login test without weakening assertions.",
  "criteria": ["The root cause is addressed", "Tests are run and evidence is reported"],
  "candidates": [
    {"id": "glm-run", "label": "GLM run", "trajectory": "...redacted evidence..."},
    {"id": "luna-run", "label": "Luna run", "trajectory": "...redacted evidence..."}
  ]
}
```

Run input validation without model calls:

```bash
python3 bin/pi-llm-verifier.py --input candidates.json --check-input
```

Run the full tournament:

```bash
python3 bin/pi-llm-verifier.py --input candidates.json
```

The command emits one JSON report to stdout and uses exit code `0` for `SELECTED`, `3` for a valid `BLOCKED` verdict, and a non-verdict error code for malformed invocation/runtime failure. Optional `--audit-dir DIR` stores redacted per-call audit files with restrictive permissions outside the reviewed repository.

For deterministic tests or an explicitly controlled audit harness, command templates can be overridden with `PI_VERIFIER_GLM_CMD`, `PI_VERIFIER_AGY_CMD`, and `PI_VERIFIER_LUNA_CMD`. These are argv templates, not shell scripts. Overrides do not change the required three-role semantics.

The extension also applies a hard 30-minute outer wall-clock cap, independent of the runner's per-CLI timeout and the caller's abort signal.

## Safety boundaries

- The runner never edits, stages, commits, pushes, merges, deploys, or changes the reviewed repository.
- Candidate input, prompts, outputs, and audit material are bounded and checked for common secret-shaped values. A secret-shaped input blocks the run instead of being sent to a model.
- Temporary working directories are private and removed after each run. Audit copies are redacted and written `0600`.
- JSON response schemas and score ranges are validated strictly.
- Agy evidence is mandatory and independent. Agy failure is a blocker, not permission to use GLM twice.
- Luna sees only validated GLM/Agy evidence and can confirm one candidate or disagree. Disagreement is `BLOCKED`.
- A `BLOCKED` result must be reported as blocked. It must not be retried into a selection by the calling agent.

## Tests

```bash
python3 -m py_compile bin/pi-llm-verifier.py tests/fixtures/fake_cli.py
python3 -m pytest -q tests
git diff --check
```

The tests replace every verifier CLI with a deterministic fixture and make no network calls. The extension smoke uses Node's built-in TypeScript stripping when available.

## Upstream relationship

The upstream project remains the reference for the probabilistic pivot-tournament and fine-grained logprob approach. This Pi adapter borrows the evidence-first ranking shape and failure discipline, but its discrete judge is a compatibility layer for Pi's available hosted model interfaces, not a reimplementation of upstream logprob scoring.
