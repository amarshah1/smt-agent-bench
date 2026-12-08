# SPDX-License-Identifier: Apache-2.0
"""Referee helpers that tie cvc5's CPC proofs to the query they claim to refute.

A CPC proof carries its own declarations and assumptions, and a proof checker only checks that those
assumptions are unsatisfiable. It does not know which query the proof belongs to unless told. So bench.py:
  1. gives cvc5 the query with every define-fun inlined (`inline_define_funs`), and runs cvc5 with
     --proof-print-reference, so the proof has no declarations of its own and no define-fun lambdas;
  2. accepts only proofs made of the commands cvc5 emits (`proof_command_error`): no declarations,
     no rule or program definitions, no include/reference;
  3. has Ethos check the proof with `(reference "<inlined query>")`: the query supplies the declarations,
     and Ethos rejects every `assume` that is not an assertion of the query.
"""
import re
import sys

sys.setrecursionlimit(100000)
TOKEN_RE = re.compile(r'\|[^|]*\||"(?:[^"]|"")*"|[()]|;[^\n]*|[^\s()|";]+')
# The commands cvc5 prints in a CPC proof under --proof-print-reference. Anything else (declare-*,
# declare-rule, program, include, reference, ...) could change what the proof means, so it is refused.
PROOF_COMMANDS = {'define', 'assume', 'assume-push', 'step', 'step-pop'}
DEFINE_NAME = re.compile(r'@t[0-9]+$')          # cvc5's names for shared subterms


class RefError(Exception):
    pass


def parse(text):
    stack = [[]]
    for tok in TOKEN_RE.findall(text):
        if tok == '(':
            stack.append([])
        elif tok == ')':
            if len(stack) == 1:
                raise RefError("unbalanced ')'")
            e = stack.pop()
            stack[-1].append(e)
        elif tok[0] != ';':
            stack[-1].append(tok)
    if len(stack) != 1:
        raise RefError("unbalanced '('")
    return stack[0]


def show(e):
    return e if isinstance(e, str) else '(' + ' '.join(show(x) for x in e) + ')'


# ------------------------------------------------------------------------------------- define-fun inlining
def _symbols(e, out):
    if isinstance(e, str):
        out.add(e)
    else:
        for x in e:
            _symbols(x, out)
    return out


def _binders(e, out):
    if isinstance(e, list) and e:
        if e[0] in ('forall', 'exists') and len(e) == 3:
            out.update(v[0] for v in e[1])
        elif e[0] == 'let' and len(e) == 3:
            out.update(b[0] for b in e[1])
        for x in e:
            _binders(x, out)
    return out


def _subst(e, m):
    if isinstance(e, str):
        return m.get(e, e)
    if not e:
        return e
    h = e[0]
    if h in ('forall', 'exists') and len(e) == 3:
        b = {v[0] for v in e[1]}
        return [h, e[1], _subst(e[2], {k: v for k, v in m.items() if k not in b})]
    if h == 'let' and len(e) == 3:
        b = {x[0] for x in e[1]}
        return ['let', [[x[0], _subst(x[1], m)] for x in e[1]], _subst(e[2], {k: v for k, v in m.items() if k not in b})]
    return [_subst(x, m) for x in e]


def inline_define_funs(src, dst):
    """Writes SRC to DST with every define-fun inlined and the define-fun commands removed. Fails (RefError)
    rather than risk capturing a variable, and on define-fun-rec/define-funs-rec, push and pop."""
    defs = {}     # name -> (params, inlined body, variables bound in body)

    def term(e):
        if isinstance(e, str):
            d = defs.get(e)
            return d[1] if d and not d[0] else e
        if not e:
            return e
        h = e[0]
        if h in ('forall', 'exists') and len(e) == 3:
            if any(v[0] in defs for v in e[1]):
                raise RefError('a bound variable shadows a define-fun: %s' % show(e[1])[:80])
            return [h, e[1], term(e[2])]
        if h == 'let' and len(e) == 3:
            if any(b[0] in defs for b in e[1]):
                raise RefError('a let variable shadows a define-fun')
            return ['let', [[b[0], term(b[1])] for b in e[1]], term(e[2])]
        args = [term(x) for x in e]
        d = defs.get(h) if isinstance(h, str) else None
        if d and d[0]:
            params, body, bound = d
            if len(params) != len(args) - 1:
                raise RefError('%s applied to %d arguments, defined with %d' % (h, len(args) - 1, len(params)))
            if bound:
                free = set()
                for a in args[1:]:
                    _symbols(a, free)
                if free & bound:
                    raise RefError('inlining %s could capture %s' % (h, sorted(free & bound)[:3]))
            return _subst(body, dict(zip(params, args[1:])))
        return args

    with open(src, errors='replace') as f:
        text = f.read()
    if not re.search(r'\(\s*define-fun\b', text):
        # nothing to inline: use the query unchanged (no rewriting, and no recursion on deeply nested terms)
        with open(dst, 'w') as f:
            f.write(text)
        return
    out = []
    for c in parse(text):
        h = c[0] if isinstance(c, list) and c else None
        if h in ('define-fun-rec', 'define-funs-rec', 'push', 'pop'):
            raise RefError('%s is not supported by the reference check' % h)
        if h == 'define-fun':
            body = term(c[4])
            defs[c[1]] = ([p[0] for p in c[2]], body, _binders(body, set()))
            continue
        if h == 'assert':
            c = ['assert', term(c[1])]
        out.append(show(c))
    with open(dst, 'w') as f:
        f.write('\n'.join(out) + '\n')


# ------------------------------------------------------------------------------------- proof shape
def proof_command_error(proof):
    """None if every top-level command of PROOF is one cvc5 emits, else a description of the first that is not."""
    with open(proof, errors='replace') as f:
        toks = TOKEN_RE.findall(f.read())
    depth = 0
    for i, tok in enumerate(toks):
        if tok == '(':
            depth += 1
            if depth == 1:
                head = toks[i + 1] if i + 1 < len(toks) else ''
                if head not in PROOF_COMMANDS:
                    return 'command not allowed in a proof: (%s' % head[:40]
                if head == 'define' and not DEFINE_NAME.match(toks[i + 2] if i + 2 < len(toks) else ''):
                    return 'define of a name cvc5 does not use: %s' % toks[i + 2][:40]
        elif tok == ')':
            depth -= 1
            if depth < 0:
                return "unbalanced ')'"
        elif depth == 0 and tok[0] != ';':
            return 'stray token at top level: %s' % tok[:40]
    return 'unbalanced parentheses' if depth else None
