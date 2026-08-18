# Pi LLM Verifier Integration

## Goal
Build a small, auditable global Pi integration inspired by https://github.com/llm-as-a-verifier/llm-as-a-verifier.

## Scope
- `extensions/llm-as-a-verifier.ts`: Pi extension exposing an `llm_verify_candidates` tool.
- `bin/pi-llm-verifier.py`: local runner implementing a discrete-score pivot tournament over candidate trajectories, using GLM, Agy, and Luna through explicit non-interactive CLIs.
- `agents/llm-verifier.md`: read-only Pi agent role. It must explicitly require an Agy independent pass.
- `tests/`: deterministic tests with subprocess mocks. No real API calls in unit tests.
- `README.md`: installation, usage, model routing, limitations, and safety.

## Required routing
- GLM: `zai/glm-5.3` with `xhigh`, independent first-pass verifier.
- Agy: `/root/.local/bin/agy --model 'Gemini 3.7 Flash (High)'`, independent adversarial verifier. The model label already selects the High reasoning tier; do not add `--effort high`.
- Luna: `openai-codex/gpt-5.6-luna` with `xhigh`, final arbiter.
- Never silently fall back across these roles. A missing/invalid verifier result is a blocker, not a passing score.

## Truthfulness boundary
The upstream library uses token-level logprobs. Pi's hosted Luna/GLM CLI routes do not expose a documented logprob interface. Implement the same evidence-first and pivot-tournament structure with structured discrete scores, and label the mode `pi-discrete-judge`, never claim logprob parity.

## Safety
- Read-only verifier. Never modify the reviewed repository.
- No secrets in prompts, reports, or logs.
- Use private temporary directories with restrictive permissions.
- Bound candidates, prompt sizes, subprocess timeouts, and output sizes.
- Validate JSON schema and score ranges strictly.
- Require GLM and Agy evidence before Luna arbitration.
- If the final arbiter fails or disagrees materially, return `BLOCKED` rather than selecting automatically.
- No automatic merge, push, deployment, or cron changes.
- Keep all tests deterministic with fake subprocesses.

## Verification
Run:
- `python3 -m pytest -q tests` or the repository's available Python test runner.
- `python3 -m py_compile bin/pi-llm-verifier.py`.
- TypeScript/runtime smoke through Pi with `-e` against a fixture task.
- `git diff --check` and inspect the final diff.

Do not commit or push from the implementation agent. Leave the worktree with only intended files.
