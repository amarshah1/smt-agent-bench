# agent/ — benchmark runner for Claude Code

Infrastructure for running the benchmark's tasks: launch **Claude Code** at a solver, confined so it
can only modify that solver and cannot reach the network, log everything, then grade the result with the
frozen referee (`scripts/bench.py` + the proof checkers). It does **not** orchestrate agents or encode
how to solve a task — it provides the backend, the sandbox, the logging, and the authoritative grade.

## Modules

| file | what it is |
|---|---|
| `backend.py` | Runs the `claude` CLI headless (`--print --output-format stream-json`). Auth resolution (`auto`/`api-key`/`subscription`/`bedrock`), argv build, synchronous run with a wall-clock timeout, stream-json parsing (final text, session id). Stdlib only. |
| `sandbox.py` | `FsPolicy` + an OS filesystem confinement wrapper (macOS Seatbelt / Linux bubblewrap) and the network tool-policy. |
| `metrics.py` | stream-json → cost/token/tool rollup; writes `summary.json` + `COST.md`. |
| `grade.py` | **Authoritative** grader (runs unsandboxed): rebuild the solver, run the referee, score vs Z3, apply the soundness gate. The single source of truth for "is it better". |
| `run.py` | Orchestrates one task: provenance → sandbox → launch (resuming after API errors) → artifacts → grade → archive. |
| `archive.py` | Pushes a run's agent commits as a branch of the solver's archive repo; zips the run record. |

## Usage

```sh
# establish the Z3 reference once (grading compares against it)
python3 scripts/bench.py run z3 --split dev

# run a task (model/auth/network/budget are flags; the stop criterion is --timeout, default 12 h)
python3 -m agent.run --solver sundance --model claude-opus-4-8

# same, and archive it when it is done (after grading): push branch agent/<run-id>, zip the run record
python3 -m agent.run --solver cvc5 --model us.anthropic.claude-opus-5-5 --effort high --push --zip

# continue a run that was cut off by an API error, for the rest of its budget (same model/effort/auth/sandbox)
python3 -m agent.run --resume-run <run-id> [--push] [--zip]

# grade a solver's current state by hand (same grade run.py does after a task)
python3 -m agent.grade sundance          # dev + holdout; --no-holdout for a quick dev-only check
```

### Resuming after API errors

When an agent session ends on an API error (a Bedrock/API 5xx or overload that outlasted the CLI's own
retries, or the CLI exiting without a result), `run.py` waits (`--resume-wait`, default 120 s, doubling,
at most 15 min) and runs `claude --resume <session>` with a short notice: when it was interrupted, how much
budget is left, and the new deadline. Only agent time counts against `--timeout`; outages and waits do
not. Up to `--max-resumes` (default 5) per launch. A session that ends normally (the agent decides it is
done) or on the budget is never resumed. If the launcher itself is gone (e.g. all retries
failed, or the machine rebooted), `--resume-run <run-id>` continues the run later: if the solver clone is still this run's
repo it is kept as is (with its build); otherwise whatever run is in the clone is retired (see "Solver
clone between runs"), this run's repo is swapped back in and rebuilt before the clock starts. It restores the agent's
`results/` entries (it refuses runs that did not end on an API error), keeps the previous grade as `grade.pre-resume-N.json`, and grades again at the end.
Per-session details are in `sessions.json` and `meta.json` (`agent_sessions`, `agent_seconds`,
`resumes`). An expired credential cannot be fixed by resuming: export a fresh key and use `--resume-run`.

### Archiving a run

- **Branch:** `python3 -m agent.archive push <run-id>` (or `run.py --push`) pushes the agent's commits as
  `agent/<run-id>` to the solver's archive repo (`ARCHIVE_REPOS` in `archive.py`: cvc5 →
  `LeyiCui-Angel/cvc5-smtbench`, sundance → `LeyiCui-Angel/sundance-smtbench`, alt-ergo →
  `LeyiCui-Angel/alt-ergo-smtbench`; override with `ARCHIVE_URL_<SOLVER>`). With `--push`, `run.py`
  checks at launch that the solver has an archive repo and that it is reachable, and refuses to start
  otherwise. The commits are replayed onto the real upstream base commit, so the branch
  reads as normal commits on top of the archive's `main`. After a resume, pushing again appends the new
  commits to the same branch (fast-forward; nothing is force-pushed). `--dry-run` builds without pushing.
- **Run record:** `python3 -m agent.archive zip <run-id>` (or `run.py --zip`) writes `runs/<run-id>.zip`
  and prints its path; uploading it (to the shared Drive folder) is up to the operator. The zip holds
  `runs/<run-id>/`, the agent's state (`agent-state/`: its `results/` dirs and Claude Code session files)
  and its solver repo as `solver-agent.bundle` (`git clone solver-agent.bundle` restores it). It leaves
  out the upstream solver history, the agent's `/tmp` scratch (can be GBs) and stored credentials.
- `--push` and `--zip` are launch flags: they act at the end of that run, after grading. For an earlier
  run, use the `archive` commands with its run id (the directory name under `runs/`).

### Solver clone between runs (automatic)

