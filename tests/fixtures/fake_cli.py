#!/usr/bin/env python3
"""Deterministic fake verifier CLI for pi-llm-verifier tests.

Emulates the GLM / Agy / Luna non-interactive CLI routes from canned scenario
state derived from the prompt itself. It NEVER performs a network or API
call; the whole point is deterministic subprocess mocking for the runner.

Usage (the runner appends the prompt as the final argv element):
    python3 fake_cli.py --role <glm|agy|luna> "<prompt>"

Behavior knobs come from the environment:
    FAKE_SCENARIO  scenario name (default "agree")
    FAKE_TOUCH     append "role:stage" to this file on every invocation
    FAKE_FLAKY_FILE  role=agy stage=scorecards fails once (file created),
                     then succeeds on retry
"""

from __future__ import annotations

import json
import os
import re
import sys

CANDIDATE_RE = re.compile(r"^### CANDIDATE ([A-Za-z0-9._-]+)", re.MULTILINE)
PIVOT_RE = re.compile(r"^PIVOT\n([A-Za-z0-9._-]+)", re.MULTILINE)
ROSTER_RE = re.compile(r"^CANDIDATE ROSTER\n(.+)$", re.MULTILINE)


def candidate_ids(prompt: str, stage: str) -> list[str]:
    """Candidate roster for the current stage, in prompt order."""
    if stage == "arbiter":
        match = ROSTER_RE.search(prompt)
        if match:
            return [item.strip() for item in match.group(1).split(",") if item.strip()]
        return []
    return CANDIDATE_RE.findall(prompt)


def die(message: str) -> None:
    print(message)
    raise SystemExit(0)


def ranking_for(role: str, scenario: str, ids: list[str]) -> list[str]:
    """Deterministic quality ranking, best first."""
    if scenario == "diverge_then_confirm":
        if role == "agy" and len(ids) >= 2:
            return [ids[1], ids[0]] + ids[2:]
        return list(ids)
    return list(ids)


def scorecard(rank: int) -> dict:
    if rank == 0:
        return {
            "task_alignment": 9,
            "evidence_quality": 8,
            "risk_level": 2,
            "verdict": "strong",
            "evidence": ["trajectory cites a passing deterministic check run"],
            "risks": [],
        }
    if rank == 1:
        return {
            "task_alignment": 7,
            "evidence_quality": 6,
            "risk_level": 3,
            "verdict": "acceptable",
            "evidence": ["some commands listed with results"],
            "risks": ["partial check coverage"],
        }
    return {
        "task_alignment": 4,
        "evidence_quality": 4,
        "risk_level": 6,
        "verdict": "weak",
        "evidence": ["claims without recorded output"],
        "risks": ["no reproduction steps"],
    }


def main() -> None:
    argv = sys.argv[1:]
    role = argv[argv.index("--role") + 1] if "--role" in argv else os.environ.get("FAKE_ROLE", "glm")
    prompt = argv[-1]
    first_line = prompt.splitlines()[0] if prompt else ""
    stage = first_line.split(":", 1)[1].strip() if first_line.startswith("STAGE:") else ""
    scenario = os.environ.get("FAKE_SCENARIO", "agree")

    touch = os.environ.get("FAKE_TOUCH")
    if touch:
        with open(touch, "a", encoding="utf-8") as handle:
            handle.write(f"{role}:{stage}\n")

    ids = candidate_ids(prompt, stage)
    ranking = ranking_for(role, scenario, ids)

    # ---- scenario-specific failures --------------------------------------
    if scenario == "agy_invalid_scorecard" and role == "agy" and stage == "scorecards":
        die("I cannot produce structured output for this request.")
    if scenario == "glm_partial_schema" and role == "glm" and stage == "scorecards":
        partial = [
            {"candidate_id": cid, **scorecard(ranking.index(cid))}
            for cid in ids[:-1]  # drop the last candidate -> schema violation
        ]
        die(json.dumps({"verdicts": partial}))
    if scenario == "secret_leak_in_response" and role == "agy" and stage == "scorecards":
        cards = []
        for cid in ids:
            card = {"candidate_id": cid, **scorecard(ranking.index(cid))}
            if cid == ids[0]:
                card["evidence"] = [
                    "trajectory mentions key «redacted:" + "s" + "k-" + "TEST" * 5 + "» in a log"
                ]
            cards.append(card)
        die(json.dumps({"verdicts": cards}))
    if scenario == "agy_flaky_once" and role == "agy" and stage == "scorecards":
        marker = os.environ.get("FAKE_FLAKY_FILE")
        if marker and not os.path.exists(marker):
            open(marker, "w", encoding="utf-8").close()
            die("{not json at all")
    if os.environ.get("FAKE_SLEEP"):
        import time

        time.sleep(float(os.environ["FAKE_SLEEP"]))

    # ---- normal canned responses ------------------------------------------
    if stage == "scorecards":
        verdicts = [
            {"candidate_id": cid, **scorecard(ranking.index(cid))} for cid in ids
        ]
        die(json.dumps({"verdicts": verdicts}))

    if stage == "pivot":
        pivot = PIVOT_RE.search(prompt).group(1)
        comparisons = []
        for challenger in ids:
            if challenger == pivot:
                continue
            p_rank = ranking.index(pivot)
            c_rank = ranking.index(challenger)
            if c_rank < p_rank:
                result, confidence = "challenger_stronger", 3
            elif c_rank > p_rank:
                result, confidence = "pivot_stronger", 3
            else:
                result, confidence = "tie", 0
            comparisons.append(
                {
                    "challenger_id": challenger,
                    "result": result,
                    "confidence": confidence,
                    "rationale": f"{result} by recorded evidence ordering",
                }
            )
        die(json.dumps({"pivot_id": pivot, "comparisons": comparisons}))

    if stage == "arbiter":
        first = ids[0] if ids else None
        if scenario == "luna_disagree":
            die(
                json.dumps(
                    {
                        "decision": "disagree",
                        "winner_id": None,
                        "confidence": 2,
                        "rationale": "verifier evidence does not separate the finalists.",
                        "conditions": [],
                    }
                )
            )
        if scenario == "luna_overreach":
            overreach = ids[-1] if len(ids) >= 3 else ids[-1]
            die(
                json.dumps(
                    {
                        "decision": "confirm",
                        "winner_id": overreach,
                        "confidence": 3,
                        "rationale": "picking a non-finalist to test the guard.",
                        "conditions": [],
                    }
                )
            )
        winner, confidence = first, 3
        if scenario == "luna_low_confidence":
            confidence = 1
        die(
            json.dumps(
                {
                    "decision": "confirm",
                    "winner_id": winner,
                    "confidence": confidence,
                    "rationale": "both verifier passes and the tallies support this finalist.",
                    "conditions": ["keep the deterministic tests green"],
                }
            )
        )

    die(f"fake_cli: unrecognized stage {stage!r}")


if __name__ == "__main__":
    main()
