<!-- Solver-specific "where to start" block for Sundance. Shared rules/objective/constraints/
     self-check/stop criterion live in tasks/_common.md. Rendered into {{START_HINTS}}.
     One line per paragraph; the agent sees only the rendered prompt. -->
Look at *why* queries fail before changing anything: group the result CSV rows by `status` (`error`, `timeout`, `unknown`) and by project (the first path component). Sundance's eDRAT proofs, when it does solve, are almost always accepted, so the misses are mostly queries it never solves within the time limit rather than proofs the checker rejects. See what reaches the proof checker with `edrat-check/edrat_check.py QUERY PROOF -v`, and prefer emitting simpler eDRAT steps where you can.

Known weaknesses that show on these queries: relevancy propagation, eager instantiation, garbage collection of instances, and efficient e-matching (code trees).
