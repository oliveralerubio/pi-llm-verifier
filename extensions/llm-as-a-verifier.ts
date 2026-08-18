/**
 * llm-as-a-verifier — Pi extension exposing the `llm_verify_candidates` tool.
 *
 * Bridges Pi to `bin/pi-llm-verifier.py`, a read-only "pi-discrete-judge"
 * pivot tournament over candidate trajectories with fixed routing:
 *
 *   - GLM  zai/glm-5.3 @ xhigh                (independent first pass)
 *   - Agy  "Gemini 3.7 Flash (High)"          (independent adversarial pass)
 *   - Luna openai-codex/gpt-5.6-luna @ xhigh  (final arbiter)
 *
 * There is no silent fallback between roles. Missing/invalid GLM or Agy
 * evidence blocks Luna arbitration, and arbiter failure or material
 * disagreement yields status BLOCKED, never an automatic selection.
 *
 * Safety: the tool is read-only with respect to the reviewed repository. The
 * only writes are a private 0600 temp file holding the input payload for the
 * runner (deleted immediately after) plus the runner's own private temp dir.
 * Verifier command templates can be overridden via PI_VERIFIER_{GLM,AGY,LUNA}_CMD
 * (primarily for tests and audit plumbing); they never change the routing
 * semantics. The mode is discrete structured scoring — token-level logprob
 * parity is NOT claimed.
 */

import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";
import { mkdtemp, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join, dirname } from "node:path";
import { fileURLToPath } from "node:url";

const TOOL_NAME = "llm_verify_candidates";
/** Hard outer wall-clock cap for the extension, independent of per-CLI limits. */
const MAX_EXEC_TIMEOUT_MS = 30 * 60 * 1000;
/** Report text sent back to the model is bounded. */
const MAX_REPORT_CHARS = 60_000;

function resolveRunnerPath(): string {
  const override = process.env.PI_LLM_VERIFIER_BIN;
  if (override && override.trim()) return override;
  const here = dirname(fileURLToPath(import.meta.url));
  // extensions/llm-as-a-verifier.ts -> bin/pi-llm-verifier.py
  return join(here, "..", "bin", "pi-llm-verifier.py");
}

function truncate(text: string, limit: number): string {
  if (text.length <= limit) return text;
  return text.slice(0, limit) + "\n…[report truncated by extension]";
}

interface VerifyCandidatesParams {
  task: string;
  criteria?: string[];
  candidates: Array<{ id: string; label?: string; trajectory: string }>;
  options?: {
    timeoutSeconds?: number;
    attempts?: number;
    maxCandidates?: number;
    auditDir?: string;
    checkInput?: boolean;
  };
}

