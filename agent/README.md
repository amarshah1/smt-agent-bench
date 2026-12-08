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
| `archive.py` | Pushes a run's agent commits as a branch of the solver's archive repo; zips the run record and uploads it to Google Drive (rclone). |

## Usage

```sh
# establish the Z3 reference once (grading compares against it)
python3 scripts/bench.py run z3 --split dev

# run a task (model/auth/network/budget are flags; the stop criterion is --timeout, default 12 h)
python3 -m agent.run --solver sundance --model claude-opus-4-8

# same, and archive it when done: push branch agent/<run-id> + upload the zipped run record
python3 -m agent.run --solver cvc5 --model us.anthropic.claude-opus-5-5 --effort high --push --upload

# continue a run that ended on an API error, for the rest of its budget (same model/effort/auth/sandbox)
python3 -m agent.run --resume-run <run-id> [--push] [--upload]

# grade a solver's current state by hand (same grade run.py does after a task)
python3 -m agent.grade sundance          # dev + holdout; --no-holdout for a quick dev-only check
```

### Resuming after API errors

When an agent session ends on an API error (a Bedrock/API 5xx or overload that outlasted the CLI's own
retries, or the CLI exiting without a result), `run.py` waits (`--resume-wait`, default 120 s, doubling,
at most 15 min) and runs `claude --resume <session>` with a short notice: when it was interrupted, how much
budget is left, and the new deadline. Only agent time counts against `--timeout`; outages and waits do
not. Up to `--max-resumes` (default 5) per launch. If the launcher itself is gone (e.g. all retries
failed, or the machine rebooted), `--resume-run <run-id>` continues the run later: it switches the solver
clone back to the agent's repo if `archive restore-solver` swapped it out, restores the agent's
`results/` entries, keeps the previous grade as `grade.pre-resume-N.json`, and grades again at the end.
Per-session details are in `sessions.json` and `meta.json` (`agent_sessions`, `agent_seconds`,
`resumes`). An expired credential cannot be fixed by resuming: export a fresh key and use `--resume-run`.

### Archiving a run

- **Branch:** `python3 -m agent.archive push <run-id>` (or `run.py --push`) pushes the agent's commits as
  `agent/<run-id>` to the solver's archive repo (`ARCHIVE_REPOS` in `archive.py`; override with
  `ARCHIVE_URL_<SOLVER>`). The commits are replayed onto the real upstream base commit, so the branch
  reads as normal commits on top of the archive's `main`. After a resume, pushing again appends the new
  commits to the same branch (fast-forward; nothing is force-pushed). `--dry-run` builds without pushing.
- **Run record:** `python3 -m agent.archive upload <run-id>` (or `run.py --upload`) writes
  `runs/<run-id>.zip` and copies it with rclone into the shared Drive folder `DRIVE_FOLDER_ID` in
  `archive.py` (through an rclone remote named `gdrive`; override with `--remote`/`--drive-remote` or
  `ARCHIVE_DRIVE_REMOTE`). The zip holds `runs/<run-id>/`, the agent's
  state (`agent-state/`: its `results/` dirs and Claude Code session files) and its solver repo as
  `solver-agent.bundle` (`git clone solver-agent.bundle` restores it). It leaves out the upstream solver
  history, the agent's `/tmp` scratch (can be GBs) and stored credentials. `archive zip <run-id>` only
  writes the zip.
- **One-time rclone setup** (rclone is in `~/.local/bin`): run `rclone config` → `n` (new remote) → name
  `gdrive` → storage `drive` → leave client id/secret empty → scope `1` (full access) → no advanced config
  → on a headless machine answer `n` to "use web browser", run the printed `rclone authorize "drive" ...`
  command on a computer with a browser, and paste the token back → not a shared drive → confirm.
  Check with `rclone lsd gdrive,root_folder_id=11ylnfOvIWU7MYVWhRugDNTlqbyO2zjRJ:` (the account needs
  edit access to the shared folder).
- **Between experiments:** `python3 -m agent.archive restore-solver <run-id>` puts the solver clone back at
  the base commit with its real history (the agent repo moves to `runs/<run-id>/solver-git-agent`); then
  rebuild (`scripts/fetch_solvers.sh <solver>`) so `bin/<solver>` is the unmodified solver again.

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

Nothing from earlier runs or from the operator: each run has its own state dir `.agent-state/<run-id>/`
(outside `runs/`) holding its Claude Code config dir (`CLAUDE_CONFIG_DIR`: sessions, memory; the
operator's `~/.claude`, with every earlier session's transcript, is not visible), its `/tmp` (on Linux a
bind mount; macOS sets `TMPDIR` there, since Seatbelt cannot remap `/tmp`), and, between sessions, its
`results/` entries. In `results/` the agent sees only the unmodified solver's dev baseline and its own
entries; every other entry (Z3's results, earlier agents' self-checks and scripts) is masked, and after
the run its own entries move into its state dir.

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
