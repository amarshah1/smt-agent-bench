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
  3. build the FS sandbox (write only to solvers/<solver> + results + build caches;
     everything else read-only; benchmarks/, .referee/, runs/ and the other solver
     trees unreadable) and the network policy. The agent sees only the dev split,
     through a view of the benchmarks (.bench-view/, BENCH_ROOT). Then launch the
     agent with the task instruction as its prompt. While it runs, snapshot the
     solver's working-tree diff hourly into runs/<id>/snapshots/ (the agent is not
     told and cannot see them)
  4. save transcript.jsonl, summary.json, COST.md, result.md, patch.diff, commits.txt
  5. rebuild + re-measure on dev and holdout with the frozen referee (agent/grade.py)
     -> grade.json; the headline score is the holdout gap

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

    def run(self):
        n = 0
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


def build_policy(solver):
    """FS allowlist: write only solvers/<solver> + results + build caches; the rest
    of the repo (scripts, edrat-check, benchmarks, bin/z3, tools) is read-only;
    home is denied. This is how the referee-integrity rule is enforced."""
    st = backend.claude_state_paths()
    home = Path.home()
    allow_rw = [ROOT / 'solvers' / solver, ROOT / 'results', home / '.cargo'] + st['allow_rw']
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
    # the Z3 reference results are the referee's; the agent is not benchmarked against a
    # named target, so it does not get to browse them
    hidden += sorted((ROOT / 'results').glob('z3-*'))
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
    return sandbox.FsPolicy(allow_rw=tuple(str(p) for p in allow_rw),
                            allow_ro=tuple(str(p) for p in allow_ro),
                            deny=tuple(str(p) for p in list(st['deny']) + hidden),
                            expose_exec=tuple(str(p) for p in expose))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--solver', required=True, choices=['sundance', 'cvc5', 'alt-ergo'])
    ap.add_argument('--model', default=None, help='claude model id/alias (default: CLI default)')
    ap.add_argument('--effort', default=None, choices=['low', 'medium', 'high', 'xhigh', 'max'],
                    help='claude reasoning effort (default: CLI default for the model)')
    ap.add_argument('--auth', default='auto', choices=['auto', 'api-key', 'subscription', 'bedrock'])
    ap.add_argument('--network', default='off', help='off | loopback | on')
    ap.add_argument('--timeout', type=int, default=43200, help='wall-clock budget in seconds (the stop criterion; default 12 h)')
    ap.add_argument('--snapshot-interval', type=int, default=3600,
                    help='seconds between working-tree snapshots (0 disables; the agent is not told)')
    ap.add_argument('--no-holdout', action='store_true', help='grade on dev only (quick; not a final grade)')
    ap.add_argument('--grade-timeout', type=int, default=60, help='per-query timeout when grading')
    ap.add_argument('--tests', action='store_true', help='also run the solver test suite (L2)')
    ap.add_argument('--no-sandbox', action='store_true', help='DANGER: run the agent unconfined')
    ap.add_argument('--no-grade', action='store_true', help='skip the post-run authoritative grade')
    ap.add_argument('--keep-solver-history', action='store_true',
                    help='do not replace the solver clone\'s git history with a single import commit '
                         '(the agent can then read pre-run commits and the origin URL)')
    ap.add_argument('--tag', default='t1')
    ap.add_argument('--jobs', type=int, default=None)
    a = ap.parse_args()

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

    extra = list(sandbox.network_cli_args(net)) + (['--effort', a.effort] if a.effort else [])
    argv = backend.build_argv(model=a.model, extra=extra)
    upstream_commit = _git(['rev-parse', 'HEAD'], solver_dir)
    base_commit = upstream_commit
    if upstream_commit and not a.keep_solver_history:
        base_commit = _strip_history(solver_dir, run_dir)
        if not base_commit:
            sys.exit('could not strip the solver history in %s (original .git restored)' % solver_dir)
    branch = _make_run_branch(solver_dir, run_dir.name) if base_commit else None
    if base_commit and not branch:
        print('  [warn] could not create run branch in %s; committing on the current branch' % solver_dir,
              file=sys.stderr)
    baseline_pct, baseline_csv = ensure_baseline(spec['config'], upstream_commit, jobs=a.jobs)
    instruction = render_instruction(spec, a.timeout, baseline_pct, baseline_csv)
    meta = {
        'run_id': run_dir.name, 'started_at': _utcnow().isoformat(),
        'solver': a.solver, 'config': spec['config'], 'auth_mode': auth_mode, 'effort': a.effort,
        'solver_branch': branch, 'snapshot_interval': a.snapshot_interval,
        'solver_upstream_commit': upstream_commit,
        'solver_history': 'kept' if (a.keep_solver_history or not upstream_commit) else 'stripped',
        'baseline_pct': baseline_pct, 'baseline_csv': baseline_csv,
        'backend': backend.backend_provenance(auth_mode), 'network': net,
        'sandbox': (not a.no_sandbox), 'timeout_seconds': a.timeout, 'grade_holdout': not a.no_holdout,
        'instruction_files': ['tasks/_common.md'],
        'task_spec': spec, 'argv_without_prompt': argv,
        'provenance': _provenance(solver_dir, [TASKS / '_common.md', spec_path], a.model),
    }
    (run_dir / 'prompt.md').write_text(instruction)   # the exact text the agent saw
    meta['dev_view_queries'] = make_dev_view()
    # The sandbox denies $HOME, and git treats an unreadable (vs missing) global config
    # as fatal — which would break the agent's commits. Point git at no global config
    # and give the agent a fixed commit identity.
    env_override = {**(env_override or {}), 'BENCH_ROOT': str(VIEW),
                    'GIT_CONFIG_GLOBAL': '/dev/null',
                    'GIT_AUTHOR_NAME': 'smt-agent', 'GIT_AUTHOR_EMAIL': 'agent@smt-agent-bench',
                    'GIT_COMMITTER_NAME': 'smt-agent', 'GIT_COMMITTER_EMAIL': 'agent@smt-agent-bench'}
    if not a.no_sandbox:
        policy = build_policy(a.solver)
        meta['sandbox_policy'] = policy.provenance()
        try:
            argv = sandbox.fs_confine_wrap(argv, policy, protect=ROOT)
        except sandbox.SandboxUnavailable as e:
            sys.exit('sandbox unavailable (fail closed): %s\n  (use --no-sandbox to override, UNSAFE)' % e)
    (run_dir / 'meta.json').write_text(json.dumps(meta, indent=2))
    print('run %s\n  solver=%s config=%s model=%s effort=%s auth=%s network=%s sandbox=%s timeout=%ds branch=%s'
          % (run_dir.name, a.solver, spec['config'], a.model or 'default', a.effort or 'default', auth_mode, net,
             not a.no_sandbox, a.timeout, branch or '(none)'))

    snapper = None
    if a.snapshot_interval > 0 and base_commit:
        snapper = _Snapshotter(solver_dir, base_commit, run_dir / 'snapshots', a.snapshot_interval)
        snapper.start()
    try:
        run = backend.run_agent(argv, instruction, cwd=ROOT, env_override=env_override,
                                timeout=a.timeout, transcript_path=str(run_dir / 'transcript.jsonl'))
    finally:
        if snapper:
            snapper.stop()
    m = metrics.collect(run.events)
    diffstat = _capture_patch(solver_dir, base_commit, run_dir)
    commits = _git(['log', '--format=%h %cI %s', '%s..HEAD' % base_commit], solver_dir) \
        if base_commit else None
    if commits is not None:
        (run_dir / 'commits.txt').write_text(commits + '\n')
    metrics.write_summary(run_dir, m)
    metrics.write_cost_md(run_dir, run_dir.name, m, auth_mode, diffstat)
    (run_dir / 'result.md').write_text(run.final_text or '(no final text)')

    meta.update({'finished_at': _utcnow().isoformat(), 'elapsed_seconds': run.seconds,
                 'returncode': run.returncode, 'timed_out': run.timed_out,
                 'commits_made': len(commits.splitlines()) if commits else 0,
                 'snapshots_taken': len(snapper.entries) if snapper else 0,
                 'diffstat': diffstat, 'num_events': len(run.events),
                 'cost_usd': (m.get('result') or {}).get('total_cost_usd'),
                 'tool_uses': m['tool_names']})
    (run_dir / 'meta.json').write_text(json.dumps(meta, indent=2))
    print('  agent done in %.0fs (timed_out=%s), +%d/-%d lines, $%.4f'
          % (run.seconds, run.timed_out, diffstat.get('lines_added', 0), diffstat.get('lines_removed', 0),
             (m.get('result') or {}).get('total_cost_usd') or 0))

    if a.no_grade:
        print('  grading skipped (--no-grade). artifacts in %s' % run_dir)
        return
    print('  grading (rebuild + referee, this runs unsandboxed) ...')
    verdict = grading.grade(a.solver, spec['config'], timeout=a.grade_timeout,
                            out_dir=str(run_dir / 'grade'), jobs=a.jobs,
                            do_build=True, do_tests=a.tests, holdout=not a.no_holdout,
                            baseline=spec.get('baseline', {}))
    (run_dir / 'grade.json').write_text(json.dumps(verdict, indent=2))
    meta['grade'] = verdict
    (run_dir / 'meta.json').write_text(json.dumps(meta, indent=2))
    _report(verdict)
    if verdict.get('verdict') == 'INVALID':
        (run_dir / 'INVALID.md').write_text(
            '# INVALID RUN\n\n%d wrong answer(s): an unsound result scores 0.\n\nSee grade.json.\n'
            % verdict.get('wrong_answers', 0))
    print('  artifacts in %s' % run_dir)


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
