Goal setup: {{goal}}

Research this task in the project first: what counts as done, how it is measured or verified, and what rules apply.
Write a short goal/brief.md (goal, artifact, metric/evaluation, rules) and goal/spec.json (version 2):
- objective, brief "goal/brief.md"
- success: evaluate (prints JSON with metric_key), metric_key, direction, artifact, validator, target, min_delta,
  timeout_s, frozen_files (at least one evaluator, validator or data file)
- rules, autonomy {until_achieved: true, needs_human_pauses: false, ignore_budgets: true},
  versioning {git: true, branch_prefix: "goal/", push: false}, optional review and runner settings
The evaluator runs out of band and must report a valid finite baseline metric now.
Base the contract on this task only; reuse an existing evaluator file only if it still measures this task, otherwise
rewrite it.
{{existing}}
Stop when the files are ready. Core validates, freezes goal/frozen.json and starts the goal; fix errors, then stop.
