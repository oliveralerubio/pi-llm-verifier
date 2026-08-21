# Security Policy

## Scope

The verifier handles agent trajectories, command output, screenshots, and
provider credentials. Treat all of those as sensitive by default.

## Reporting a vulnerability

Please do not open a public issue for a suspected credential leak, sandbox
escape, prompt exfiltration, or unsafe repository mutation. Contact the
repository owner privately through the GitHub security advisory mechanism.

Do not include live secrets or private trajectory data in a report. Replace
secrets with `[REDACTED]` and provide a minimal reproducible fixture.

## Package and use boundary

The package surface is `plugin.json`, `mcp.json`,
`bin/pi-llm-verifier-mcp.py`, `bin/pi-llm-verifier.py`, and
`skills/pi-llm-verifier/SKILL.md`; Pi-only routing remains in
`agents/llm-verifier.md`. Native Pi users load the extension and skill
explicitly:

```bash
pi --extension /absolute/path/to/extensions/llm-as-a-verifier.ts \
   --skill /absolute/path/to/skills/pi-llm-verifier
```

Agent Plugins hosts consume `plugin.json`/`mcp.json` and launch the declared
stdio command with `${PLUGIN_ROOT}` cwd. A local package smoke is:

```bash
python3 bin/validate_plugin_package.py
./bin/pi-llm-verifier-mcp.py
```

Pi does not claim automatic `plugin.json` discovery; use explicit flags or a
supported `pi install /absolute/path/to/this/repository` path.

## Design expectations

- Input secrets are rejected before provider dispatch where possible.
- Reports and audit artifacts redact secret-shaped values.
- HTTP mode requires explicit provider configuration and fails closed when
  logprob evidence is unavailable.
- URL image fetching requires explicit opt-in and is bounded.
- The reviewed repository is never modified by this extension, runner, or MCP server.
- The Agent Plugins package is read-only. `mcp.json` declares only a stdio
  server with a `./` package-relative command and `${PLUGIN_ROOT}` cwd;
  package validation rejects absolute paths, `../` escapes, and symlinked
  targets outside the package.
- MCP stdout is JSON-RPC-only. Diagnostics go to stderr, and notifications do
  not receive responses. Tool calls have bounded arguments, subprocesses,
  temporary files, and reports.
- `llm-verifier` is a separate true-logprob mode. Missing endpoint or missing
  or invalid logprob evidence returns `BLOCKED`; it is never downgraded to
  `pi-discrete-judge`.
- Credentials are host-environment configuration (`PI_VERIFIER_LLM_*` and the
  deliberate discrete route variables), not package files or tool arguments.
  Do not place real values in `plugin.json`, `mcp.json`, skills, prompts,
  reports, logs, or tests.
