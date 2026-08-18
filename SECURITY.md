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

## Design expectations

- Input secrets are rejected before provider dispatch where possible.
- Reports and audit artifacts redact secret-shaped values.
- HTTP mode requires explicit provider configuration and fails closed when
  logprob evidence is unavailable.
- URL image fetching requires explicit opt-in and is bounded.
- The reviewed repository is never modified by this extension.
