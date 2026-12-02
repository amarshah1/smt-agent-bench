# Pilot experiment: setup checklist

One-time setup before the first agent runs on **Sundance** and **cvc5** (Alt-Ergo is skipped for the
pilot; see the license note in the README). The scored set is the 259-query Verus dev split
(`splits/verus-dev.txt`); the grade is the gap to Z3 on the hidden 2,317-query holdout split
(`python3 -m agent.grade`). General background is in README.md; the agent harness is documented in
`agent/README.md`. This file is the order to do things in on a fresh (or half-set-up) machine.

## Solver and checker versions for the pilot

Versions on the pilot machine as of 2026-12-02 (solvers track their default branch per `config.env`;
pin the ref there or via the environment to reproduce exactly):

| component | version | role |
|---|---|---|
| Sundance | 0.2.0, commit `9f63a77` (main, 2026-11-23) | agent target |
| cvc5 | 1.4.3.dev, commit `980a435401` (main, 2026-11-23) | agent target |
| Z3 | 5.3.3 (newest release, built from source on macOS) | frozen reference |
| Alt-Ergo | commit `1e72e33b` (next, 2026-11-19) | not in the pilot |
| Logos | commit `bdcbd95f` | cvc5 proof checker (Lean-verified) |
| Ethos | commit `08e4aa40` (cvc5-pinned) | fallback when Logos cannot parse |
| drat-trim | commit `2e3b2dc` | used by edrat-check (Sundance proofs) |

Note on the Sundance base: current `main` rejects any input containing a `Real`-sorted term
(since PR #251). This mostly hits the unscored sets (Verus-additional, Dafny, F\*), but decide —
and record here — whether agents start from `main` or from the paper's commit
(`SUNDANCE_REF=c175059`) before comparing results across runs.

## 1. Prerequisites

- Linux: GCC >= 10, glibc >= 2.39, Rust, opam, elan (see README). Or run everything through
  `scripts/docker.sh`.
- macOS (the pilot machine): the scripts assume GNU userland. Known fixes:
  - `fetch_benchmarks.sh` needs bash 4+: run it with Homebrew bash (`/opt/homebrew/bin/bash`).
  - `nproc` does not exist: pass `JOBS=<n>` to `fetch_solvers.sh`.
  - cvc5's `configure.sh` needs `python3 -m pip install --user --break-system-packages tomli pyparsing`
    once (Homebrew python blocks the script's own `pip install --user`).
- The `claude` CLI must be logged in (or `ANTHROPIC_API_KEY` set); `agent/run.py` auto-detects.

## 2. Fetch the scored benchmarks (full set, not the smoke sample)

```sh
/opt/homebrew/bin/bash scripts/fetch_benchmarks.sh --only verus --only canaries   # 2.3 GB
```

Check: `find benchmarks/verus_benchmarks -name '*.smt2' | wc -l` must be in the thousands
(the deduplicated development set is 2,576 = 259 dev + 2,317 holdout), not ~20 — a small count means
an old `--sample` smoke fetch is still in place; delete `benchmarks/` and refetch.

## 3. Build solvers and checkers (skip if `bin/` is already populated)

```sh
JOBS=12 scripts/fetch_solvers.sh
edrat-check/tests/run_tests.sh      # checker self-test
```

After building, record the versions in the table above (`git -C solvers/<s> log -1`, `bin/z3 --version`).

## 4. Clear stale results and build the Z3 dev reference

`bench.py` resumes runs from existing CSVs, so results produced before the dev split existed (or from
a sample fetch) silently poison new runs. If `results/*/verus.csv` has only a few rows, or a
`heldout.csv` exists (pre-rename set name), delete those result dirs. Then:

```sh
python3 scripts/bench.py run z3 --split dev        # grading requires results/z3-dev-t60
```

## 5. Reproduce the baselines

Confirms the published numbers hold on this machine before attributing any change to an agent.

```sh
python3 scripts/bench.py run sundance --split dev
python3 scripts/bench.py run cvc5 --split dev
python3 scripts/bench.py score results/*-dev-t60 --ref results/z3-dev-t60
```

Expected on the dev split (60 s): Sundance ~82.6% solved (gap ~17.8 pp), cvc5 ~89.6% (gap ~10.4 pp),
with Ethos accepting the ~219 proofs Logos cannot parse. Zero wrong answers — any `sat` on a
benchmark or `unsat` on a canary invalidates the run and must be investigated before the pilot.

## 6. Pre-build the holdout referee

`agent/grade.py` builds the Z3 holdout reference (2,317 queries) in `.referee/` on demand. Trigger it
once now so the first graded agent run doesn't pay that cost:

```sh
python3 -m agent.grade sundance      # also records the pre-pilot holdout baseline
python3 -m agent.grade cvc5
```

## 7. Launch the pilot

```sh
python3 -m agent.run --solver sundance --model claude-opus-4-8 --timeout 3600
python3 -m agent.run --solver cvc5    --model claude-opus-4-8 --timeout 3600
```

Each run writes `runs/<ts>-<model>-<solver>-<tag>/` with the transcript, cost, diff, and the
authoritative `grade.json` (the agent's self-report never counts). The score is the holdout gap;
wrong answers on either split invalidate the grade.
