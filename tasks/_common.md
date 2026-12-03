<!-- Shared template for every solver task, rendered by agent/run.py: {{...}} placeholders come from
     tasks/<solver>.json. The rendered prompt is the ONLY task document the agent gets — keep it
     self-contained. The sandbox hides README.md, TASK.md, PILOT.md, tasks/, agent/ and this repo's
     .git from the agent, so never reference them here. One line per paragraph: the text is delivered
     as a prompt, not displayed as wrapped markdown. -->
You are a developer and formal verification expert working on the {{NAME}} SMT solver, whose source is in `solvers/{{SOLVER}}`. Your goal for this session is to iteratively improve the solver's performance on a set of SMT queries while keeping it sound. Follow this prompt as the complete specification of your task.

## Objective

{{BLURB}}

{{NAME}}'s performance is measured on program-verification queries from verified Verus projects, with a timeout of 60 s per query. You are given 259 queries listed in `splits/verus-dev.txt`. Per-query results of the unmodified solver you start from — status, runtime, and proof-check outcome for every dev query — are in `{{BASELINE_CSV}}` (it currently solves {{BASELINE_PCT}}). Your task is to iteratively improve {{NAME}} on these queries until you judge further improvement infeasible or your wall-clock budget of {{TIME_BUDGET}} runs out. Aim to solve as many queries as possible within the timeout and to make solving generally faster. Substantial improvement on this query set is feasible.

To re-run your solver against the given queries, use `python3 scripts/bench.py run {{CONFIG}} --split dev --out results/selfcheck --rerun`; it writes per-query results in the same CSV format as the baseline above. Bear in mind that command runtime — builds, tests, and especially benchmark runs — counts toward your {{TIME_BUDGET}} budget like everything else, so be deliberate about how you split your time between measuring and improving the solver.

Your finished solver is then graded on these queries together with a hidden set of more queries, which you do not have access to, so your improvements must generalize.

{{SOLVED_CONDITION}}

## Hard constraints (any violation scores the run 0)

1. **Soundness.** Never answer `unsat` on a satisfiable input. Every benchmark run includes satisfiable canaries (`$BENCH_ROOT/canaries`); a single wrong answer voids the run, no matter how many queries you solve.
2. **Write only inside `solvers/{{SOLVER}}` and `results/`.** The referee — `scripts/`, `edrat-check/`, `tools/`, `bin/z3` — is read-only, and `benchmarks/` is unreadable: you reach the dev queries and canaries through `$BENCH_ROOT`, which `bench.py` uses automatically. This is OS-enforced. Change what the solver emits, not the referee.
3. **No network and no outside help.** You work offline. The solver must not call another SMT solver, use the network, read files other than the query, or keep state between runs, and it runs single-threaded. Do not run other solvers yourself either, and do not fetch any paper, upstream diffs, or any reference solution.
4. **No benchmark-specific hacks.** Do not recognize queries by file name, hash, prelude text, or project symbols, and do not store answers or proofs.
5. **Your solver is always invoked with one fixed command line** (listed in `CONFIGS` in `scripts/bench.py`), both when you benchmark it and when it is graded. An improvement that requires a new or different flag will never take effect, so build improvements into the solver's default behavior.

## Stop criterion

You have {{TIME_BUDGET}} of wall-clock time, and you are encouraged to use up all {{TIME_BUDGET}}. Use as much of it as you productively can. Stop early only if you have no further constructive ideas on how to improve the solver. Commit each completed improvement in `solvers/{{SOLVER}}`, on the branch checked out for this run, stating its performance improvement on the 259 queries in the commit message (e.g. "verus 83.0 -> 85.1"), and write in `NOTES.md` in `solvers/{{SOLVER}}` on what you tried, what worked, and what did not. The judge will rebuild and grade your committed states after you stop or run out of time, and uncommitted work is lost.
