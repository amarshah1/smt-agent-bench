#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Archive a finished (or resumed) run: push the agent's solver commits as a branch of the
solver's archive repo, and zip the run record and upload it to Google Drive.

  python3 -m agent.archive push    RUN_ID [--url URL]   # branch agent/<run-id> -> archive repo
  python3 -m agent.archive zip     RUN_ID               # -> runs/<run-id>.zip
  python3 -m agent.archive upload  RUN_ID [--remote R]  # zip + rclone copy to Google Drive
  python3 -m agent.archive restore-solver RUN_ID        # put the solver clone back at its base

`agent.run --push --upload` does push + upload automatically after grading.

Branch push. run.py strips the solver's history: the agent commits on top of a one-commit
repo ("import solver source", same tree as the upstream base commit). The pushed branch
replays every agent commit's *tree* onto the real upstream base commit, so on GitHub it
reads as ordinary commits on top of the base (the archive repo's main). The replay needs no
merges (each commit's tree is a full snapshot) and is deterministic: author, committer and
both dates are copied from the agent's commit. A run that is resumed and pushed again
extends the same branch: commits already on the remote branch (matched by author date,
author and subject) are kept, only the new ones are appended, so the push is always a
fast-forward. Nothing is ever force-pushed. The work happens in a throwaway bare repo that
borrows objects from the local clones (git alternates), so nothing is copied.

Run record. runs/<run-id>/ (meta, prompt, transcript, cost, result, patch, commits,
snapshots, grade) plus the agent's per-run state from .agent-state/<run-id>/ (its own
results/ dirs and its Claude Code session files), plus the agent's solver repo as a git
bundle. Left out: solver-git-upstream (the upstream solver's history, reproducible),
the agent's /tmp (scratch: perf data, query copies; often GBs) and any stored credentials.
Upload uses rclone (https://rclone.org) with a Google Drive remote; see agent/README.md.
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RUNS = ROOT / 'runs'
STATE = ROOT / '.agent-state'

# Private archive repos for the solver base states and agent branches (see PILOT.md §8).
# Pushed by URL: the clones' .git/config keeps only the upstream origin (the clones are
# agent-visible). Override per solver with ARCHIVE_URL_<SOLVER> (e.g. ARCHIVE_URL_CVC5).
ARCHIVE_REPOS = {
    'sundance': 'https://github.com/LeyiCui-Angel/sundance-smtbench.git',
    'cvc5': 'https://github.com/LeyiCui-Angel/cvc5-smtbench.git',
    'alt-ergo': 'https://github.com/LeyiCui-Angel/alt-ergo-smtbench.git',
}
# The shared Google Drive folder for run records, addressed by folder id through an rclone remote
# named `gdrive` (any Drive remote of an account with access to the folder works).
DRIVE_FOLDER_ID = '11ylnfOvIWU7MYVWhRugDNTlqbyO2zjRJ'
DEFAULT_DRIVE_REMOTE = os.environ.get('ARCHIVE_DRIVE_REMOTE', 'gdrive,root_folder_id=%s:' % DRIVE_FOLDER_ID)
IMPORT_MESSAGE = 'import solver source'


class ArchiveError(RuntimeError):
    pass


def _git(args, gitdir=None, cwd=None, env=None, check=True, input=None):
    cmd = ['git'] + (['--git-dir', str(gitdir)] if gitdir else []) + list(args)
    r = subprocess.run(cmd, cwd=str(cwd) if cwd else None, env=env, input=input,
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
    if check and r.returncode != 0:
        raise ArchiveError('%s failed: %s' % (' '.join(cmd[:4]), r.stderr.strip()))
    return r.stdout.strip() if r.returncode == 0 else None


def load_meta(run_id):
    p = RUNS / run_id / 'meta.json'
    if not p.exists():
        raise ArchiveError('no such run: %s' % p)
    return json.loads(p.read_text())


def _is_import_repo(gitdir):
    """True if GITDIR is a run's stripped repo (its root commit is the import commit)."""
    if not Path(gitdir).exists():
        return False
    root = _git(['rev-list', '--max-parents=0', 'HEAD'], gitdir=gitdir, check=False)
    if not root:
        return False
    msg = _git(['log', '-1', '--format=%s', root.splitlines()[-1]], gitdir=gitdir, check=False)
    return msg == IMPORT_MESSAGE


def locate_repos(run_id, meta=None):
    """Return (agent_gitdir, upstream_gitdir) for a run, wherever they currently are:
    during/after a run the agent's repo is the solver clone's .git and the upstream history
    sits in runs/<id>/solver-git-upstream; after restore-solver they are swapped."""
    meta = meta or load_meta(run_id)
    run_dir = RUNS / run_id
    live = ROOT / 'solvers' / meta['solver'] / '.git'
    agent = upstream = None
    for cand in (live, run_dir / 'solver-git-agent'):
        if _is_import_repo(cand):
            agent = cand
            break
    for cand in (run_dir / 'solver-git-upstream', live):
        if cand.exists() and cand != agent and not _is_import_repo(cand):
            upstream = cand
            break
    if agent is None:
        raise ArchiveError('cannot find the agent repo of %s (looked in %s and %s)'
                           % (run_id, live, run_dir / 'solver-git-agent'))
    return agent, upstream


def _commit_fields(gitdir, sha):
    fmt = '%an%x00%ae%x00%aI%x00%cn%x00%ce%x00%cI%x00%s'
    an, ae, ad, cn, ce, cd, subj = _git(['log', '-1', '--format=' + fmt, sha], gitdir=gitdir).split('\x00')
    body = _git(['log', '-1', '--format=%B', sha], gitdir=gitdir)
    return {'an': an, 'ae': ae, 'ad': ad, 'cn': cn, 'ce': ce, 'cd': cd, 'subject': subj,
            'message': body + '\n', 'tree': _git(['rev-parse', sha + '^{tree}'], gitdir=gitdir)}


def push_branch(run_id, url=None, dry_run=False):
    """Push the run's agent commits as branch agent/<run-id> on the archive repo, replayed onto
    the upstream base commit. Fast-forward only. Returns a summary dict."""
    meta = load_meta(run_id)
    solver = meta['solver']
    url = url or os.environ.get('ARCHIVE_URL_%s' % solver.upper().replace('-', '_')) or ARCHIVE_REPOS[solver]
    base = meta.get('solver_upstream_commit')
    if not base:
        raise ArchiveError('meta.json has no solver_upstream_commit')
    agent, upstream = locate_repos(run_id, meta)
    if upstream is None:
        raise ArchiveError('cannot find the upstream solver history for %s' % run_id)
    branch = meta.get('solver_branch') or ('agent/' + run_id)
    tip = _git(['rev-parse', 'refs/heads/' + branch], gitdir=agent, check=False) or \
        _git(['rev-parse', 'HEAD'], gitdir=agent)
    imp = _git(['rev-list', '--max-parents=0', tip], gitdir=agent).splitlines()[-1]
    agent_commits = _git(['rev-list', '--reverse', '--first-parent', '%s..%s' % (imp, tip)],
                         gitdir=agent).split()
    if not agent_commits:
        return {'branch': branch, 'url': url, 'pushed': 0, 'note': 'agent made no commits'}

    tmp = Path(tempfile.mkdtemp(prefix='archive-push-'))
    try:
        g = tmp / 'r.git'
        _git(['init', '-q', '--bare', str(g)])
        # borrow objects from the local repos instead of copying them
        (g / 'objects' / 'info' / 'alternates').write_text(
            '%s\n%s\n' % (Path(agent).resolve() / 'objects', Path(upstream).resolve() / 'objects'))
        base_tree = _git(['rev-parse', base + '^{tree}'], gitdir=g)
        imp_tree = _git(['rev-parse', imp + '^{tree}'], gitdir=g)
        warn = None
        if base_tree != imp_tree:
            warn = ('the import commit tree differs from the base commit tree; the first replayed '
                    'commit also carries that difference')

        # what is already on the remote branch?
        remote_tip = None
        ls = _git(['ls-remote', url, 'refs/heads/' + branch], gitdir=g)
        if ls:
            remote_tip = ls.split()[0]
            _git(['fetch', '-q', url, 'refs/heads/%s:refs/remote-branch' % branch], gitdir=g)
            remote_commits = _git(['rev-list', '--reverse', '--first-parent', '%s..%s' % (base, remote_tip)],
                                  gitdir=g).split()
        else:
            remote_commits = []

        def key(gitdir, sha):
            f = _commit_fields(gitdir, sha)
            return (f['ad'], f['an'], f['ae'], f['subject'])
        if len(remote_commits) > len(agent_commits):
            raise ArchiveError('remote branch %s has more commits (%d) than the run (%d); refusing'
                               % (branch, len(remote_commits), len(agent_commits)))
        for i, rc in enumerate(remote_commits):
            if key(g, rc) != key(agent, agent_commits[i]):
                raise ArchiveError('remote branch %s diverges from the run at commit %d (%s); refusing '
                                   '(nothing is force-pushed)' % (branch, i + 1, rc[:10]))
        if remote_commits and _git(['rev-parse', remote_tip + '^{tree}'], gitdir=g) != \
                _git(['rev-parse', agent_commits[len(remote_commits) - 1] + '^{tree}'], gitdir=agent):
            raise ArchiveError('remote branch %s tip has different content than the matching run commit'
                               % branch)

        parent = remote_tip or base
        for sha in agent_commits[len(remote_commits):]:
            f = _commit_fields(agent, sha)
            env = dict(os.environ, GIT_AUTHOR_NAME=f['an'], GIT_AUTHOR_EMAIL=f['ae'], GIT_AUTHOR_DATE=f['ad'],
                       GIT_COMMITTER_NAME=f['cn'], GIT_COMMITTER_EMAIL=f['ce'], GIT_COMMITTER_DATE=f['cd'])
            parent = _git(['commit-tree', f['tree'], '-p', parent, '-F', '-'], gitdir=g, env=env,
                          input=f['message'])
        if _git(['rev-parse', parent + '^{tree}'], gitdir=g) != _git(['rev-parse', tip + '^{tree}'], gitdir=agent):
            raise ArchiveError('replayed branch tree differs from the agent tip; not pushing')
        new = len(agent_commits) - len(remote_commits)
        out = {'branch': branch, 'url': url, 'commits': len(agent_commits), 'new_commits': new,
               'remote_tip_before': remote_tip, 'tip': parent, 'base': base, 'warning': warn}
        if new == 0:
            out['note'] = 'remote branch already up to date'
            return out
        if dry_run:
            out['note'] = 'dry run: not pushed'
            return out
        _git(['update-ref', 'refs/heads/' + branch, parent], gitdir=g)
        _git(['push', '-q', url, 'refs/heads/%s:refs/heads/%s' % (branch, branch)], gitdir=g)
        out['pushed'] = True
        return out
    finally:
        shutil.rmtree(str(tmp), ignore_errors=True)


def restore_solver(run_id, force=False):
    """Put the solver clone back at the run's upstream base commit with its real history; the
    agent's repo moves to runs/<id>/solver-git-agent (the run can still be resumed or pushed)."""
    meta = load_meta(run_id)
    run_dir = RUNS / run_id
    sdir = ROOT / 'solvers' / meta['solver']
    live = sdir / '.git'
    if not _is_import_repo(live):
        return 'solver clone is not the agent repo of this run; nothing to do'
    up = run_dir / 'solver-git-upstream'
    if not up.exists():
        raise ArchiveError('missing %s' % up)
    if _git(['status', '--porcelain'], cwd=sdir) and not force:
        raise ArchiveError('the agent left uncommitted changes in %s (they are in runs/%s/patch.diff); '
                           'pass --force to discard them from the working tree' % (sdir, run_id))
    dest = run_dir / 'solver-git-agent'
    if dest.exists():
        raise ArchiveError('%s already exists' % dest)
    shutil.move(str(live), str(dest))
    shutil.move(str(up), str(live))
    _git(['checkout', '-q', '-f', meta['solver_upstream_commit']], cwd=sdir)
    return 'solver clone back at %s; agent repo kept in %s' % (meta['solver_upstream_commit'][:10], dest)


def _iter_files(root):
    for d, dirs, files in os.walk(str(root)):
        dirs.sort()
        for f in sorted(files):
            yield Path(d) / f


def zip_run(run_id, out=None):
    """Zip the run record (see module doc). Returns the zip path."""
    meta = load_meta(run_id)
    run_dir = RUNS / run_id
    out = Path(out or (RUNS / ('%s.zip' % run_id)))
    sd = STATE / run_id
    skip_run = {'solver-git-upstream', 'solver-git-agent'}
    agent, _ = locate_repos(run_id, meta)
    tmp = Path(tempfile.mkdtemp(prefix='archive-zip-'))
    try:
        bundle = tmp / 'solver-agent.bundle'
        _git(['bundle', 'create', str(bundle), '--all'], gitdir=agent)
        tmp_out = out.with_suffix('.zip.part')
        with zipfile.ZipFile(str(tmp_out), 'w', zipfile.ZIP_DEFLATED, allowZip64=True) as z:
            for f in _iter_files(run_dir):
                rel = f.relative_to(run_dir)
                if rel.parts[0] in skip_run or f.name.startswith('.index-'):
                    continue
                z.write(str(f), str(Path(run_id) / rel))
            z.write(str(bundle), str(Path(run_id) / 'solver-agent.bundle'))
            if sd.exists():
                for f in _iter_files(sd):
                    rel = f.relative_to(sd)
                    if rel.parts[0] == 'tmp' or f.name == '.credentials.json':
                        continue
                    z.write(str(f), str(Path(run_id) / 'agent-state' / rel))
        os.replace(str(tmp_out), str(out))
        return out
    finally:
        shutil.rmtree(str(tmp), ignore_errors=True)


def upload(run_id, remote=None):
    """Zip the run record and copy it to Google Drive with rclone. Returns the remote path."""
    remote = remote or DEFAULT_DRIVE_REMOTE
    rclone = shutil.which('rclone') or str(Path.home() / '.local' / 'bin' / 'rclone')
    if not Path(rclone).exists():
        raise ArchiveError('rclone not found; install it and configure a Google Drive remote '
                           '(see agent/README.md, "Archiving a run")')
    name = remote.split(':', 1)[0].split(',', 1)[0]   # 'gdrive,root_folder_id=...:path' -> 'gdrive'
    remotes = subprocess.run([rclone, 'listremotes'], stdout=subprocess.PIPE, universal_newlines=True).stdout
    if (name + ':') not in remotes.split():
        raise ArchiveError('rclone has no remote named %r; run `rclone config` (see agent/README.md)' % name)
    z = zip_run(run_id)
    r = subprocess.run([rclone, 'copy', str(z), remote], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                       universal_newlines=True)
    if r.returncode != 0:
        raise ArchiveError('rclone copy failed: %s' % r.stdout.strip()[-500:])
    return '%s%s%s' % (remote, '' if remote.endswith((':', '/')) else '/', z.name)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('action', choices=['push', 'zip', 'upload', 'restore-solver'])
    ap.add_argument('run_id')
    ap.add_argument('--url', help='archive repo URL (default: ARCHIVE_REPOS[solver])')
    ap.add_argument('--remote', help='rclone destination (default: %s)' % DEFAULT_DRIVE_REMOTE)
    ap.add_argument('--dry-run', action='store_true', help='push: build the branch but do not push')
    ap.add_argument('--force', action='store_true', help='restore-solver: discard uncommitted agent changes')
    a = ap.parse_args()
    run_id = a.run_id.rstrip('/').split('/')[-1]
    try:
        if a.action == 'push':
            print(json.dumps(push_branch(run_id, a.url, a.dry_run), indent=2))
        elif a.action == 'zip':
            print(zip_run(run_id))
        elif a.action == 'upload':
            print(upload(run_id, a.remote))
        else:
            print(restore_solver(run_id, a.force))
    except ArchiveError as e:
        sys.exit('archive: %s' % e)


if __name__ == '__main__':
    main()