`run.py` replaces the solver clone's history with a one-commit repo and the agent commits on branch
`agent/<run-id>` there; that repo stays in `solvers/<solver>` after the run. A **new run** always starts
from the unmodified solver: if an earlier run's repo is still in the clone, `run.py` *retires* it first,
then checks that the clone is clean at its base commit, deletes all untracked and ignored files
(including the old build directory) and builds `bin/<solver>` from scratch
(`runs/<id>/solver-build.log`; for cvc5 this includes `configure.sh` and its dependency downloads). Retiring (`archive.retire`) never loses anything:

- it refuses while that run is still in progress (its `.agent-run.pid` lock, or a live `agent.run`/
  `agent.grade` process naming it), and a new run refuses to rebuild a solver another process is using;
- uncommitted agent work is saved as a commit on `refs/wip/<timestamp>` in the agent repo and as
  `runs/<old-id>/uncommitted-<timestamp>.diff`;
- it checks that the old run's commits are on its archive branch: with `--push` it pushes any that are
  missing; without, it prints a warning (and records it in `runs/<old-id>/retired.json`);
- the agent repo moves to `runs/<old-id>/solver-git-agent` (never overwritten or deleted), and the clone
  gets its real history back at the old run's base commit. The old run can still be pushed, zipped or
  resumed later.

`python3 -m agent.archive restore-solver <run-id> [--push]` does the same by hand.

Auth is auto-detected: `ANTHROPIC_API_KEY` → api-key, else `CLAUDE_CODE_OAUTH_TOKEN` → subscription, else
`CLAUDE_CODE_USE_BEDROCK=1` → bedrock, else the `claude` CLI's stored login. Force it with `--auth`.

## What a run produces — `runs/<ts>-<model>-<solver>-<tag>/`

- `meta.json` — provenance (solver base commit, task-file SHA-256, platform, CLI version), config, the
  exact argv, the sandbox policy, and (after grading) the verdict.
- `transcript.jsonl` — the full stream-json event log (flushed live; survives a crash).
- `summary.json` / `COST.md` — tokens, cost, turns, tool-use counts.
- `result.md` — the agent's final message (its self-report; **advisory only**).
- `patch.diff` / `changed_files.txt` — the solver diff vs its base commit.
- `commits.txt` — the agent's commits on the run branch (the task tells it to commit each completed
  improvement with its dev effect in the message). `run.py` checks out a fresh branch
  `agent/<run-id>` in the solver clone before launch, so each experiment's commits are isolated;
  reset the clone (e.g. `git checkout main`) between experiments.
- `snapshots/hNN.diff` + `snapshots.json` — hourly working-tree diffs vs the base commit, taken from
  outside the sandbox with a throwaway `GIT_INDEX_FILE` (never touches the agent's index). The agent
  is not told about these and cannot read them (`runs/` is denied). They are not graded during the
  run; use them post-hoc for the gap-vs-time curve, best-checkpoint analysis (select by dev score,
  then grade that one checkpoint on holdout), or forensics when a late change invalidates a run.
  `--snapshot-interval 0` disables.
- `grade/` + `grade.json` — the authoritative rebuild + referee re-measure: the L1–L4 verdict, the mean
  gap to Z3, per-set stats, and the soundness result. `INVALID.md` appears if any answer was unsound.

The agent's self-reported success never counts; `grade.json` decides.

## Tasks — `tasks/_common.md` + `tasks/<solver>.json`

The agent-visible instruction is **composed** so the safety-critical rules have one source of truth:

- `tasks/_common.md` — the **shared** template, identical for every solver: objective (minimize the mean
  gap to Z3), the soundness gate (any unsound answer ⇒ score 0), writable vs frozen, the offline policy, the
  held-out firewall, the self-check recipe, the **stop criterion** (the `--timeout` budget; the agent also
  stops when it judges the task done), and the deliverables. Has `{{...}}` placeholders.
- `tasks/<solver>.json` — the **hidden** machine spec the agent never sees: config, scored sets, baseline,
  writable/frozen paths, the per-solver fields that fill the template (`language`, `build_cmd`, `test_cmd`,
  `solved_condition`, …), and a contamination canary. Consumed by `run.py`/`grade.py`.

`run.py` renders these into the exact prompt and saves it to the run dir as `prompt.md`. **`grade.py` is
not part of the agent's workflow** — the agent self-checks with `bench.py` on `dev`; `grade.py` is the
referee's post-run judge. It runs the dev split and the holdout split; the score is the holdout gap.

## What the agent can see

Nothing from earlier runs or from the operator. Each run has its own state dir `.agent-state/<run-id>/`
(outside `runs/`, hidden from every other run) holding:

- its Claude Code config dir (`CLAUDE_CONFIG_DIR`: sessions, memory). The operator's `~/.claude`, with
  every earlier session's transcript, is not visible.
- on Linux, private copies of every writable place outside the solver tree that persists between runs:
  `/tmp`, `/var/tmp`, `/dev/shm`, `/run/user/<uid>` and `~/.cargo` are bind mounts of directories in
  `private/` (and `tmp/`), so nothing an agent writes there reaches another run. (macOS: Seatbelt cannot
  remap paths; `TMPDIR` points at the state dir, and `~/.cargo` is shared.)
- its `results/` entries. On Linux the agent's `results/` *is* its state dir's `results/` (a bind
  mount), with the unmodified solver's dev baseline mounted read-only inside; it cannot even see the
  names of other entries (Z3's results, earlier agents' self-checks and scripts). On macOS those are
  masked, and its own entries move into the state dir after the run.

The solver tree is the one shared writable place, and every new run starts it clean: the previous run's
repo is moved out (see "Solver clone between runs"), then `git clean -ffdx` removes every untracked and
ignored file (build dirs, caches, anything an agent left in an ignored path) and the solver is built from
scratch at the base commit. The new agent's repo has a single commit (no earlier branches, `refs/wip`
or reflog). Earlier runs' repos, uncommitted-work diffs and grades live under `runs/`, which is hidden.

