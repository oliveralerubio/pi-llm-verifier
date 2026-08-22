---
name: pi-llm-verifier
description: Use bounded, read-only candidate verification, comparison, and progress scoring with explicit discrete-judge and true-logprob mode boundaries.
license: MIT
---

# LLM-as-a-Verifier contract

This skill is a portable contract for an evidence-first verifier. It does not
assume a particular agent host, CLI, provider, or automatic plugin discovery.
The implementation must return exactly one of these statuses:

- `SELECTED`: a candidate was selected after the requested evidence and
  arbitration gates passed.
- `OK`: a comparison or progress operation completed with the required
  evidence.
- `INPUT_OK`: bounded input validation completed without dispatching a judge.
- `BLOCKED`: required configuration, evidence, validation, or arbitration was
  insufficient. A blocker is a safe result, never a winner.

## Explicit modes

- `pi-discrete-judge` means structured discrete scorecards and tournament
  evidence. It is not token-logprob scoring and must not claim parity with a
  true-logprob verifier.
- `llm-verifier` means true token-level logprob scoring over the A–T scale.
  It requires an endpoint that returns valid score-token logprob evidence. A
  missing endpoint, missing evidence, malformed evidence, or transport failure
  is `BLOCKED`; it must never silently downgrade to `pi-discrete-judge`.

Keep the mode and status in every report. Do not reinterpret a report from one
mode as a report from the other. A report with `BLOCKED` must retain its
`block_reason` and must not be retried through a weaker route.

## Evidence and safety

Judge only the supplied task, criteria, candidate trajectories, structured
steps, and attached evidence. Distinguish agent narration from observed
stdout/stderr, and never invent commands, files, test results, or screenshots.

The verifier is read-only: it must not edit, stage, commit, push, merge,
deploy, or mutate the reviewed repository. Bound candidates, prompts, images,
steps, subprocesses, response sizes, and history. Keep credentials in the
host environment only; never place secrets in tool arguments, prompts,
manifests, reports, or logs. Fail closed on unknown or malformed inputs.

## Operations

Use the host's bounded equivalents for candidate selection, pairwise
comparison, and progress. Progress scoring uses the opposite direction from
pairwise reward: `A` means no progress and `T` means complete progress. Treat
all returned reports as bounded evidence about the supplied record, not as
proof beyond it.
