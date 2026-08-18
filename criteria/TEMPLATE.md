# Verifier Criteria

<!-- Comments are stripped before prompting. Keep this file as a private authoring template. -->

## Ground Truth Note

<!-- Optional note shown on every comparison. Prefer observed command output over narration. -->
Do not trust unsupported claims of success; use observed evidence.

## Criteria

<!-- Add narrow, independently scorable criteria. Pin stable IDs with {#id}. -->

### Final Answer Correctness {#correctness}

Compare the trajectory's final result with the task. Reward only claims supported by observed output and penalize omissions or contradictions.

### Empirical Verification {#verification}

Reward commands that reproduce the issue, verify the fix, and report raw output. Ignore confidence or effort without evidence.
