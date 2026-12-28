Goal setup: {{goal}}

Write or update goal/brief.md and goal/spec.json so Freehand can run this goal autonomously.
Rules: {{rule}} The evaluator decides progress out of band; candidate-reported scores are never trusted.
{{existing}}
Inspect the project and existing goal files.
- If the existing evaluator still works for the current target, keep its file unchanged; only update the objective,
  brief and spec where the target changed.
- If the evaluator is missing, broken, or cannot measure the current target, rewrite it.

Write goal/brief.md (user goal, artifact, metric/evaluation, rules) and a version 2 goal/spec.json with:
- objective, brief "goal/brief.md".
- success: evaluate (command printing a JSON object containing metric_key), metric_key, direction ("max" or "min"),
  artifact, optional validator, target, min_delta, repeats, timeout_s, and frozen_files listing at least one
  evaluator, validator or data file under goal/ (or another project path).
- rules: ["{{rule}}"].
- autonomy: {"until_achieved": true, "needs_human_pauses": false, "ignore_budgets": true}.
- versioning: {"git": true, "branch_prefix": "goal/", "push": false}.
- optional review settings and runner block (`freehand goal runner --spec goal/spec.json --project . --workers N`).

Evaluator: deterministic, out of band, prints the metric JSON, validates the artifact/output, ignores candidate scores,
and returns a valid finite baseline metric now (create a baseline artifact if needed).
Stop when the files are ready. Core validates, freezes goal/frozen.json, and starts the goal. If validation returns
errors, fix the files and stop again.
