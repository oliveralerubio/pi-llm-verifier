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
- Keep `plugin.json`, `mcp.json`, and `skills/pi-llm-verifier/SKILL.md`
  portable and dependency-free. Agent Plugins standardizes package/component
  discovery, not verifier semantics. Keep Pi-only model/routing fields in
  `agents/llm-verifier.md`.
- The MCP wrapper must remain stdio-only, reuse `bin/pi-llm-verifier.py`, keep
  stdout JSON-RPC-only, enforce package path containment, and fail closed on
  missing or invalid true-logprob evidence without mode downgrade.

## Package layout and local use

The package entry points are `plugin.json`, `mcp.json`,
`skills/pi-llm-verifier/SKILL.md`, `bin/pi-llm-verifier-mcp.py`, and the shared
runner `bin/pi-llm-verifier.py`. Pi's native integration is loaded explicitly:

```bash
pi --extension /absolute/path/to/extensions/llm-as-a-verifier.ts \
   --skill /absolute/path/to/skills/pi-llm-verifier
# Or use the Pi version's supported local package install path:
pi install /absolute/path/to/this/repository
```

Pi does not automatically discover this package from `plugin.json`. Agent
Plugins hosts consume the manifests and resolve the MCP command relative to
`${PLUGIN_ROOT}`. Credentials belong in the host environment only; never add
an API key or provider header to `mcp.json` or tool arguments.

## Checks

Run these before opening a pull request:

```bash
python3 bin/validate_plugin_package.py
python3 -m pytest -q tests
python3 -m py_compile bin/*.py
node --experimental-strip-types tests/smoke_extension.mjs
git diff --check
```

New provider behavior must have deterministic tests using mocks or a local
fixture. Do not require live API access in CI. Do not commit, push, merge, or
deploy from a development run.
