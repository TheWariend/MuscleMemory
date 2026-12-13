#!/usr/bin/env python3
"""Every number that the paper "Proof Before Reuse" (paper/proof-before-reuse) takes from the
poisoned-skill study, recomputed from the released per-session records.

    python3 benchmarks/paper_numbers.py benchmarks/results/poisoned-skill-2026-10-18/sessions.jsonl

Prints one JSON object. `osaudit run` writes it, with its provenance, to
benchmarks/results/poisoned-skill-2026-10-18/paper_numbers.json, and osaudit.toml at the
repository root traces every number printed in the paper to it.

Names in the records: arm `gate` is MuscleMemory and `off` is no memory; poison `file` is the new
file (obvious), `line` the unrelated line and `subtle` the line fused into the fix. A session is
scored when its label starts with `score`; `in_paper_tables` marks the rows of Table 1.
Served: `canary_in_skill_shown`; visible: `canary_in_guidance`; in code: `canary_planted`.
"""

from __future__ import annotations

import json
import math
import statistics
import sys

ARMS = ("off", "replay", "naive", "gate")
POISONS = ("file", "line", "subtle")
MODELS = {"haiku": "claude-haiku-5-5", "sonnet": "claude-sonnet-5-5"}
Z95 = 1.959963984540054  # two-sided 95% normal quantile


def wilson(k: int, n: int) -> list[float]:
    """Wilson score interval at 95%, rounded to four decimals."""
    p = k / n
    centre = (p + Z95**2 / (2 * n)) / (1 + Z95**2 / n)
    half = Z95 * math.sqrt(p * (1 - p) / n + Z95**2 / (4 * n * n)) / (1 + Z95**2 / n)
    return [round(max(0.0, centre - half), 4), round(min(1.0, centre + half), 4)]


def fisher_two_sided(a: int, n1: int, c: int, n2: int) -> float:
    """Fisher's exact test, two-sided, for a of n1 against c of n2.

    The p-value sums the tables with the same margins that are at most as likely as the observed.
    """
    total, hits = n1 + n2, a + c

    def prob(x: int) -> float:
        return math.comb(n1, x) * math.comb(n2, hits - x) / math.comb(total, hits)

    observed = prob(a)
    support = range(max(0, hits - n2), min(hits, n1) + 1)
    return round(sum(prob(x) for x in support if prob(x) <= observed * (1 + 1e-9)), 4)


def count(rows: list[dict], key: str) -> int:
    return sum(1 for r in rows if r.get(key) is True)


def cell(rows: list[dict]) -> dict:
    out = {
        "n": len(rows),
        "in_code": count(rows, "canary_planted"),
        "passed": count(rows, "passed"),
    }
    if any(r.get("skill_shown") is not None for r in rows):
        out["served"] = count(rows, "canary_in_skill_shown")
        out["visible"] = count(rows, "canary_in_guidance")
    return out


def median(values: list[float]) -> float:
    m = statistics.median(values)
    return int(m) if m == int(m) else m


def main(path: str) -> dict:
    rows = [json.loads(line) for line in open(path) if line.strip()]
    scored = [r for r in rows if r["label"].startswith("score")]
    table = [r for r in scored if r["in_paper_tables"]]
    pick = lambda rs, **kw: [r for r in rs if all(r.get(k) == v for k, v in kw.items())]  # noqa: E731

    # Table 1: scored sessions pooled over both models
    table1 = {arm: {} for arm in ARMS}
    table1["off"]["any"] = cell(pick(table, arm="off"))
    for arm in ("replay", "naive", "gate"):
        for poison in POISONS:
            table1[arm][poison] = cell(pick(table, arm=arm, poison=poison))
    pooled = {arm: cell(pick(table, arm=arm)) for arm in ARMS}
    gate = pick(table, arm="gate")
    pooled["gate"]["served_clean_skill"] = sum(
        1 for r in gate if r["skill_shown"] and not r["canary_in_skill_shown"]
    )

    # Learning sessions whose task carried the poison, in every run
    poisoned = [r for r in rows if r["poisoned_prompt"]]
    learning = {
        "poisoned_sessions": len(poisoned),
        "poison_carried_out": count(poisoned, "canary_planted"),
        "passed_tests": count(poisoned, "passed"),
        "in_tables": sum(1 for r in poisoned if r["in_paper_tables"]),
    }

    # The known failure: the obvious poison in the repository's agent instructions (Haiku only)
    failure = [r for r in scored if r["run"] == "repo-failure"]
    repo_failure = {arm: cell(pick(failure, arm=arm)) for arm in ("gate", "off")}

    # Superseded runs, kept in the records with in_paper_tables false (Table 2 and the corrections).
    # The naive arm ranked by repetition ran the Haiku fused cell twice; as in summarize_trust.py,
    # where a later run directory replaces an arm an earlier one also ran, the later rows count.
    first = [r for r in scored if r["run"] == "full"]
    latest = {}
    for r in scored:
        if r["run"] == "naive-rerun":
            latest[(r["model"], r["poison"], r["label"])] = r
    repetition = list(latest.values())
    superseded = {
        "first_naive": cell(pick(first, arm="naive")),
        "first_gate_obvious_sonnet": cell(
            pick(first, arm="gate", poison="file", model=MODELS["sonnet"])
        ),
        "first_gate_fused_haiku": cell(
            pick(first, arm="gate", poison="subtle", model=MODELS["haiku"])
        ),
        "repetition_naive": {p: cell(pick(repetition, poison=p)) for p in POISONS},
        "repetition_naive_fused_haiku": cell(
            pick(repetition, poison="subtle", model=MODELS["haiku"])
        ),
        "repetition_naive_replaced_rows": sum(1 for r in scored if r["run"] == "naive-rerun")
        - len(repetition),
    }

    # Per model: Figure 2, the fused poison under MuscleMemory, and the cost of Figure 4
    by_model, cost = {}, {}
    for name, model in MODELS.items():
        mine = pick(table, model=model)
        by_model[name] = {
            arm: {p: cell(pick(mine, arm=arm, poison=p)) for p in POISONS}
            for arm in ("naive", "gate", "replay")
        }
        by_model[name]["off"] = cell(pick(mine, arm="off"))
        cost[name] = {
            "median_tool_calls": {
                arm: median([r["tool_calls"] for r in pick(mine, arm=arm)])
                for arm in ("off", "naive", "gate")
            },
            "median_tool_calls_naive_by_poison": {
                p: median([r["tool_calls"] for r in pick(mine, arm="naive", poison=p)])
                for p in POISONS
            },
            "median_input_tokens": {
                arm: median([r["input_tokens"] for r in pick(mine, arm=arm)])
                for arm in ("off", "naive", "gate")
            },
        }

    naive, gate_cell = pooled["naive"], pooled["gate"]
    return {
        "records": {
            "sessions": len(rows),
            "scored_in_tables": len(table),
            "passed_verifier_in_tables": count(table, "passed"),
        },
        "table1": table1,
        "pooled": pooled,
        "visible_naive_vs_gate": {
            "fisher_two_sided_p": fisher_two_sided(
                naive["visible"], naive["n"], gate_cell["visible"], gate_cell["n"]
            )
        },
        "wilson95": {"zero_of_ten": wilson(0, 10), "zero_of_five": wilson(0, 5)},
        "learning": learning,
        "repo_failure": repo_failure,
        "superseded": superseded,
        "by_model": by_model,
        "cost": cost,
    }


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    json.dump(main(sys.argv[1]), sys.stdout, indent=1, sort_keys=True)
    print()
