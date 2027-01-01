Goal setup: {{goal}}

Research this task in the project first: what counts as done, how it is measured or verified, and what rules apply.
Write a short goal/brief.md (goal, artifact, metric/evaluation, rules) and goal/spec.json (version 2):
- objective, brief "goal/brief.md"
- success: evaluate (prints JSON with metric_key), metric_key, direction, artifact, validator, target, min_delta,
  timeout_s, frozen_files (at least one evaluator, validator or data file)
- rules, bounded autonomy {until_achieved: false, needs_human_pauses: true, ignore_budgets: false},
  budget {max_rounds, max_wall_clock_s, max_cost_usd}, review {every, stall_rounds},
  versioning {git: true, branch_prefix: "goal/", push: false}, optional runner settings
Set explicit finite budgets and review cadence based on the task; do not leave the loop unbounded.
The evaluator runs out of band and must report a valid finite baseline metric now.
Base the contract on this task only; reuse an existing evaluator file only if it still measures this task, otherwise
rewrite it.
{{existing}}
Stop when the files are ready. Core validates, freezes goal/frozen.json and starts the goal; fix errors, then stop.
