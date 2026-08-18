# Full-fidelity implementation contract

## Objective

Turn this Pi integration into a public, open-source adapter that reproduces the reusable machinery of the upstream `llm-as-a-verifier` project, while keeping the existing Pi-native GLM/Agy/Luna mode safe and fail-closed.

Reference snapshot: `/tmp/llm-as-a-verifier-inspect-2` at commit `115de305f23ed89bc42e86e010853c40059f3f7d`.

Do not copy the upstream repository wholesale. Implement compatible behavior in this repository, with a dependency-light CLI and Pi extension.

## Required architecture

Keep two explicit modes:

1. `pi-discrete-judge` remains the default Pi-native mode. It uses the fixed GLM, Agy, and Luna CLI roles, structured discrete scorecards, and the existing fail-closed safety contract. Do not weaken or remove it.
2. `llm-verifier` is the full-fidelity mode. It uses a configured OpenAI-compatible HTTP endpoint that must expose token-level logprobs. If that endpoint is not configured, return a machine-readable blocker. Never silently fall back from logprob mode to discrete mode.

The report must identify the mode and whether true logprob scoring was used.

## Full-fidelity features that must be implemented

### 1. Fine-grained reward and real logprobs

Implement the upstream A-T, 20-level score-token scale and expected-value extraction:

- `A` is the highest pairwise score, `T` the lowest.
- Accept uppercase/lowercase score tokens.
- Read the probability distribution from `top_logprobs` at the score-token position.
- Handle tokenization variants such as `A`, ` A`, `>A`, and fused tag/letter tokens.
- Normalize the expectation to `[0, 1]`.
- Fall back to literal tagged text only when logprob data is absent in a response. The report must mark that fallback and must not call it true logprob parity.
- Reject malformed or missing score evidence in strict mode rather than silently creating a passing result.

The HTTP request must use an OpenAI-compatible chat-completions shape with `logprobs=true` and `top_logprobs=20`. Endpoint, API key, model, timeout, and extra headers must be configurable through environment variables or explicit CLI arguments. Do not log secrets.

### 2. Pairwise `compare`

Expose a full-fidelity compare operation that accepts:

- task/problem;
- candidate A and candidate B trajectories;
- criteria in all upstream-compatible forms: mapping, list of strings, list of criterion objects, criteria Markdown path/name;
- optional ground-truth note;
- repeated evaluations;
- optional images;
- verifier model and cache configuration.

Return both candidate rewards, per-criterion/per-repeat evidence, token usage, and cache statistics.

### 3. Exact probabilistic pivot tournament

Implement the upstream algorithm, not the current all-candidate comparison approximation:

1. Seeded random Hamiltonian ring pass.
2. Every candidate appears once in slot A and once in slot B around the ring.
3. Select the top `k` pivots by ring-pass normalized preference.
4. Score non-pivot-versus-pivot pairs and pivot-versus-pivot pairs only.
5. Use Bradley-Terry soft wins from the two fine-grained rewards.
6. Aggregate win mass/count and select the highest normalized score.
7. Alternate A/B prompt slots across repeated evaluations and map scores back to candidate identity.
8. Report ring pairs, selected pivots, pivot pairs, total comparisons, ranking, scores, seed, and parameters.
9. Use a persistent JSON cache keyed by criterion/task/pair/repeat. Cached comparisons must not call the backend.
10. Warm one request per distinct prompt prefix before fanning out the remaining requests when concurrency is enabled. Keep criterion-specific text at the prompt tail to preserve prefix sharing.

Implement the same pair-count formula: `N + k(N-k) + k*(k-1)/2` before criteria/repeat multiplication.

### 4. Criteria loader

Implement the upstream Markdown criteria contract:

- strip HTML comments before prompting;
- parse optional `## Ground Truth Note`;
- parse `## Criteria` and `### Criterion Name` sections;
- support explicit `{#id}` anchors;
- slug IDs and de-duplicate them deterministically;
- support criteria names, filesystem paths, mappings, strings, and criterion dictionaries;
- fail clearly when no criteria or empty instructions are present;
- include a bundled `criteria/TEMPLATE.md`.

### 5. Offline and online progress tracking

Implement both:

- `track`: score selected checkpoints of a finished trajectory in one request per repeat, returning checkpoint indices, mean scores, per-repeat scores, and final score.
- `ProgressTracker`: maintain only the prefix seen so far. Each update must score the current prefix without exposing future steps. It must support task-context images and per-step images, and retain image markers/history for later updates.

Expose these through the CLI and Pi extension. The extension must provide a safe in-process tracker lifecycle (`create`, `update`, `result`, `drop`) with bounded tracker count and bounded history.

Use the progress scale from the upstream project: A is no progress and T is complete. Do not confuse it with pairwise reward direction.

### 6. Multimodal input

Support images as:

- local file paths;
- HTTP(S) URLs;
- raw bytes/base64 JSON values.

Detect PNG/JPEG/GIF/WebP MIME types from magic bytes, bound image size, attach images in order to the OpenAI-compatible request, and include explicit markers in trajectory text. Reject unsupported or oversized images before a verifier call. Do not fetch arbitrary URLs without the documented opt-in flag.

### 7. Structured observed evidence

The Pi tool must accept either the existing trajectory string or structured steps such as:

```json
{
  "step": 1,
  "action": "run tests",
  "command": "python -m pytest -q",
  "stdout": "8 passed",
  "stderr": "",
  "files_changed": ["src/example.py"],
  "images": ["/path/to/screenshot.png"]
}
```

Format structured steps into explicit action/command/output sections before verification. Preserve raw observed output separately from agent narration. Bound every field. This is the mechanism that closes the previous evidence-capture gap. Do not claim automatic capture of Pi internals unless the extension actually receives them.

### 8. Token accounting and cache reporting

Implement process/run token accounting for input, cached input, uncached input, output, reasoning tokens, call count, and cache-hit rate when the backend reports usage. Include a stable usage block in full-fidelity reports. Do not fabricate values when the provider omits them.

### 9. Pi extension surface

Keep `llm_verify_candidates` and add full-fidelity operations without breaking existing callers:

- `llm_compare_candidates`;
- `llm_track_progress`;
- `llm_progress_tracker` with `create`, `update`, `result`, and `drop` operations.

All tools must return bounded JSON reports. `BLOCKED` is a valid result, not an exception masquerading as a winner. The full-fidelity tools must make mode selection explicit and must not silently downgrade.

### 10. Tests and documentation

Add deterministic tests for:

- score-token expectation from mocked logprob distributions;
- tokenization variants and strict missing-score behavior;
- OpenAI-compatible HTTP request construction using a local fake server or mocked transport;
- criteria loading and ID stability;
- exact ring/pivot pair selection and count formula;
- alternating slots and persistent cache hits;
- prefix warm ordering;
- offline progress and online prefix-only progress;
- image MIME detection, size bounds, and opt-in URL behavior;
- structured evidence formatting and bounds;
- token usage accounting;
- extension registration and all tool operations;
- regression coverage for every existing discrete-judge test.

Update README with:

- exact feature matrix versus upstream;
- setup for a logprob-capable endpoint;
- examples for select/compare/track/progress;
- Pi installation and extension usage;
- security/privacy boundaries;
- explicit statement that Pi-hosted CLI routes remain discrete mode;
- MIT license, citation, and contribution guidance.

Run all available tests, py_compile, TypeScript/runtime smoke, and `git diff --check`. Do not commit, push, or publish from the Pi implementation run.