export default function llmVerifierExtension(pi: ExtensionAPI): void {
  pi.registerTool({
    name: TOOL_NAME,
    label: "LLM verify candidates",
    description:
      "Run the read-only pi-discrete-judge pivot tournament over candidate " +
      "trajectories: an independent GLM first pass, an independent Agy " +
      "adversarial pass, then Luna arbitration. Returns a JSON report with " +
      "status SELECTED or BLOCKED. BLOCKED is a valid outcome and must be " +
      "reported, never retried into a selection. Uses discrete structured " +
      "scores; no logprob parity is claimed.",
    promptSnippet:
      "Verify candidate trajectories with the GLM+Agy+Luna discrete-judge tournament",
    promptGuidelines: [
      "Use llm_verify_candidates when asked to compare or verify candidate " +
        "trajectories/changes against a task instead of judging them yourself.",
      "Treat llm_verify_candidates status BLOCKED as final: report the " +
        "block_reason and do not pick a winner on your own.",
    ],
    // Plain JSON Schema (TypeBox-equivalent) so the extension stays
    // dependency-free and loadable from any Pi checkout.
    parameters: {
      type: "object",
      properties: {
        task: {
          type: "string",
          description:
            "The task the candidate trajectories claim to accomplish (verbatim).",
        },
        criteria: {
          type: "array",
          items: { type: "string" },
          description: "Optional explicit success criteria (max 12).",
        },
        candidates: {
          type: "array",
          description:
            "2-6 candidate trajectories to compare (max 8 with options.maxCandidates).",
          items: {
            type: "object",
            properties: {
              id: {
                type: "string",
                description:
                  "Stable candidate id matching ^[A-Za-z0-9][A-Za-z0-9._-]*$ (max 64 chars).",
              },
              label: { type: "string", description: "Optional human label." },
              trajectory: {
                type: "string",
                description:
                  "What was done: approach, commands, checks, results, evidence. " +
                  "No secrets. Bounded by the runner (default 24000 chars).",
              },
            },
            required: ["id", "trajectory"],
          },
        },
        options: {
          type: "object",
          properties: {
            timeoutSeconds: {
              type: "number",
              description: "Per CLI call timeout (default 600, cap 1800).",
            },
            attempts: {
              type: "number",
              description: "Max attempts per CLI call (default 2, cap 3).",
            },
            maxCandidates: {
              type: "number",
              description: "Candidate bound (default 6, cap 8).",
            },
            auditDir: {
              type: "string",
              description:
                "Optional directory to persist the runner's redacted audit files.",
            },
            checkInput: {
              type: "boolean",
              description:
                "Validate input (schema, bounds, secrets) without calling any verifier CLI.",
            },
          },
        },
      },
      required: ["task", "candidates"],
    } as const,

    async execute(_toolCallId, params, signal, onUpdate, _ctx) {
      const args = params as VerifyCandidatesParams;
      const runner = resolveRunnerPath();

      const payload = {
        task: args.task,
        criteria: args.criteria ?? [],
        candidates: args.candidates.map((candidate) => ({
          id: candidate.id,
          label: candidate.label ?? candidate.id,
          trajectory: candidate.trajectory,
        })),
      };

      const argv = [runner, "--input"];
      // Placeholder is replaced below once the temp input path exists.
      const flags: string[] = [];
      const options = args.options ?? {};
      if (options.timeoutSeconds !== undefined)
        flags.push("--timeout", String(Math.trunc(options.timeoutSeconds)));
      if (options.attempts !== undefined)
        flags.push("--attempts", String(Math.trunc(options.attempts)));
      if (options.maxCandidates !== undefined)
        flags.push("--max-candidates", String(Math.trunc(options.maxCandidates)));
      if (options.auditDir) flags.push("--audit-dir", options.auditDir);
      if (options.checkInput) flags.push("--check-input");

      const python = process.env.PI_LLM_VERIFIER_PYTHON || "python3";

      let workdir: string | undefined;
      try {
        workdir = await mkdtemp(join(tmpdir(), "pi-llm-verifier-ext-"));
        const inputPath = join(workdir, "input.json");
        // Private, restrictive: readable only by this user.
        await writeFile(inputPath, JSON.stringify(payload), { mode: 0o600 });

        onUpdate?.({
          content: [
            {
              type: "text",
              text: `Running ${TOOL_NAME}: ${payload.candidates.length} candidate(s), GLM pass then Agy pass then Luna arbitration…`,
            },
          ],
          details: { stage: "started" },
        });

        const result = await pi.exec(
          python,
          [...argv, inputPath, ...flags],
          { signal, timeout: MAX_EXEC_TIMEOUT_MS },
        );

        const stdout = result.stdout ?? "";
        let report: unknown;
        try {
          report = JSON.parse(stdout);
        } catch {
          throw new Error(
            `pi-llm-verifier produced unparseable output ` +
              `(exit ${result.code}): ${stdout.slice(0, 500)}`,
          );
        }
        const status = (report as { status?: string }).status;
        if (status !== "SELECTED" && status !== "BLOCKED" && status !== "INPUT_OK") {
          throw new Error(
            `pi-llm-verifier returned unknown status ${JSON.stringify(status)}`,
          );
        }
        if (result.code !== 0 && result.code !== 3) {
          // Runner-level failure (not a verdict): signal a tool error.
          throw new Error(
            `pi-llm-verifier exited ${result.code}: ${(result.stderr || "").slice(0, 500)}`,
          );
        }

        return {
          content: [
            { type: "text", text: truncate(JSON.stringify(report, null, 2), MAX_REPORT_CHARS) },
          ],
          details: { report },
        };
      } finally {
        if (workdir) {
          await rm(workdir, { recursive: true, force: true }).catch(() => {});
        }
      }
    },
  });
}
