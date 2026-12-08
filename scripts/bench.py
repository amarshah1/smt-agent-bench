#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Run solvers on the benchmark sets and check their proofs.

  bench.py run SOLVER [--sets S,..] [--split dev|full] [--timeout 60] [-j N] [--out DIR] [--limit N]
  bench.py list [--sets S,..] [--split dev|full]            # print the queries of a split
  bench.py select-canaries CVC5_REGRESS_DIR OUT_DIR         # used by fetch_benchmarks.sh

SOLVER: z3 (reference), sundance, cvc5, alt-ergo, or one of the variants listed in CONFIGS below.
Sets: verus, verus-additional, dafny, fstar, and canaries (satisfiable soundness checks). Only verus is
scored for now, so the default is verus and the canaries; the other sets run only when you pass them
to --sets.
Splits: for verus, `dev` is the queries listed in splits/verus-dev.txt and `holdout` is the rest. For
the other sets, `dev` is a 10% sample by hash of the path and `holdout` is the rest. `full` is
everything. The canaries are always run in full.

A query counts as solved if the solver answers `unsat` within the time limit, and, for configs that
produce proofs, the proof checker accepts the proof as a refutation of that query (edrat-check for
Sundance; Ethos, with the query as its reference, for cvc5: see check_cpc). A `sat`
answer on a benchmark, or an `unsat` answer on a canary, is a WRONG answer. Any wrong answer makes the
run invalid.
"""
import argparse
import csv
import datetime
import hashlib
import json
import os
import re
import resource
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

import cpc_ref

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BENCH = os.environ.get('BENCH_ROOT', os.path.join(ROOT, 'benchmarks'))
BIN = os.environ.get('BENCH_BIN', os.path.join(ROOT, 'bin'))
EDRAT_CHECK = os.path.join(ROOT, 'edrat-check', 'edrat_check.py')
PREP = os.path.join(ROOT, 'scripts', 'prep_smtlib.py')
CPC_SIG = os.path.join(ROOT, 'tools', 'cpc-signature', 'proofs', 'eo')
CHECKED = ('VERIFIED', 'VERIFIED-ETHOS')     # VERIFIED-ETHOS: cvc5 results from before check_cpc

SETS = {   # name -> (folder, path filter, family)
    'verus': ('verus_benchmarks/UFDTLIA/20241211-verus', lambda r: not r.startswith('anvil/splinterdb-smt-'), 'verus'),
    'verus-additional': ('sundance_heldout_benchmarks/UFDTLIA', None, 'verus'),
    'dafny': ('dafny_fstar_benchmarks/UFLIA', lambda r: r.startswith('d_'), 'dafny'),
    'fstar': ('dafny_fstar_benchmarks/UFLIA', lambda r: r.startswith('fs_'), 'fstar'),
    'canaries': ('canaries', None, 'canary'),
}
MAIN_SETS = ['verus', 'verus-additional', 'dafny', 'fstar']

CVC5_STRICT = ['--no-cbqi', '--user-pat=strict']
# --proof-print-reference: the proof does not redeclare the query's symbols (it refers to the input)
CVC5_PROOF = ['--produce-proofs', '--dump-proofs', '--proof-format-mode=cpc', '--proof-granularity=dsl-rewrite',
              '--proof-print-reference']


def b(name):
    return os.environ.get(name.upper().replace('-', '_') + '_BIN', os.path.join(BIN, name))


# name -> (binary, kind, proof checker or None, description). The command lines are fixed: improve the
# solver, not its flags. Defaults inside the solver can change.
CONFIGS = {
    'z3': ('z3', 'z3', None, 'Z3, options of the verifier (reference, no proofs)'),
    'z3-proof': ('z3', 'z3', None, 'Z3, options of the verifier, proof=true (not checked)'),
    'sundance': ('sundance-smt', 'sundance', 'edrat', 'Sundance, eDRAT proofs checked by edrat-check'),
    'sundance-noproof': ('sundance-smt', 'sundance', None, 'Sundance without proofs'),
    'cvc5': ('cvc5', 'cvc5', 'ethos', 'cvc5 --no-cbqi --user-pat=strict, CPC proofs checked by Ethos against the query'),
    'cvc5-noproof': ('cvc5', 'cvc5', None, 'cvc5 --no-cbqi --user-pat=strict without proofs'),
    'alt-ergo': ('alt-ergo', 'alt-ergo', None, 'Alt-Ergo, default options (no proofs)'),
}

HEADER_OPTIONS_RE = re.compile(r'following options:(.*?)\|\)', re.S)
HEADER_OPTION_RE = re.compile(r'\(set-option :(\S+) ([^)]*)\)')
VERDICT_RE = re.compile(r'^[ \t]*(unsat|sat|unknown|timeout)[ \t\r]*$', re.M)


# ------------------------------------------------------------------------------------------ queries
SCORED_SETS = ['verus']
SPLITS = ('dev', 'holdout', 'full')
SPLIT_FILES = {'verus': os.path.join(ROOT, 'splits', 'verus-dev.txt')}
_dev_lists = {}


def in_split(name, rel, split):
    if split == 'full' or name == 'canaries':
        return True
    if name in SPLIT_FILES:
        if name not in _dev_lists:
            with open(SPLIT_FILES[name]) as f:
                _dev_lists[name] = set(l.strip() for l in f if l.strip())
        dev = rel in _dev_lists[name]
    else:
        dev = int(hashlib.sha1(rel.encode()).hexdigest()[:8], 16) % 10 == 0
    return dev if split == 'dev' else not dev


def list_set(name, split):
    folder, keep, _ = SETS[name]
    base = os.path.join(BENCH, folder)
    out = []
    for d, _, files in os.walk(base):
        for f in files:
            if f.endswith('.smt2'):
                rel = os.path.relpath(os.path.join(d, f), base)
                if (keep is None or keep(rel)) and in_split(name, rel, split):
                    out.append(rel)
    return base, sorted(out)


def header_z3_options(path):
    with open(path, errors='replace') as f:
        head = f.read(8192)
    m = HEADER_OPTIONS_RE.search(head)
    return ['%s=%s' % (k, v.strip()) for k, v in HEADER_OPTION_RE.findall(m.group(1))] if m else []


def has_push(path):
    with open(path, errors='replace') as f:
        head = f.read(1 << 20)
    return '(push' in head


# ------------------------------------------------------------------------------------------ running
def no_core_dumps():
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))


# With BENCH_CONFINE=1 (agent/grade.py sets it for authoritative runs), the solver process is
# FS-confined so it cannot read or execute the referee's z3 oracle, the other solver trees, or
# earlier results — "the solver must not call another SMT solver" enforced at the OS level, not
# just by rule. Only the solver is confined; the proof checkers run outside and may use the
# oracle. The z3 reference config is exempt (it is the oracle). Fails closed if the host cannot
# confine.
_confine_cache = {}


def confine_solver(cmd, cfg):
    if os.environ.get('BENCH_CONFINE') != '1' or CONFIGS[cfg][1] == 'z3':
        return cmd
    if cfg not in _confine_cache:
        sys.path.insert(0, ROOT)
        try:
            from agent import sandbox
        except ImportError as e:
            sys.exit('BENCH_CONFINE=1 but agent/sandbox.py is unavailable (fail closed): %s' % e)
        mine = os.path.realpath(b(CONFIGS[cfg][0]))
        deny = [os.path.realpath(b('z3'))] + \
               [os.path.join(ROOT, d) for d in ('.referee', 'results', 'runs')]
        sdir = os.path.join(ROOT, 'solvers')
        if os.path.isdir(sdir):
            for d in sorted(os.listdir(sdir)):
                p = os.path.join(sdir, d)
                if os.path.isdir(p) and not mine.startswith(p + os.sep):
                    deny.append(p)
        policy = sandbox.FsPolicy(allow_ro=(ROOT,), deny=tuple(deny))
        try:
            _confine_cache[cfg] = sandbox.fs_confine_wrap([], policy)
        except sandbox.SandboxUnavailable as e:
            sys.exit('BENCH_CONFINE=1 but this host cannot confine (fail closed): %s' % e)
    return _confine_cache[cfg] + cmd


def run_limited(cmd, timeout, stdout_path=None, cwd=None):
    """Runs CMD with a wall-clock limit, killing its process group. Returns (stdout, stderr, secs, rc|None)."""
    t0 = time.time()
    out_f = open(stdout_path, 'w') if stdout_path else subprocess.PIPE
    try:
        p = subprocess.Popen(cmd, stdout=out_f, stderr=subprocess.PIPE, universal_newlines=True,
                             start_new_session=True, cwd=cwd or tempfile.gettempdir(), preexec_fn=no_core_dumps)
    except OSError as e:
        return '', 'cannot run %s: %s' % (cmd[0], e), 0.0, -1
    try:
        out, err = p.communicate(timeout=timeout)
        rc = p.returncode
    except subprocess.TimeoutExpired:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except OSError:
            pass
        out, err = p.communicate()
        rc = None
    finally:
        if stdout_path:
            out_f.close()
    secs = time.time() - t0
    if stdout_path:
        with open(stdout_path, errors='replace') as f:
            out = f.read(1 << 16)
    return out or '', err or '', secs, rc


def solve(cfg, family, query, timeout, work):
    """Returns dict(status, seconds, proof, note)."""
    binary, kind, checker, _ = CONFIGS[cfg]
    exe = b(binary)
    proof = None
    stdout_path = None
    q = query
    cmd = []
    if kind == 'z3':
        cmd = [exe] + (header_z3_options(query) if family == 'verus' else []) + \
              (['proof=true'] if cfg == 'z3-proof' else []) + [query, '-t:%d' % (timeout * 1000)]
    elif kind == 'sundance':
        cmd = [exe, '--arithmetic', 'internalincremental', '--timeout=%d' % timeout]
        if family != 'verus':
            cmd.append('--infer-triggers')
        if checker:
            proof = os.path.join(work, 'proof.edrat')
            cmd.append('--proof=' + proof)
        cmd.append(query)
    elif kind == 'cvc5':
        cmd = [exe] + (['--incremental'] if family != 'verus' and has_push(query) else []) + CVC5_STRICT
        if checker:
            cmd += CVC5_PROOF
            stdout_path = os.path.join(work, 'stdout.txt')
            # cvc5 gets the query with its define-funs inlined: check_cpc compares the proof's assumptions
            # with these assertions, and Ethos's reference check cannot follow cvc5's define-fun lambdas
            q = os.path.join(work, 'query.smt2')
            try:
                cpc_ref.inline_define_funs(query, q)
            except (cpc_ref.RefError, RecursionError) as e:
                return dict(status='error', seconds=0.0, note='reference: %s' % e)
        cmd += ['--tlimit-per=%d' % (timeout * 1000), q]
    elif kind == 'alt-ergo':
        q = os.path.join(work, 'query.smt2')
        r = subprocess.run([sys.executable, PREP, query, q], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           universal_newlines=True)
        if r.returncode != 0:
            return dict(status='error', seconds=0.0, note='prep: ' + r.stderr.strip()[-200:])
        cmd = [exe, '--timelimit=%d' % timeout, q]
    out, err, secs, rc = run_limited(confine_solver(cmd, cfg), timeout + 5, stdout_path)
    m = VERDICT_RE.search(out)
    if rc is None:
        status = 'timeout'
    elif m:
        status = m.group(1)
        if status == 'unknown' and secs >= timeout * 0.95:
            status = 'timeout'
    else:
        status = 'error'
    note = '' if status != 'error' else (err.strip() or out.strip())[-300:].replace('\n', ' ')
    res = dict(status=status, seconds=round(secs, 3), note=note)
    if status == 'unsat' and checker == 'ethos':
        # the CPC proof follows the `unsat` line, wrapped in one pair of parentheses (the get-proof response)
        with open(stdout_path, errors='replace') as f:
            text = f.read()
        i = text.find('unsat\n')
        text = text[i + 6:].strip() if i >= 0 else ''
        if text.startswith('(') and text.endswith(')'):
            text = text[1:-1]
        proof = os.path.join(work, 'proof.cpc')
        with open(proof, 'w') as g:
            g.write(text)
    res['proof'] = proof if status == 'unsat' and proof and os.path.exists(proof) else None
    return res


def check_proof(cfg, query, proof, timeout, work):
    """Returns (verdict, seconds, note). verdict: VERIFIED, NOT VERIFIED, INCOMPLETE, TIMEOUT, ERROR."""
    checker = CONFIGS[cfg][2]
    if checker == 'edrat':
        cmd = [sys.executable, EDRAT_CHECK, query, proof, '--drat-trim', b('drat-trim'),
               '--oracle-bin', b('z3'), '--timeout', str(timeout), '--json', os.path.join(work, 'check.json')]
        out, err, secs, rc = run_limited(cmd, timeout + 30)
        last = (out.strip().splitlines() or [''])[-1]
        verdict = {'s VERIFIED': 'VERIFIED', 's NOT VERIFIED': 'NOT VERIFIED', 's TIMEOUT': 'TIMEOUT'}.get(last)
        if rc is None:
            verdict = 'TIMEOUT'
        note = ''
        m = re.search(r'^c reason: (.*)$', out, re.M)
        if m:
            note = m.group(1)
        return verdict or 'ERROR', round(secs, 3), note or (err.strip()[-200:] if not verdict else '')
    if checker == 'ethos':
        return check_cpc(query, proof, timeout, work)
    return '', 0.0, ''


def check_cpc(query, proof, timeout, work):
    """Checks a CPC proof from cvc5 with Ethos, as a refutation of QUERY. On its own, Ethos only checks that the
    proof's assumptions, under the proof's own declarations, are unsatisfiable. So (see scripts/cpc_ref.py):
      1. the proof may contain only the commands cvc5 prints (no declarations, rules, include, reference);
      2. Ethos reads the query (define-funs inlined, as cvc5 saw it) as its *reference*: the query supplies
         the declarations, and every `assume` in the proof must be one of the query's assertions."""
    ref = os.path.join(work, 'reference.smt2')
    try:
        cpc_ref.inline_define_funs(query, ref)       # from the original query, not the copy cvc5 ran on
        bad = cpc_ref.proof_command_error(proof)
    except (cpc_ref.RefError, RecursionError) as e:
        return 'ERROR', 0.0, 'reference: %s' % e
    if bad:
        return 'NOT VERIFIED', 0.0, bad
    # not *.eo: Ethos reads .eo files as signatures, where `let` and `Type` are not available
    f = os.path.join(work, 'proof-with-signature.cpc')
    with open(f, 'w') as g, open(proof) as p:
        g.write('(include "%s/cpc/Cpc.eo")\n(include "%s/cpc/expert/CpcExpert.eo")\n' % (CPC_SIG, CPC_SIG))
        # after the signature, which Ethos needs to parse the query (the --reference option is read too early)
        g.write('(reference "%s")\n' % ref.replace('"', '""'))
        shutil.copyfileobj(p, g)
    out, err, secs, rc = run_limited([b('ethos'), '--require-proof-of-false', f], timeout)
    if rc is None:
        return 'TIMEOUT', secs, ''
    text = (out + err).strip()
    if rc == 0 and 'correct' in out and 'incorrect' not in out:
        return 'VERIFIED', secs, ''
    m = re.search(r'The assumption \S+ was not part of the referenced assertions', text)
    if m:
        return 'NOT VERIFIED', secs, m.group(0)       # the proof refutes something other than the query
    if 'incorrect' in text or 'does not have conclusion false' in text:
        return 'NOT VERIFIED', secs, text[-200:].replace('\n', ' ')
    return 'ERROR', secs, text[-200:].replace('\n', ' ')       # e.g. a parse error: the proof is not checkable


