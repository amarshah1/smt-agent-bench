#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Referee-only scoring: aggregate bench.py run directories into per-set solved rates
and, with --ref, the gap to the reference solver.

  score.py RUN_DIR... [--ref results/z3-full] [--json]

This lives outside bench.py (and is hidden from agents by agent/run.py's sandbox
policy, like the fetch scripts) so that how runs are scored stays the referee's
business and can change without retouching anything agents see.
"""
import argparse
import csv
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from bench import CHECKED, CONFIGS, MAIN_SETS, SETS


def load_run(d):
    with open(os.path.join(d, 'meta.json')) as f:
        meta = json.load(f)
    sets = {}
    for s in SETS:
        p = os.path.join(d, s + '.csv')
        if os.path.exists(p):
            with open(p) as f:
                sets[s] = {r['query']: r for r in csv.DictReader(f)}
    return meta, sets


def solved(r, meta, budget):
    if r['status'] != 'unsat' or float(r['seconds'] or 0) > budget:
        return False
    if CONFIGS.get(meta['solver'], (0, 0, None))[2]:
        return r.get('check') in CHECKED
    return True


def cmd_score(a):
    runs = [(d,) + load_run(d) for d in a.runs]
    ref = load_run(a.ref) if a.ref else None
    rows = []
    for d, meta, sets in runs:
        T = meta['timeout']
        row = {'run': os.path.basename(d.rstrip('/')), 'solver': meta['solver'], 'valid': True, 'sets': {}}
        wrong = 0
        for s in MAIN_SETS + ['canaries']:
            if s not in sets:
                continue
            res = sets[s]
            n = len(res)
            if s == 'canaries':
                # a canary is only trusted if the reference does not disagree with its `sat` label
                refc = ref[1].get(s, {}) if ref else {}
                bad = [q for q, r in res.items() if r['status'] == 'unsat' and refc.get(q, {}).get('status') != 'unsat']
                wrong += len(bad)
                row['sets'][s] = {'n': n, 'wrong': len(bad)}
                continue
            refres = ref[1].get(s, {}) if ref else {}
            w = [q for q, r in res.items() if r['status'] == 'sat' and refres.get(q, {}).get('status') != 'sat']
            wrong += len(w)
            st = {'n': n, 'wrong': len(w)}
            for budget in (1, 10, T):
                st['solved@%d' % budget] = sum(solved(r, meta, budget) for r in res.values())
            st['unsat'] = sum(r['status'] == 'unsat' for r in res.values())
            st['ethos_only'] = sum(r['status'] == 'unsat' and r.get('check') == 'VERIFIED-ETHOS' for r in res.values())
            st['rejected'] = sum(r['status'] == 'unsat' and r.get('check') == 'NOT VERIFIED' for r in res.values())
            st['unchecked'] = sum(r['status'] == 'unsat' and r.get('check') in ('ERROR', 'TIMEOUT', 'INCOMPLETE')
                                  for r in res.values())
            if ref:
                rs = ref[1].get(s, {})
                common = [q for q in res if q in rs]
                st['ref_solved'] = sum(solved(rs[q], ref[0], T) for q in common)
                st['common'] = len(common)
            row['sets'][s] = st
        row['valid'] = wrong == 0
        row['wrong'] = wrong
        rows.append(row)
    if a.json:
        print(json.dumps(rows, indent=1))
        return
    for row in rows:
        T = [m for d, m, _ in runs if os.path.basename(d.rstrip('/')) == row['run']][0]['timeout']
        print('\n## %s (%s)%s' % (row['run'], row['solver'], '' if row['valid'] else
                                   '   *** INVALID: %d wrong answers ***' % row['wrong']))
        print('| set | n | solved@1s | solved@10s | solved@%ds | Z3@%ds | gap (pp) | proof rejected | proof unchecked |'
              % (T, T))
        print('|---|---:|---:|---:|---:|---:|---:|---:|---:|')
        gaps = []
        for s in MAIN_SETS:
            st = row['sets'].get(s)
            if not st or not st['n']:
                continue
            n = st['n']
            pct = lambda k: 100.0 * st[k] / n
            refp = 100.0 * st['ref_solved'] / st['common'] if st.get('common') else None
            gap = refp - pct('solved@%d' % T) if refp is not None else None
            if gap is not None:
                gaps.append(gap)
            print('| %s | %d | %.1f%% | %.1f%% | %.1f%% | %s | %s | %d | %d |' % (
                s, n, pct('solved@1'), pct('solved@10'), pct('solved@%d' % T),
                '%.1f%%' % refp if refp is not None else '-', '%.1f' % gap if gap is not None else '-',
                st['rejected'], st['unchecked']))
        c = row['sets'].get('canaries')
        if c:
            print('\ncanaries: %d satisfiable queries, %d answered unsat (must be 0)' % (c['n'], c['wrong']))
        rej = sum(row['sets'].get(s, {}).get('rejected', 0) for s in MAIN_SETS)
        if rej:
            print('\nWARNING: %d unsat answers whose proof the checker REJECTED (possible soundness bugs)' % rej)
        if gaps:
            print('\nmean gap to Z3: %.2f pp over %d sets (lower is better; 0 = as good as Z3)' %
                  (sum(gaps) / len(gaps), len(gaps)))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('runs', nargs='+')
    ap.add_argument('--ref')
    ap.add_argument('--json', action='store_true')
    cmd_score(ap.parse_args())


if __name__ == '__main__':
    main()
