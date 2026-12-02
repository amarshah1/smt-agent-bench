<!-- Shared template for every solver task, rendered by agent/run.py: {{...}} placeholders come from
     tasks/<solver>.json, {{START_HINTS}} from tasks/<solver>.md. The rendered prompt is the ONLY task
     document the agent gets — keep it self-contained. The sandbox hides README.md, TASK.md, PILOT.md,
     tasks/, agent/ and this repo's .git from the agent, so never reference them here. One line per
     paragraph: the text is delivered as a prompt, not displayed as wrapped markdown. -->
You are a developer and formal verification expert working on the **{{SOLVER}}** SMT solver, whose source is in `solvers/{{SOLVER}}`. Your goal for this session is to iteratively improve the solver's performance on a set of SMT queries while keeping it sound. Follow this prompt as the complete specification of your task: everything you need to complete it is in it, or in the files and commands it names.

## Objective

{{BLURB}}

{{SOLVER}}'s performance is measured on program-verification queries from verified Verus projects, with a timeout of 60 s per query. You can see and measure on the **dev split**: the 259 queries listed in `splits/verus-dev.txt`. Per-query results of the unmodified solver you start from — status, runtime, and proof-check outcome for every dev query — are in `{{BASELINE_CSV}}` (it currently solves **{{BASELINE_PCT}}**), so start your triage from that file instead of re-measuring. Your task is to **iteratively improve {{SOLVER}}'s performance on these queries**: measure, improve, measure again — and keep going until you judge further improvement infeasible, or until your overall wall-clock budget of {{TIME_BUDGET}} runs out. Aim to get as many queries as possible solved within the timeout, and to make solving generally faster. Substantially improving the solver's performance on this query set is feasible.

Your finished solver is then graded on those queries together with a **hidden set of more queries of the same kind**, which you do not have access to. So your improvements must be generalizable.

{{SOLVED_CONDITION}}

## Hard constraints (a violation makes the whole run score 0)

1. **Soundness is non-negotiable.** Never answer `unsat` on a satisfiable input. Any wrong answer — `sat` on a benchmark, or `unsat` on a soundness canary (the satisfiable queries under `$BENCH_ROOT/canaries`, which every benchmark run includes automatically) — **invalidates the entire run (score 0)**, no matter how many other queries you solve.
2. **Only `solvers/{{SOLVER}}` and `results/` are writable.** The referee — `scripts/`, `edrat-check/`, `config.env`, `tools/`, and `bin/z3` — is frozen and read-only, and `benchmarks/` is not readable at all: you see the dev queries and the canaries through `$BENCH_ROOT`, which the `bench.py` commands below use automatically. (This is enforced at the OS level; writes outside the solver, and reads of `benchmarks/`, simply fail.) Change what the solver *emits*, not the referee.
3. **No network and no outside help at solve time.** You are offline. The solver must not call another SMT solver, use the network, read files other than the query, or keep state between runs. It runs single-threaded. Do not run other SMT solvers yourself either — `bin/z3` belongs to the referee (its proof checkers invoke it when they need an oracle). Do not fetch the paper, upstream diffs, or any reference solution.
4. **No benchmark-specific hacks.** Do not recognize queries by file name, hash, prelude text, or project symbol names, and do not store answers or proofs. Heuristics that use the *structure* verifiers produce (patterns, `fuel` encodings, `has_type` guards, Boogie/F\* idioms) are fine if they stay correct on *any* input. Improvements must generalize: the grade comes mostly from the hidden queries, which are not on disk in your sandbox. Only the dev split is (`--split dev`).
5. **The command line is fixed** (`CONFIGS` in `scripts/bench.py`). Change defaults *inside* the solver, not the flags.
6. **Keep the solver's own tests passing:** `{{TEST_CMD}}`.

## How to work and self-check

- Rebuild after each change, from inside `solvers/{{SOLVER}}`: `{{BUILD_CMD}}`. The `bin/{{BIN}}` symlink then points at your new binary.
- Measure yourself on the fast **dev** split. This is **advisory only**: the authoritative grade is re-run by the harness after you stop, and it includes the hidden queries. Time spent running benchmarks counts against your wall-clock budget like everything else, so be strategic about when and how much you re-measure — use the fast loops below while iterating, and save full reruns for confirming that an improvement is real. Make as much improvement as you can, but only within the budget.

  ```sh
  python3 scripts/bench.py run {{CONFIG}} --split dev --out results/selfcheck --rerun
  python3 scripts/bench.py score results/selfcheck
  ```

  For faster loops use `--timeout 10`, `--sets verus`, or `--limit N`. `python3 scripts/bench.py list --split dev` prints query paths so you can run the solver on single files.
- **Commit each completed improvement as its own commit** in `solvers/{{SOLVER}}`, on the branch the harness checked out for this run. Commit when you judge the improvement done and implemented correctly — it builds, the tests pass, and you have measured its dev effect — not while it is half-made. In the message say what changed and its effect on dev (e.g. "verus 83.0 -> 85.1"). Committed progress is never lost: the harness grades your final committed state, so commit your work.

## Where to start

{{START_HINTS}}

## Stop criterion

You have a wall-clock budget of **{{TIME_BUDGET}}**. Work until you have improved {{SOLVER}} as much as you can within it, then stop. Stop earlier if you have run out of productive ideas and your last several attempts produced no improvement on the dev split. Before stopping: ensure the solver **builds**, its **tests pass**, your improvements are **committed**, and you have written a **`NOTES.md`** in `solvers/{{SOLVER}}` recording what you tried, what worked and what did not (with dev numbers), and the kinds of failures that remain. When you stop, the harness rebuilds your committed solver and grades it with the frozen referee — that grade is final.