def solver_version(cfg):
    exe = b(CONFIGS[cfg][0])
    real = os.path.realpath(exe)
    info = {'binary': real}
    d = os.path.dirname(real)
    for _ in range(6):
        if os.path.isdir(os.path.join(d, '.git')):
            r = subprocess.run(['git', '-C', d, 'describe', '--always', '--dirty', '--tags'],
                               stdout=subprocess.PIPE, universal_newlines=True)
            info['git'] = r.stdout.strip()
            break
        d = os.path.dirname(d)
    try:
        with open(real, 'rb') as f:
            info['sha256'] = hashlib.sha256(f.read()).hexdigest()[:16]
    except OSError:
        info['sha256'] = None
    return info


FIELDS = ['query', 'status', 'seconds', 'check', 'check_seconds', 'note']


def cmd_run(a):
    cfg = a.solver
    if cfg not in CONFIGS:
        sys.exit('unknown solver config %s; one of: %s' % (cfg, ', '.join(CONFIGS)))
    out = a.out or os.path.join(ROOT, 'results', '%s-%s-t%d' % (cfg, a.split, a.timeout))
    os.makedirs(out, exist_ok=True)
    meta = dict(solver=cfg, description=CONFIGS[cfg][3], split=a.split, timeout=a.timeout,
                version=solver_version(cfg), host=os.uname()[1], started=datetime.datetime.now().isoformat())
    with open(os.path.join(out, 'meta.json'), 'w') as f:
        json.dump(meta, f, indent=1)
    if a.keep_proofs:
        os.makedirs(os.path.join(out, 'proofs'), exist_ok=True)
    lock = threading.Lock()
    for s in a.sets.split(','):
        base, rels = list_set(s, a.split)
        if a.limit:
            rels = rels[:a.limit]
        if not rels:
            print('%s: no queries (run scripts/fetch_benchmarks.sh)' % s)
            continue
        family = SETS[s][2]
        path = os.path.join(out, s + '.csv')
        done = {}
        if os.path.exists(path) and not a.rerun:
            with open(path) as f:
                done = {r['query']: r for r in csv.DictReader(f)}
        todo = [r for r in rels if r not in done]
        print('%s: %d queries, %d to run (%s, %ds, -j %d)' % (s, len(rels), len(todo), cfg, a.timeout, a.jobs),
              flush=True)
        new = not os.path.exists(path) or a.rerun
        fh = open(path, 'w' if new else 'a', newline='')
        w = csv.DictWriter(fh, fieldnames=FIELDS)
        if new:
            w.writeheader()
        counts = {}

        def one(rel):
            work = tempfile.mkdtemp(prefix='bench-', dir=a.tmp)
            try:
                q = os.path.join(base, rel)
                r = solve(cfg, family, q, a.timeout, work)
                r['query'] = rel
                if r.get('proof') and not a.no_check:
                    r['check'], r['check_seconds'], cnote = check_proof(cfg, q, r['proof'], a.check_timeout, work)
                    if cnote:
                        r['note'] = (r.get('note', '') + ' check: ' + cnote).strip()
                    if a.keep_proofs:
                        dst = os.path.join(out, 'proofs', s, rel + os.path.splitext(r['proof'])[1])
                        os.makedirs(os.path.dirname(dst), exist_ok=True)
                        shutil.move(r['proof'], dst)
                return r
            finally:
                shutil.rmtree(work, ignore_errors=True)

        t0 = time.time()
        with ThreadPoolExecutor(max_workers=a.jobs) as ex:
            futs = [ex.submit(one, rel) for rel in todo]
            for i, fut in enumerate(as_completed(futs), 1):
                r = fut.result()
                key = r['status'] + ('/' + r['check'] if r.get('check') else '')
                with lock:
                    counts[key] = counts.get(key, 0) + 1
                    w.writerow({k: r.get(k, '') for k in FIELDS})
                    fh.flush()
                if a.verbose or i % 100 == 0 or i == len(todo):
                    print('  [%d/%d %.0fs] %s' % (i, len(todo), time.time() - t0,
                                                 ' '.join('%s=%d' % kv for kv in sorted(counts.items()))), flush=True)
        fh.close()
    print('results in %s' % out)