The agent works only on the dev split. `run.py` builds `.bench-view/`, which holds hard links to the 259 dev
queries and the canaries, and points the agent at it with `BENCH_ROOT`. The sandbox denies `benchmarks/`
(so the 2,317 holdout queries cannot be read), `.referee/` (the grader's Z3 holdout reference and its holdout
runs), `runs/` (earlier grades), and **every solver tree except the target** — in particular Z3's source,
which sits in `solvers/z3` when Z3 was built from source, and the other agent solvers. Only the frozen
`bin/z3` reference *binary* is re-exposed read-only inside the hidden tree (the eDRAT checker uses it as an
oracle). The grader runs outside the sandbox and uses the full `benchmarks/`.

The target solver's own git history is **stripped at launch**: `run.py` moves the clone's `.git` into the
run dir (hidden from the agent) and re-inits the repo with a single `import solver source` commit of the
starting tree, so the agent cannot mine pre-run commits or the origin URL for hints — with a rolled-back
base commit, the newer upstream commits would literally be the reference solution. The agent still
commits normally on its run branch. `--keep-solver-history` opts out; restore afterwards by replacing
`solvers/<s>/.git` with `runs/<id>/solver-git-upstream`.

The rendered prompt is the agent's **only** task document: the sandbox also hides `README.md`, `TASK.md`,
`PILOT.md`, `tasks/` (the hidden specs: baselines, canary strings), `agent/` (this harness: snapshots,
grading), and the benchmark repo's `.git` (whose history contains all of the above). Anything the agent
must know lives in the prompt itself (`tasks/_common.md` + `tasks/<solver>.md`); never reference those
hidden files from the prompt sources. Prompt sources are written one line per paragraph — the text is
delivered as a prompt, not displayed as wrapped markdown.

## Sandbox policy (enforced, not prose)

- **Filesystem (hard, OS-enforced):** write only `solvers/<solver>` + `results/` + build caches
  (`~/.cargo`); the whole repo is read-only (so `scripts/`, `edrat-check/`, `benchmarks/`,
  `tools/`, `bin/z3` cannot be modified); `$HOME` is denied except the toolchain dirs and the `claude`
  state it needs to run. Verified: referee **reads** succeed, referee/`bin/z3`/`$HOME` **writes** fail.
- **Network:** `--network off` (default) drops `WebFetch`/`WebSearch` and denies network-capable Bash
  commands (curl/wget/pip/npm/git-network/…) via a `permissions.deny` tool-policy.
- **Grading-time solver confinement:** `grade.py` sets `BENCH_CONFINE=1`, and `bench.py` then wraps each
  *solver* invocation (not the proof checkers) in the FS sandbox: the graded solver cannot read or execute
  `bin/z3`, the other solver trees, `.referee/`, `results/`, or `runs/`. "The solver must not call another
  SMT solver" is thus OS-enforced on the run that counts, not just stated in the prompt. The z3 reference
  config is exempt (it *is* the oracle); grading runs outside the agent sandbox, so there is no
  Seatbelt-nesting conflict. Fails closed if the host cannot confine.

### macOS caveat (network)

macOS forbids nesting `sandbox-exec`, so we cannot wrap `claude` in our FS Seatbelt **and** have `claude`
OS-sandbox its own Bash tool for network at the same time. Network-off is therefore enforced at the
**tool-policy** layer (above), which is strong but not a kernel firewall — a command outside the deny list
could in principle reach the network. The filesystem confinement is a real OS sandbox regardless. On Linux,
FS confinement uses bubblewrap (no nesting conflict) and a socket-level block can be added for hard
network-off; `sandbox.py` is structured to grow that path. Use `--no-sandbox` only for debugging (unsafe).

## Extending

- **New solver target:** add `tasks/<solver>.{md,json}`, a `TEST_CMDS` entry in `grade.py`, and (if its
  toolchain lives under `$HOME`) extend `backend.toolchain_ro_paths()`. cvc5/alt-ergo also need their build
  dirs writable in `run.build_policy`.
- **New backend (e.g. a different CLI or the Anthropic API directly):** `backend.py` is one Claude-CLI
  implementation; factor a small `Backend` interface if a second backend is needed.
