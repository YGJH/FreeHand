Goal: {{goal}}

Start working toward this goal now. Do not stop to ask for a contract first.
As you work, create or update goal/brief.md and goal/spec.json (version 2) when useful:
- objective, brief "goal/brief.md"
- success: evaluate (prints JSON with metric_key), metric_key, direction, artifact, validator, target, min_delta,
  timeout_s, frozen_files
- rules (include "{{rule}}"), budget, review cadence, directions, versioning
- autonomy {until_achieved: false, needs_human_pauses: true, ignore_budgets: false} unless the task requires more
The evaluator runs out of band once it is valid; update the target, direction, evaluator or brief when new evidence
shows they need to change. Keep making concrete progress and report results.
{{existing}}