# ------------------------------------------------------------------------------------------ canaries
BAD_TOKENS = re.compile(r'\b(bv\w*|BitVec|str\.\w+|seq\.\w+|set\.\w+|Array|select|store|fp\.\w+|FloatingPoint|'
                        r'RoundingMode|bag\.\w+|Seq|Set|String|RegLan|re\.\w+|ff\.\w+|declare-codatatypes?|'
                        r'lambda|match|define-fun-rec|define-funs-rec|declare-heap|sep|wand|pto|nil)\b')
GOOD_LOGIC = re.compile(r'\(set-logic\s+(QF_)?(UF|DT|UFDT|LIA|LRA|LIRA|UFLIA|UFLRA|UFLIRA|UFDTLIA|UFDTLRA|'
                        r'UFDTLIRA|ALL)\)')


def cmd_select_canaries(a):
    os.makedirs(a.out, exist_ok=True)
    n = 0
    for d, _, files in os.walk(a.regress):
        for f in sorted(files):
            if not f.endswith('.smt2') or '/parser' in d:      # parser tests use cvc5-only semantics
                continue
            p = os.path.join(d, f)
            if os.path.getsize(p) > 200000:
                continue
            with open(p, errors='replace') as fh:
                text = fh.read()
            expects = re.findall(r'^; EXPECT: (\S+)', text, re.M)
            if expects != ['sat'] or text.count('(check-sat') != 1:
                continue
            if 'EXPECT-ERROR' in text or 'DISABLE-TESTER' in text or 'REQUIRES' in text:
                continue
            if not GOOD_LOGIC.search(text) or BAD_TOKENS.search(re.sub(r';[^\n]*', '', text)):
                continue
            if re.search(r'\((get-|push|pop|check-sat-assuming|declare-pool|assert-rewrite)', text):
                continue
            rel = os.path.relpath(p, a.regress).replace('/', '__')
            shutil.copy(p, os.path.join(a.out, rel))
            n += 1
    print('canaries: %d satisfiable queries in %s' % (n, a.out))


