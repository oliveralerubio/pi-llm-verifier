# Contributing

Thank you for improving Pi LLM-as-a-Verifier.

## Development rules

- Keep the implementation dependency-light and stdlib-first.
- Preserve the separate `pi-discrete-judge` and true-logprob `llm-verifier` modes.
- Never silently downgrade a missing logprob backend to discrete scoring.
- Keep reviewed repositories read-only. The verifier must not mutate, stage,
  commit, push, merge, or deploy reviewed work.
- Do not include API keys, tokens, credentials, private trajectories, or
  generated artifacts in patches.

## Checks

Run these before opening a pull request:

```bash
python3 -m pytest -q tests
python3 -m py_compile bin/pi-llm-verifier.py bin/pi_llm_verifier_full.py
node --experimental-strip-types tests/smoke_extension.mjs
git diff --check
```

New provider behavior must have deterministic tests using mocks or a local
fixture. Do not require live API access in CI.
