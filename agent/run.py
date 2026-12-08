#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Run one benchmark task: launch Claude Code at solvers/<solver>, confined so it
can only write the solver, with network off, then grade the result authoritatively.

  python3 -m agent.run --solver sundance [--model claude-opus-4-8] [--auth auto]
          [--network off] [--timeout 3600] [--tests] [--no-holdout] [--no-sandbox] [--tag t1]

What it does, in order:
  1. resolve auth (api-key / subscription / bedrock / auto)
  2. make a run dir runs/<ts>-<model>-<solver>-<tag>/ and capture provenance
     (solver base commit, task-file hashes, platform, CLI version); check out a
     fresh per-run branch agent/<run-id> in the solver clone for the agent's commits
  3. build the FS sandbox (write only to solvers/<solver> + results + this run's state dir
     .agent-state/<id>/ + build caches; everything else read-only; benchmarks/, .referee/,
     runs/, the other solver trees, other runs' state and results/ entries, and the operator's
     ~/.claude unreadable; a private /tmp and CLAUDE_CONFIG_DIR) and the network policy. The agent sees only the dev split,
     through a view of the benchmarks (.bench-view/, BENCH_ROOT). Then launch the
     agent with the task instruction as its prompt. While it runs, snapshot the
     solver's working-tree diff hourly into runs/<id>/snapshots/ (the agent is not
     told and cannot see them)
  4. save transcript.jsonl, summary.json, COST.md, result.md, patch.diff, commits.txt
     If a session ends on an API error, wait and `claude --resume` it (only agent time counts
     against the budget); `--resume-run <id>` continues a run whose launcher has exited
  5. rebuild + re-measure on dev and holdout with the frozen referee (agent/grade.py)
     -> grade.json; the headline score is the holdout gap
  6. optionally archive: --push (branch agent/<id> on the solver's archive repo) and --zip
     (run record -> runs/<id>.zip, path printed); see agent/archive.py

The agent's self-reported success is logged but never trusted; grade.json decides.
The stop criterion is the wall-clock --timeout (the task instruction states it so the
agent can pace itself); the agent also stops on its own when it judges the task done.
"""
import argparse
import datetime
import hashlib
import json
import os
import platform
import subprocess
import sys
import threading
from pathlib import Path

from agent import backend, metrics, sandbox, grade as grading

ROOT = Path(__file__).resolve().parent.parent
TASKS = ROOT / 'tasks'
RUNS = ROOT / 'runs'
STATE = ROOT / '.agent-state'   # per-run agent state (Claude config, /tmp, results/)
# Linux (bubblewrap): the agent's results/ is a per-run view (its own dir plus the baseline, read-only),
# so it does not even see the names of other entries. macOS (Seatbelt cannot remap paths): other
# entries are masked, and the run's own entries move into its state dir after the run.
RESULTS_VIEW = sys.platform.startswith('linux')
BENCH = ROOT / 'benchmarks'
VIEW = ROOT / '.bench-view'      # what the agent sees as BENCH_ROOT: only the dev split + canaries


def make_dev_view():
    """(Re)build VIEW with hard links to the dev-split queries and the canaries, keeping the layout
    of benchmarks/. The sandbox denies benchmarks/ itself, so the holdout split is not visible."""
    import shutil
    r = subprocess.run([sys.executable, str(ROOT / 'scripts' / 'bench.py'), 'list', '--split', 'dev',
                        '--sets', ','.join(grading.SCORED_SETS + ['canaries'])],
                       cwd=str(ROOT), stdout=subprocess.PIPE, universal_newlines=True, check=True,
                       env={**os.environ, 'BENCH_ROOT': str(BENCH)})
    if VIEW.exists():
        shutil.rmtree(str(VIEW))
    n = 0
    for line in r.stdout.splitlines():
        src = Path(line)
        dst = VIEW / src.relative_to(BENCH)
        dst.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.link(str(src), str(dst))
        except OSError:
            shutil.copy2(str(src), str(dst))
        n += 1
    if n == 0:
        sys.exit('no dev queries found; run scripts/fetch_benchmarks.sh --only verus --only canaries')
    return n


def _utcnow():
    return datetime.datetime.now(datetime.timezone.utc)


def _git(args, cwd):
    try:
        r = subprocess.run(['git', '-C', str(cwd)] + args, stdout=subprocess.PIPE,
                           stderr=subprocess.DEVNULL, universal_newlines=True)
        return r.stdout.strip() if r.returncode == 0 else None
    except OSError:
        return None


def _sha256(path):
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError:
        return None


def _provenance(solver_dir, task_files, model):
    import shutil
    cv = subprocess.run(['claude', '--version'], stdout=subprocess.PIPE,
                        universal_newlines=True).stdout.strip() if shutil.which('claude') else None
    return {
        'model': model,
        'solver_base_commit': _git(['rev-parse', 'HEAD'], solver_dir),
        'solver_describe': _git(['describe', '--always', '--dirty', '--tags'], solver_dir),
        'solver_dirty': bool(_git(['status', '--porcelain'], solver_dir)),
        'repo_commit': _git(['rev-parse', 'HEAD'], ROOT),
        'repo_dirty': bool(_git(['status', '--porcelain'], ROOT)),
        'task_file_sha256': {Path(p).name: _sha256(p) for p in task_files},
        'platform': platform.platform(), 'machine': platform.machine(),
        'python': platform.python_version(), 'claude_version': cv,
    }


def _capture_patch(solver_dir, base_commit, run_dir):
    """Diff the solver's current state (including new files) against its base
    commit, without disturbing the working tree."""
    if not base_commit:
        return {'note': 'no base commit; solver is not a git repo'}
    subprocess.run(['git', '-C', str(solver_dir), 'add', '-A'], check=False,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        patch = _git(['diff', '--cached', base_commit], solver_dir) or ''
        stat = _git(['diff', '--cached', '--stat', base_commit], solver_dir) or ''
        short = _git(['diff', '--cached', '--shortstat', base_commit], solver_dir) or ''
    finally:
        subprocess.run(['git', '-C', str(solver_dir), 'reset', '-q'], check=False,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    (run_dir / 'patch.diff').write_text(patch + '\n')
    (run_dir / 'changed_files.txt').write_text(stat + '\n')
    import re
    d = {'shortstat': short.strip(), 'lines_added': 0, 'lines_removed': 0, 'files_changed': 0}
    for n, key in ((r'(\d+) files? changed', 'files_changed'), (r'(\d+) insertions?', 'lines_added'),
                   (r'(\d+) deletions?', 'lines_removed')):
        m = re.search(n, short)
        if m:
            d[key] = int(m.group(1))
    return d


def ensure_baseline(config, base_commit, jobs=None):
    """Per-query results of the unmodified solver on the dev split. The prompt states
    the solved share and points the agent at the CSV so it can triage immediately.
    Reuses results/<config>-dev-t60 if present, else measures it now (pre-launch,
    unsandboxed). Returns (solved_pct_str, csv_path_relative_to_repo)."""
    src = ROOT / 'results' / ('%s-dev-t60' % config)
    if not (src / 'verus.csv').exists():
        print('  baseline %s missing; measuring the unmodified solver on the dev split ...' % src.name)
        r = subprocess.run([sys.executable, 'scripts/bench.py', 'run', config, '--split', 'dev',
                            '--out', str(src)] + (['-j', str(jobs)] if jobs else []), cwd=str(ROOT))
        if r.returncode != 0 or not (src / 'verus.csv').exists():
            sys.exit('could not measure the baseline (fetch the benchmarks first; see PILOT.md)')
    try:
        bmeta = json.loads((src / 'meta.json').read_text())
        bgit = (bmeta.get('version') or {}).get('git') or ''
        if bgit and base_commit and not (base_commit.startswith(bgit) or bgit.startswith(base_commit)):
            print('  [warn] baseline %s was measured at solver commit %s, but the run starts from %s'
                  % (src.name, bgit, base_commit[:9]), file=sys.stderr)
    except (OSError, ValueError):
        pass
    r = subprocess.run([sys.executable, 'scripts/score.py', str(src), '--json'],
                       cwd=str(ROOT), stdout=subprocess.PIPE, universal_newlines=True)
    try:
        st = json.loads(r.stdout)[0]['sets']['verus']
        timeout = json.loads((src / 'meta.json').read_text())['timeout']
        if st['n'] < 200:
            print('  [warn] baseline has only %d dev queries; is the full benchmark set fetched?'
                  % st['n'], file=sys.stderr)
        pct = '%.1f%%' % (100.0 * st['solved@%d' % timeout] / st['n'])
    except (ValueError, KeyError, IndexError, ZeroDivisionError):
        sys.exit('could not score the baseline in %s' % src)
    return pct, str((src / 'verus.csv').relative_to(ROOT))


def _strip_history(solver_dir, run_dir):
    """Replace the solver clone's history with a single import commit of the current
    tree, so the agent cannot mine pre-run commits (or the origin URL) for hints —
    with a rolled-back base, the newer upstream commits would be the reference
    solution. The original .git moves into the run dir (which the sandbox hides) for
    provenance and manual restore. Returns the import commit, or None after restoring
    the original .git on failure."""
    import shutil
    saved = run_dir / 'solver-git-upstream'
    shutil.move(str(solver_dir / '.git'), str(saved))

    def g(args):
        return subprocess.run(['git', '-C', str(solver_dir), '-c', 'user.name=referee',
                               '-c', 'user.email=referee@smt-agent-bench',
                               '-c', 'commit.gpgsign=false'] + args,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0

    if g(['init', '-q']) and g(['add', '-A']) and g(['commit', '-q', '-m', 'import solver source']):
        return _git(['rev-parse', 'HEAD'], solver_dir)
    shutil.rmtree(str(solver_dir / '.git'), ignore_errors=True)
    shutil.move(str(saved), str(solver_dir / '.git'))
    return None


def _make_run_branch(solver_dir, run_name):
    """Isolate this run's commits on a fresh branch of the solver clone (created
    from the current HEAD; the operator resets between experiments)."""
    branch = 'agent/' + run_name
    r = subprocess.run(['git', '-C', str(solver_dir), 'checkout', '-b', branch],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return branch if r.returncode == 0 else None


def snapshot_tree(solver_dir, base_commit, out_dir, label):
    """Capture the solver's current diff vs its base commit without disturbing the
    agent: everything is staged into a throwaway GIT_INDEX_FILE (the object store
    is concurrency-safe; the agent's own index is never touched) and diffed."""
    out_dir.mkdir(parents=True, exist_ok=True)
    idx = out_dir / ('.index-%s' % label)
    env = {**os.environ, 'GIT_INDEX_FILE': str(idx)}

    def g(args):
        return subprocess.run(['git', '-C', str(solver_dir)] + args, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, universal_newlines=True, env=env)
    g(['add', '-A'])
    head = g(['rev-parse', 'HEAD']).stdout.strip()
    patch = g(['diff', '--cached', base_commit]).stdout
    stat = g(['diff', '--cached', '--shortstat', base_commit]).stdout.strip()
    (out_dir / ('%s.diff' % label)).write_text(patch)
    if idx.exists():
        idx.unlink()
    return {'label': label, 'taken_at': _utcnow().isoformat(), 'head': head,
            'diff': '%s.diff' % label, 'shortstat': stat}


class _Snapshotter(threading.Thread):
    """Periodic working-tree snapshots of the solver, taken from outside the
    sandbox while the agent runs. The agent is not told about these, and cannot
    see them: they land in the run dir under runs/, which the sandbox denies."""

    def __init__(self, solver_dir, base_commit, out_dir, interval):
        super().__init__(daemon=True)
        self.solver_dir, self.base, self.out = solver_dir, base_commit, Path(out_dir)
        self.interval, self._stop, self.entries = interval, threading.Event(), []
        idx = self.out / 'snapshots.json'
        if idx.exists():   # a resumed run continues the numbering
            try:
                self.entries = json.loads(idx.read_text())
            except ValueError:
                pass

    def run(self):
        n = len(self.entries)
        while not self._stop.wait(self.interval):
            n += 1
            label = 'h%02d' % n
            try:
                self.entries.append(snapshot_tree(self.solver_dir, self.base, self.out, label))
            except Exception as e:   # a failed snapshot must never break the run
                self.entries.append({'label': label, 'taken_at': _utcnow().isoformat(),
                                     'error': str(e)})
            (self.out / 'snapshots.json').write_text(json.dumps(self.entries, indent=2))

    def stop(self):
        self._stop.set()


def state_dir(run_id):
    """Per-run agent state, outside runs/ (which the agent cannot see): its Claude Code config
    dir (sessions, so a run can be resumed), its /tmp, and, between sessions, its results/ dirs."""
    return STATE / run_id


def results_entries():
    d = ROOT / 'results'
    d.mkdir(exist_ok=True)
    return {p.name for p in d.iterdir()}


def stash_results(run_id, names):
    """Move this run's entries of results/ into its state dir, so the next run cannot see them."""
    import shutil
    dest = state_dir(run_id) / 'results'
    dest.mkdir(parents=True, exist_ok=True)
    moved = []
    for n in sorted(names):
        src = ROOT / 'results' / n
        if src.exists() or src.is_symlink():
            if (dest / n).exists():
                shutil.rmtree(str(dest / n), ignore_errors=True) if (dest / n).is_dir() else (dest / n).unlink()
            shutil.move(str(src), str(dest / n))
            moved.append(n)
    return moved


def restore_results(run_id):
    """Move a run's stashed results/ entries back (to resume it). Refuses on a name clash."""
    import shutil
    src = state_dir(run_id) / 'results'
    if not src.exists():
        return []
    names = sorted(p.name for p in src.iterdir())
    clash = [n for n in names if (ROOT / 'results' / n).exists()]
    if clash:
        sys.exit('cannot restore results/ of %s: already present: %s' % (run_id, ', '.join(clash)))
    for n in names:
        shutil.move(str(src / n), str(ROOT / 'results' / n))
    return names


def build_policy(solver, run_id, config, own_results=()):
    """FS allowlist: write only solvers/<solver> + results + this run's state dir + build caches;
    the rest of the repo (scripts, edrat-check, benchmarks, bin/z3, tools) is read-only; home
    is denied. This is how the referee-integrity rule is enforced. Nothing from earlier runs is
    visible: their results/ entries, their state dirs (Claude sessions, /tmp), runs/ and the
    operator's ~/.claude are all hidden, and the agent's /tmp is its own (Linux)."""
    sd = state_dir(run_id)
    for sub in ('claude', 'tmp', 'results'):
        (sd / sub).mkdir(parents=True, exist_ok=True)
    st = backend.claude_state_paths(sd / 'claude')
    home = Path.home()
    allow_rw = [ROOT / 'solvers' / solver, ROOT / 'results', sd, home / '.cargo'] + st['allow_rw']
    # ~/.config/git stays readable (global excludes); the global *config* is bypassed
    # via GIT_CONFIG_GLOBAL so an unreadable ~/.gitconfig cannot break the agent's git
    allow_ro = [ROOT, home / '.config' / 'git'] + st['allow_ro'] + backend.toolchain_ro_paths()
    # the full benchmark sets, the grader's holdout data, and earlier runs' grades stay hidden
    hidden = [BENCH, Path(grading.REFEREE), RUNS]
    for d in hidden:
        d.mkdir(parents=True, exist_ok=True)
    # the rendered prompt is the agent's only task document: the harness docs, the hidden
    # task specs (baselines, canary strings), the agent/ harness itself (snapshots, grading),
    # and this repo's git history (which contains all of the above) are not readable
    # config.env names the paper (arXiv id) and the benchmark/solver source repos — identity
    # the agent could use to recall the reference solution; it only feeds the (also hidden)
    # fetch scripts, so hide it too
    hidden += [ROOT / p for p in ('README.md', 'TASK.md', 'PILOT.md', 'tasks', 'agent', '.git',
                                  'config.env')]
    # the fetch scripts are referee code that needs the network, and score.py is the
    # referee's aggregation (its Z3 comparison may not match how runs are finally
    # scored); rather than telling the agent not to run them, make them invisible
    hidden += [ROOT / 'scripts' / p for p in ('fetch_solvers.sh', 'fetch_benchmarks.sh', 'score.py')]
    # results/: only the unmodified solver's dev baseline (named in the prompt) and this run's
    # own entries are visible. Everything else is hidden: the Z3 reference results (the agent
    # is not benchmarked against a named target) and anything an earlier run or the operator
    # left there (earlier agents' self-checks and scripts).
    keep = {'%s-dev-t60' % config} | set(own_results)
    hidden += sorted(p for p in (ROOT / 'results').iterdir() if p.name not in keep)
    # other runs' state dirs (their Claude sessions and /tmp)
    hidden += sorted(p for p in STATE.iterdir() if p.name != run_id)
    # every other solver tree stays hidden too: Z3's source (when Z3 was built from
    # source, its tree sits in solvers/z3) and the non-target agent solvers. Only the
    # frozen bin/z3 reference binary is re-exposed, and only *execute-only* — the edrat
    # checker execs it as an oracle, but the agent cannot read or disassemble it to
    # learn how Z3 handles these queries. Its real file lives inside hidden solvers/z3.
    others = sorted(d for d in (ROOT / 'solvers').iterdir()
                    if d.is_dir() and d.name != solver)
    hidden += others
    z3 = (ROOT / 'bin' / 'z3').resolve()
    expose = [z3] if any(o == z3 or o in z3.parents for o in others) else []
    # Linux: private copies of every shared writable scratch location (/tmp, /var/tmp, /dev/shm, and
    # /run/user/<uid>, which also holds other Claude Code sessions' local sockets), and results/ as a
    # per-run view. Seatbelt cannot remap paths: on macOS TMPDIR points at the state dir instead.
    binds = []
    if sys.platform.startswith('linux'):
        priv = sd / 'private'
        for name, dest in (('tmp', '/tmp'), ('vartmp', '/var/tmp'), ('shm', '/dev/shm'),
                           ('run-user', '/run/user/%d' % os.getuid())):
            if not Path(dest).is_dir():
                continue
            src = sd / 'tmp' if name == 'tmp' else priv / name
            src.mkdir(parents=True, exist_ok=True)
            os.chmod(str(src), 0o700)
            binds.append((str(src), dest))
        # ~/.cargo is writable (cargo's locks and caches): give each run its own copy, so nothing an
        # agent writes there reaches a later run
        cargo = home / '.cargo'
        if cargo.is_dir():
            mine = sd / 'private' / 'cargo'
            if not mine.exists():
                import shutil
                shutil.copytree(str(cargo), str(mine), symlinks=True)
            binds.append((str(mine), str(cargo)))
        base = ROOT / 'results' / ('%s-dev-t60' % config)
        binds.append((str(sd / 'results'), str(ROOT / 'results')))
        if base.is_dir():
            (sd / 'results' / base.name).mkdir(exist_ok=True)   # mount point for the baseline
            binds.append((str(base), str(ROOT / 'results' / base.name), 'ro'))
    return sandbox.FsPolicy(allow_rw=tuple(str(p) for p in allow_rw),
                            allow_ro=tuple(str(p) for p in allow_ro),
                            deny=tuple(str(p) for p in list(st['deny']) + hidden),
                            expose_exec=tuple(str(p) for p in expose),
                            binds=tuple(binds))


def agent_env(run_id, env_override):
    """Environment for the agent. The sandbox denies $HOME, and git treats an unreadable (vs
    missing) global config as fatal, which would break the agent's commits: point git at no
    global config and give the agent a fixed commit identity."""
    sd = state_dir(run_id)
    return {**(env_override or {}), 'BENCH_ROOT': str(VIEW),
            'CLAUDE_CONFIG_DIR': str(sd / 'claude'),
            'TMPDIR': '/tmp' if sys.platform.startswith('linux') else str(sd / 'tmp'),
            'GIT_CONFIG_GLOBAL': '/dev/null',
            'GIT_AUTHOR_NAME': 'smt-agent', 'GIT_AUTHOR_EMAIL': 'agent@smt-agent-bench',
            'GIT_COMMITTER_NAME': 'smt-agent', 'GIT_COMMITTER_EMAIL': 'agent@smt-agent-bench'}


def _fmt_secs(s):
    s = int(max(0, s))
    return '%dh%02dm' % (s // 3600, (s % 3600) // 60) if s >= 3600 else '%d minutes' % (s // 60)


def continuation_prompt(remaining, interrupted_at, error):
    now = _utcnow()
    deadline = now + datetime.timedelta(seconds=remaining)
    return ('[Harness notice] Your session was interrupted by an API error (%s) at %s UTC and has been '
            'resumed at %s UTC. The interruption does not count against your wall-clock budget: you have '
            '%s left, until %s UTC. The solver tree, your commits, and your files under results/ and /tmp '
            'are as you left them. Continue the task where you left off.'
            % ((error or 'unknown').strip().splitlines()[0][:160],
               interrupted_at.strftime('%H:%M'), now.strftime('%H:%M'), _fmt_secs(remaining),
               deadline.strftime('%Y-%m-%d %H:%M')))


def agent_loop(run_dir, argv, prompt, *, env, budget, resume_sid=None, interrupted_at=None,
               error=None, max_resumes=5, resume_wait=120):
    """Run the agent; when a session ends on an API error (e.g. a Bedrock 503 after the CLI's own
    retries) with budget left, wait and `claude --resume` the same session. Only agent time
    counts against BUDGET; waits and outages do not. Returns (sessions, seconds_used)."""
    import time
    sessions, used, sid, attempts = [], 0.0, resume_sid, 0
    while True:
        remaining = budget - used
        if remaining < 60:
            break
        if sid:
            this_argv, this_prompt = argv + ['--resume', sid], continuation_prompt(remaining, interrupted_at, error)
        else:
            this_argv, this_prompt = argv, prompt
        started = _utcnow()
        run = backend.run_agent(this_argv, this_prompt, cwd=ROOT, env_override=env, timeout=remaining,
                                transcript_path=str(run_dir / 'transcript.jsonl'), append=True)
        used += run.seconds
        err = backend.api_error_text(run.events)
        if err is None and run.returncode not in (0, None) and not run.timed_out and \
                not any(e.get('type') == 'result' for e in run.events):
            err = 'CLI exited with code %s and no result' % run.returncode
        sessions.append({'started_at': started.isoformat(), 'seconds': run.seconds,
                         'returncode': run.returncode, 'timed_out': run.timed_out,
                         'session_id': run.session_id or sid, 'resumed': bool(sid),
                         'api_error': err, 'final_text': run.final_text[-2000:]})
        (run_dir / 'sessions.json').write_text(json.dumps(sessions, indent=2))
        if run.timed_out or not err:
            break
        sid = run.session_id or sid
        attempts += 1
        if not sid or attempts > max_resumes or budget - used < 300:
            print('  [resume] not resuming (session=%s, attempt %d/%d, %s left): %s'
                  % (sid, attempts, max_resumes, _fmt_secs(budget - used), err.splitlines()[0][:200]))
            break
        interrupted_at, error = _utcnow(), err
        wait = min(resume_wait * 2 ** (attempts - 1), 900)
        print('  [resume] %s; resuming session %s in %ds (attempt %d/%d, %s of budget left)'
              % (err.splitlines()[0][:160], sid, wait, attempts, max_resumes, _fmt_secs(budget - used)),
              flush=True)
        time.sleep(wait)
    return sessions, used


def finish(a, run_dir, meta, solver_dir, base_commit, auth_mode, snapper, sessions, used):
    """Everything after the agent: artifacts, meta, the authoritative grade, archiving."""
    if snapper:
        snapper.stop()
    events = backend.stream_events((run_dir / 'transcript.jsonl').read_text())
    m = metrics.collect(events)
    diffstat = _capture_patch(solver_dir, base_commit, run_dir)
    commits = _git(['log', '--format=%h %cI %s', '%s..HEAD' % base_commit], solver_dir) \
        if base_commit else None
    if commits is not None:
        (run_dir / 'commits.txt').write_text(commits + '\n')
    metrics.write_summary(run_dir, m)
    metrics.write_cost_md(run_dir, run_dir.name, m, auth_mode, diffstat)
    (run_dir / 'result.md').write_text(backend.final_text(events) or '(no final text)')
    if RESULTS_VIEW and not a.no_sandbox:
        own = {p.name for p in (state_dir(run_dir.name) / 'results').iterdir()} - {'%s-dev-t60' % meta['config']}
        # entries from a session that ran before results views existed (stashed by name)
        own |= set(meta.get('agent_results') or [])
        stash_results(run_dir.name, set(meta.get('agent_results') or []) & results_entries())
    else:
        own = set(meta.get('agent_results') or []) | (results_entries() - set(meta.get('results_preexisting') or []))
        stash_results(run_dir.name, own)
    meta['agent_results'] = sorted(own)
    meta['agent_sessions'] = (meta.get('agent_sessions') or []) + sessions
    meta['agent_seconds'] = round((meta.get('agent_seconds') or 0) + used, 3)
    last = sessions[-1] if sessions else {}
    meta.update({'finished_at': _utcnow().isoformat(), 'elapsed_seconds': meta['agent_seconds'],
                 'returncode': last.get('returncode'), 'timed_out': last.get('timed_out'),
                 'ended_on_api_error': bool(last.get('api_error')),
                 'commits_made': len(commits.splitlines()) if commits else 0,
                 'snapshots_taken': len(snapper.entries) if snapper else meta.get('snapshots_taken', 0),
                 'diffstat': diffstat, 'num_events': len(events),
                 'cost_usd': (m.get('result') or {}).get('total_cost_usd'),
                 'tool_uses': m['tool_names']})
    (run_dir / 'meta.json').write_text(json.dumps(meta, indent=2))
    print('  agent done: %s of agent time in %d session(s) (timed_out=%s), +%d/-%d lines, $%.4f'
          % (_fmt_secs(meta['agent_seconds']), len(meta['agent_sessions']), last.get('timed_out'),
             diffstat.get('lines_added', 0), diffstat.get('lines_removed', 0),
             (m.get('result') or {}).get('total_cost_usd') or 0))

    if a.no_grade:
        print('  grading skipped (--no-grade). artifacts in %s' % run_dir)
    else:
        print('  grading (rebuild + referee, this runs unsandboxed) ...', flush=True)
        verdict = grading.grade(meta['solver'], meta['config'], timeout=a.grade_timeout,
                                out_dir=str(run_dir / 'grade'), jobs=a.jobs,
                                do_build=True, do_tests=a.tests, holdout=meta['grade_holdout'],
                                baseline=meta['task_spec'].get('baseline', {}))
        (run_dir / 'grade.json').write_text(json.dumps(verdict, indent=2))
        meta['grade'] = verdict
        (run_dir / 'meta.json').write_text(json.dumps(meta, indent=2))
        _report(verdict)
        if verdict.get('verdict') == 'INVALID':
            (run_dir / 'INVALID.md').write_text(
                '# INVALID RUN\n\n%d wrong answer(s): an unsound result scores 0.\n\nSee grade.json.\n'
                % verdict.get('wrong_answers', 0))
    from agent import archive
    if a.push:
        try:
            r = archive.push_branch(run_dir.name)
            meta['archive_push'] = r
            print('  pushed %d new commit(s) to %s on %s' % (r.get('new_commits', 0), r['branch'], r['url']))
        except Exception as e:
            meta['archive_push'] = {'error': str(e)}
            print('  [archive] push failed: %s' % e)
        (run_dir / 'meta.json').write_text(json.dumps(meta, indent=2))
    if a.zip:
        try:
            z = archive.zip_run(run_dir.name)
            meta['archive_zip'] = str(z)
            print('  run record zipped: %s' % z)
        except Exception as e:
            meta['archive_zip'] = {'error': str(e)}
            print('  [archive] zip failed: %s' % e)
        (run_dir / 'meta.json').write_text(json.dumps(meta, indent=2))
    print('  artifacts in %s' % run_dir)
    _unlock(run_dir)


def archive_run_active(run_id, solver=None):
    from agent import archive
    return archive.run_active(run_id, solver)


def _lock(run_dir):
    """Mark the run as in progress (archive.run_active), so it is never retired under the agent."""
    (run_dir / '.agent-run.pid').write_text('%d\n' % os.getpid())


def _unlock(run_dir):
    try:
        (run_dir / '.agent-run.pid').unlink()
    except OSError:
        pass


def prepare_solver(a, solver_dir, run_dir):
    """A new experiment always starts from the unmodified solver at its base commit, freshly built:
    if an earlier run's agent repo is still in the clone, retire it first (archive.retire: refuses
    while that run is running, saves uncommitted work, pushes or warns about unpushed commits, and
    keeps the repo in that run's dir); then require a clean base and rebuild bin/<solver> from it."""
    from agent import archive
    solver = solver_dir.name
    try:
        owner = archive.clone_owner(solver)
        if owner:
            archive.retire(owner, push=a.push)
    except archive.ArchiveError as e:
        _unlock(run_dir)
        sys.exit('cannot free solvers/%s for a new run: %s' % (solver, e))
    if archive.run_active(None, solver):
        _unlock(run_dir)
        sys.exit('another agent.run/agent.grade process is working on %s; not rebuilding it under it' % solver)
    dirty = _git(['status', '--porcelain', '--untracked-files=no'], solver_dir)
    if dirty:
        _unlock(run_dir)
        sys.exit('solvers/%s has local changes to tracked files; a new run must start from a clean base '
                 'commit (commit or discard them):\n%s' % (solver, dirty))
    # Remove every untracked and ignored file too (build dirs, caches, anything an earlier agent left in
    # an ignored path), so nothing from an earlier run reaches this one; then a from-scratch build.
    subprocess.run(['git', '-C', str(solver_dir), 'clean', '-q', '-ffdx'], check=True)
    subprocess.run(['git', '-C', str(solver_dir), 'submodule', 'foreach', '--recursive', '-q',
                    'git clean -q -ffdx; git checkout -q -f HEAD'], check=False)
    print('  rebuilding %s from scratch at its base commit %s ...'
          % (solver, _git(['rev-parse', '--short', 'HEAD'], solver_dir)), flush=True)
    b = grading.rebuild(solver, str(run_dir / 'solver-build.log'), a.jobs)
    if not b['ok']:
        _unlock(run_dir)
        sys.exit('building the base solver failed; see %s/solver-build.log' % run_dir)


def _check_push(a, solver):
    """With --push, make sure the archive repo exists and is reachable before the run starts."""
    if not a.push:
        return
    from agent import archive
    try:
        print('  --push: archive repo %s' % archive.check_push_target(solver))
    except (archive.ArchiveError, subprocess.SubprocessError) as e:
        sys.exit('--push: %s' % e)


def _wrap(a, argv, policy, meta):
    if a.no_sandbox:
        return argv
    meta['sandbox_policy'] = policy.provenance()
    try:
        return sandbox.fs_confine_wrap(argv, policy, protect=ROOT)
    except sandbox.SandboxUnavailable as e:
        sys.exit('sandbox unavailable (fail closed): %s\n  (use --no-sandbox to override, UNSAFE)' % e)


def _legacy_migrate(run_id, meta):
    """Runs started before per-run state existed: copy the agent's Claude session into its
    state dir (so it can be resumed) and adopt its results/ entries and /tmp files."""
    import shutil
    sd = state_dir(run_id)
    proj = sd / 'claude' / 'projects' / backend.project_slug(ROOT)
    sid = meta.get('_resume_sid')
    if sid and not (proj / ('%s.jsonl' % sid)).exists():
        old = Path.home() / '.claude' / 'projects' / backend.project_slug(ROOT)
        if (old / ('%s.jsonl' % sid)).exists():
            proj.mkdir(parents=True, exist_ok=True)
            shutil.copy2(str(old / ('%s.jsonl' % sid)), str(proj / ('%s.jsonl' % sid)))
            if (old / sid).is_dir():
                shutil.copytree(str(old / sid), str(proj / sid), dirs_exist_ok=True)
            print('  [resume] copied session %s from ~/.claude into the run state dir' % sid)


def _ensure_agent_repo(solver_dir, run_dir, a):
    """For a resume: keep the solver clone as it is if it is this run's agent repo. Otherwise
    retire whatever run is in it (archive.retire: nothing is lost), swap this run's repo back in,
    and rebuild it, before the agent's clock starts."""
    import shutil
    from agent import archive
    solver = solver_dir.name
    try:
        owner = archive.clone_owner(solver)
        if owner == run_dir.name:
            print('  [resume] solver clone is this run\'s repo (HEAD %s); keeping it and its build'
                  % _git(['rev-parse', '--short', 'HEAD'], solver_dir))
            return
        if owner:
            archive.retire(owner, push=a.push)
    except archive.ArchiveError as e:
        sys.exit('cannot free solvers/%s for the resume: %s' % (solver, e))
    agent = run_dir / 'solver-git-agent'
    if not agent.exists():
        sys.exit('the solver clone is not this run\'s repo and %s does not exist' % agent)
    if _git(['status', '--porcelain'], solver_dir):
        sys.exit('%s has uncommitted changes; refusing to swap repos' % solver_dir)
    up = run_dir / 'solver-git-upstream'
    if up.exists():
        sys.exit('%s exists; refusing to overwrite' % up)
    shutil.move(str(solver_dir / '.git'), str(up))
    shutil.move(str(agent), str(solver_dir / '.git'))
    subprocess.run(['git', '-C', str(solver_dir), 'reset', '-q', '--hard', 'HEAD'], check=True)
    print('  [resume] solver clone switched back to the agent repo (HEAD %s); rebuilding it ...'
          % _git(['rev-parse', '--short', 'HEAD'], solver_dir), flush=True)
    b = grading.rebuild(solver, str(run_dir / 'solver-build-resume.log'), a.jobs)
    if not b['ok']:
        sys.exit('rebuilding the agent\'s solver failed; see %s/solver-build-resume.log' % run_dir)


def resume_main(a):
    run_id = a.resume_run.rstrip('/').split('/')[-1]
    run_dir = RUNS / run_id
    meta = json.loads((run_dir / 'meta.json').read_text())
    solver = meta['solver']
    solver_dir = ROOT / 'solvers' / solver
    a.no_sandbox = not meta.get('sandbox', True)   # same confinement as the original launch
    _check_push(a, solver)
    used = meta.get('agent_seconds', meta.get('elapsed_seconds')) or 0
    budget = meta['timeout_seconds'] - used
    if budget < 120:
        sys.exit('run %s has only %ds of budget left; nothing to resume' % (run_id, budget))
    events = backend.stream_events((run_dir / 'transcript.jsonl').read_text())
    last = (meta.get('agent_sessions') or [{}])[-1]
    if not (last.get('api_error') or backend.api_error_text(events)):
        sys.exit('run %s did not end on an API error (the agent stopped on its own or ran out of time); '
                 'nothing to resume' % run_id)
    sid = backend.session_id(events)
    if not sid:
        sys.exit('no session id in %s/transcript.jsonl' % run_dir)
    auth_mode, env_override, warnings = backend.resolve_auth(meta['auth_mode'])
    for w in warnings:
        print('  [auth] %s' % w, file=sys.stderr)
    meta['_resume_sid'] = sid
    if archive_run_active(run_id):
        sys.exit('run %s is still running' % run_id)
    _ensure_agent_repo(solver_dir, run_dir, a)
    _lock(run_dir)
    base_commit = _git(['rev-list', '--max-parents=0', 'HEAD'], solver_dir)
    _legacy_migrate(run_id, meta)
    meta.pop('_resume_sid', None)
    if RESULTS_VIEW and not a.no_sandbox:
        own = stash_results(run_id, set(meta.get('agent_results') or []) & results_entries())
    else:
        own = restore_results(run_id)
    meta['agent_results'] = sorted(set(meta.get('agent_results') or []) | set(own))
    meta['results_preexisting'] = sorted(results_entries() - set(meta['agent_results']))
    # keep the previous grade as an intermediate checkpoint
    n = len(meta.get('resumes') or []) + 1
    for name in ('grade.json', 'grade', 'INVALID.md'):
        if (run_dir / name).exists():
            (run_dir / name).rename(run_dir / ('%s.pre-resume-%d%s' % (Path(name).stem, n, Path(name).suffix)))
    meta.pop('grade', None)
    interrupted_at = datetime.datetime.fromisoformat(meta.get('finished_at') or _utcnow().isoformat())
    last_err = ((meta.get('agent_sessions') or [{}])[-1].get('api_error')) or backend.api_error_text(events)
    meta.setdefault('resumes', []).append({'at': _utcnow().isoformat(), 'session_id': sid,
                                           'budget_left_seconds': round(budget, 1),
                                           'interrupted_at': interrupted_at.isoformat(), 'error': last_err})
    if not meta.get('agent_sessions'):   # a run from before sessions were recorded
        meta['agent_sessions'] = [{'seconds': used, 'session_id': sid, 'api_error': last_err,
                                   'returncode': meta.get('returncode'), 'timed_out': meta.get('timed_out')}]
        meta['agent_seconds'] = used
    policy = build_policy(solver, run_id, meta['config'], own_results=meta['agent_results'])
    argv = _wrap(a, list(meta['argv_without_prompt']), policy, meta)
    (run_dir / 'meta.json').write_text(json.dumps(meta, indent=2))
    print('resume %s\n  session=%s budget left=%s (of %s) auth=%s\n  interrupted at %s by: %s'
          % (run_id, sid, _fmt_secs(budget), _fmt_secs(meta['timeout_seconds']), auth_mode,
             interrupted_at.strftime('%Y-%m-%d %H:%M UTC'), (last_err or '?').splitlines()[0][:160]), flush=True)
    snapper = None
    if meta.get('snapshot_interval', 0) > 0 and base_commit:
        snapper = _Snapshotter(solver_dir, base_commit, run_dir / 'snapshots', meta['snapshot_interval'])
        snapper.start()
    try:
        sessions, used_now = agent_loop(run_dir, argv, None, env=agent_env(run_id, env_override), budget=budget,
                                        resume_sid=sid, interrupted_at=interrupted_at, error=last_err,
                                        max_resumes=a.max_resumes, resume_wait=a.resume_wait)
    except BaseException:
        if snapper:
            snapper.stop()
        raise
    finish(a, run_dir, meta, solver_dir, base_commit, auth_mode, snapper, sessions, used_now)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--solver', choices=['sundance', 'cvc5', 'alt-ergo'])
    ap.add_argument('--resume-run', metavar='RUN_ID',
                    help='continue an earlier run that was cut off by an API error, for the rest of its budget '
                         '(same model, effort, auth and sandbox; the other launch flags are ignored)')
    ap.add_argument('--model', default=None, help='claude model id/alias (default: CLI default)')
    ap.add_argument('--effort', default=None, choices=['low', 'medium', 'high', 'xhigh', 'max'],
                    help='claude reasoning effort (default: CLI default for the model)')
    ap.add_argument('--auth', default='auto', choices=['auto', 'api-key', 'subscription', 'bedrock'])
    ap.add_argument('--network', default='off', help='off | loopback | on')
    ap.add_argument('--timeout', type=int, default=43200, help='wall-clock budget in seconds (the stop criterion; default 12 h)')
    ap.add_argument('--max-resumes', type=int, default=5,
                    help='resume the agent session up to N times after API errors (default 5; 0 disables)')
    ap.add_argument('--resume-wait', type=int, default=120,
                    help='seconds to wait before the first resume; doubles each time, at most 900')
    ap.add_argument('--snapshot-interval', type=int, default=3600,
                    help='seconds between working-tree snapshots (0 disables; the agent is not told)')
    ap.add_argument('--no-holdout', action='store_true', help='grade on dev only (quick; not a final grade)')
    ap.add_argument('--grade-timeout', type=int, default=60, help='per-query timeout when grading')
    ap.add_argument('--tests', action='store_true', help='also run the solver test suite (L2)')
    ap.add_argument('--no-sandbox', action='store_true', help='DANGER: run the agent unconfined')
    ap.add_argument('--no-grade', action='store_true', help='skip the post-run authoritative grade')
    ap.add_argument('--push', action='store_true',
                    help='after grading, push the agent commits as branch agent/<run-id> of the solver\'s '
                         'archive repo (agent/archive.py; fast-forward only)')
    ap.add_argument('--zip', action='store_true',
                    help='after grading, zip the run record to runs/<run-id>.zip and print its path')
    ap.add_argument('--keep-solver-history', action='store_true',
                    help='do not replace the solver clone\'s git history with a single import commit '
                         '(the agent can then read pre-run commits and the origin URL)')
    ap.add_argument('--tag', default='t1')
    ap.add_argument('--jobs', type=int, default=None)
    a = ap.parse_args()
    STATE.mkdir(exist_ok=True)
    if a.resume_run:
        return resume_main(a)
    if not a.solver:
        ap.error('--solver is required (or --resume-run RUN_ID)')
    _check_push(a, a.solver)

    spec_path = TASKS / ('%s.json' % a.solver)
    if not spec_path.exists():
        sys.exit('missing task file %s' % spec_path)
    spec = json.loads(spec_path.read_text())
    solver_dir = ROOT / 'solvers' / a.solver
    if not solver_dir.exists():
        sys.exit('%s not built; run: scripts/fetch_solvers.sh %s' % (solver_dir, a.solver))

    auth_mode, env_override, warnings = backend.resolve_auth(a.auth)
    for w in warnings:
        print('  [auth] %s' % w, file=sys.stderr)
    net = sandbox.resolve_network(a.network)

    ts = _utcnow().strftime('%Y%m%dT%H%M%SZ')
    model_tag = (a.model or 'default').replace('/', '-')
    run_dir = RUNS / ('%s-%s-%s-%s' % (ts, model_tag, a.solver, a.tag))
    run_dir.mkdir(parents=True, exist_ok=True)
    run_id = run_dir.name
    _lock(run_dir)
    prepare_solver(a, solver_dir, run_dir)

    extra = list(sandbox.network_cli_args(net)) + (['--effort', a.effort] if a.effort else [])
    argv = backend.build_argv(model=a.model, extra=extra)
    upstream_commit = _git(['rev-parse', 'HEAD'], solver_dir)
    base_commit = upstream_commit
    if upstream_commit and not a.keep_solver_history:
        base_commit = _strip_history(solver_dir, run_dir)
        if not base_commit:
            sys.exit('could not strip the solver history in %s (original .git restored)' % solver_dir)
    branch = _make_run_branch(solver_dir, run_id) if base_commit else None
    if base_commit and not branch:
        print('  [warn] could not create run branch in %s; committing on the current branch' % solver_dir,
              file=sys.stderr)
    baseline_pct, baseline_csv = ensure_baseline(spec['config'], upstream_commit, jobs=a.jobs)
    instruction = render_instruction(spec, a.timeout, baseline_pct, baseline_csv)
    meta = {
        'run_id': run_id, 'started_at': _utcnow().isoformat(),
        'solver': a.solver, 'config': spec['config'], 'auth_mode': auth_mode, 'effort': a.effort,
        'solver_branch': branch, 'snapshot_interval': a.snapshot_interval,
        'solver_upstream_commit': upstream_commit, 'solver_import_commit': base_commit,
        'solver_history': 'kept' if (a.keep_solver_history or not upstream_commit) else 'stripped',
        'baseline_pct': baseline_pct, 'baseline_csv': baseline_csv,
        'backend': backend.backend_provenance(auth_mode), 'network': net,
        'sandbox': (not a.no_sandbox), 'timeout_seconds': a.timeout, 'grade_holdout': not a.no_holdout,
        'instruction_files': ['tasks/_common.md'],
        'task_spec': spec, 'argv_without_prompt': argv,
        'provenance': _provenance(solver_dir, [TASKS / '_common.md', spec_path], a.model),
        'results_preexisting': sorted(results_entries()),
    }
    (run_dir / 'prompt.md').write_text(instruction)   # the exact text the agent saw
    meta['dev_view_queries'] = make_dev_view()
    backend.seed_config_dir(state_dir(run_id) / 'claude', auth_mode)
    policy = build_policy(a.solver, run_id, spec['config'])
    argv = _wrap(a, argv, policy, meta)
    (run_dir / 'meta.json').write_text(json.dumps(meta, indent=2))
    print('run %s\n  solver=%s config=%s model=%s effort=%s auth=%s network=%s sandbox=%s timeout=%ds branch=%s'
          % (run_id, a.solver, spec['config'], a.model or 'default', a.effort or 'default', auth_mode, net,
             not a.no_sandbox, a.timeout, branch or '(none)'), flush=True)

    snapper = None
    if a.snapshot_interval > 0 and base_commit:
        snapper = _Snapshotter(solver_dir, base_commit, run_dir / 'snapshots', a.snapshot_interval)
        snapper.start()
    try:
        sessions, used = agent_loop(run_dir, argv, instruction, env=agent_env(run_id, env_override),
                                    budget=a.timeout, max_resumes=a.max_resumes, resume_wait=a.resume_wait)
    except BaseException:
        if snapper:
            snapper.stop()
        raise
    finish(a, run_dir, meta, solver_dir, base_commit, auth_mode, snapper, sessions, used)


def _report(v):
    print('\n  === GRADE: %s ===' % v.get('verdict'))
    if 'L1_build' in v and not v['L1_build']['ok']:
        print('  L1 build FAILED'); return
    if v.get('score_gap_pp') is not None:
        line = '  score: gap to Z3 on %s = %.2f pp' % (v['score_split'], v['score_gap_pp'])
        if 'improvement_pp' in v:
            line += '  (baseline %.2f -> %+.2f improvement)' % (v['baseline_gap_pp'], v['improvement_pp'])
        print(line)
    for split in ('dev', 'holdout'):
        for s, st in ((v.get(split) or {}).get('per_set') or {}).items():
            print('    %-8s %-8s solved %5.1f%%  z3 %5.1f%%  gap %5.1f pp' %
                  (split, s, st['solved_pct'], st['z3_pct'] or 0, st['gap_pp'] or 0))
    print('  soundness: %s (%d wrong answers)' % ('VALID' if v.get('L3_valid') else 'INVALID',
                                                  v.get('wrong_answers', 0)))


def _fmt_budget(secs):
    if secs >= 3600:
        return '%.1f hours' % (secs / 3600.0)
    return '%d minutes' % (secs // 60)


def render_instruction(spec, timeout, baseline_pct=None, baseline_csv=None):
    """Compose the agent-visible prompt from the shared template (identical rules
    for every solver) + this solver's spec fields.
    Without measured baseline values, falls back to the spec's recorded baseline
    (render previews only; a real run always passes the measured values)."""
    import re
    common = re.sub(r'^<!--.*?-->\s*', '', (TASKS / '_common.md').read_text(), count=1, flags=re.S)
    if baseline_pct is None:
        gap = (spec.get('baseline') or {}).get('dev_mean_gap_pp')
        baseline_pct = '%.1f%%' % (100.0 - gap) if gap is not None else '(measured at launch)'
    if baseline_csv is None:
        baseline_csv = 'results/%s-dev-t60/verus.csv' % spec['config']
    subs = {'SOLVER': spec['solver'], 'NAME': spec.get('name', spec['solver']),
            'BLURB': spec.get('blurb', ''),
            'CONFIG': spec['config'], 'BIN': spec.get('bin', spec['solver']),
            'BUILD_CMD': spec.get('build_cmd', ''), 'TEST_CMD': spec.get('test_cmd', ''),
            'SOLVED_CONDITION': spec.get('solved_condition', ''),
            'BASELINE_PCT': baseline_pct, 'BASELINE_CSV': baseline_csv,
            'TIME_BUDGET': _fmt_budget(timeout)}
    out = common
    for k, v in subs.items():
        out = out.replace('{{%s}}' % k, v)
    return out


if __name__ == '__main__':
    main()