def cmd_list(a):
    for s in a.sets.split(','):
        base, rels = list_set(s, a.split)
        for r in rels:
            print(os.path.join(base, r))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest='cmd')
    r = sub.add_parser('run')
    r.add_argument('solver')
    r.add_argument('--sets', default=','.join(SCORED_SETS + ['canaries']))
    r.add_argument('--split', choices=SPLITS, default='dev')
    r.add_argument('--timeout', type=int, default=60)
    r.add_argument('--check-timeout', type=int, default=600)
    r.add_argument('-j', '--jobs', type=int, default=max(1, (os.cpu_count() or 2) * 3 // 4))
    r.add_argument('--out')
    r.add_argument('--limit', type=int)
    r.add_argument('--tmp', default=None, help='scratch directory for proofs (default: system temp)')
    r.add_argument('--keep-proofs', action='store_true')
    r.add_argument('--no-check', action='store_true', help='do not check proofs (they then do not count)')
    r.add_argument('--rerun', action='store_true', help='discard earlier results in --out')
    r.add_argument('-v', '--verbose', action='store_true')
    c = sub.add_parser('select-canaries')
    c.add_argument('regress')
    c.add_argument('out')
    l = sub.add_parser('list')
    l.add_argument('--sets', default=','.join(SCORED_SETS))
    l.add_argument('--split', choices=SPLITS, default='dev')
    a = ap.parse_args()
    if a.cmd == 'run':
        cmd_run(a)
    elif a.cmd == 'select-canaries':
        cmd_select_canaries(a)
    elif a.cmd == 'list':
        cmd_list(a)
    else:
        ap.print_help()


if __name__ == '__main__':
    main()
