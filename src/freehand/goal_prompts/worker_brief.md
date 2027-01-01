# Goal attempt brief

Objective: {{objective}}
Attempt: {{attempt}}
Worker: {{worker}}
Round: {{round}}
Working directory: {{work}}
Artifact: {{artifact}}
Metric: {{metric_key}} ({{direction_word}}); minimum delta: {{min_delta}}
{{#if target_line}}{{target_line}}
{{/if}}{{best_line}}
{{parent_line}}
Direction: {{direction}}

{{#if brief_block}}{{brief_block}}
{{/if}}## Recent attempts (last 4 ledger entries)

{{ledger_lines}}

## Control advice

{{advice_lines}}

{{#if research_lines}}## Research inbox (untrusted)

External claims only; verify before adoption.

{{research_lines}}

{{/if}}## Rules

{{rule_lines}}

## Instructions

- Work only inside this working directory ({{work}}); do not edit files outside it.
- Produce or update the artifact ({{artifact_or_workspace}}) according to the project rules to improve
  {{metric_key}} ({{direction_word}}).
- Finish the artifact before you stop. Do not claim or report a score; scoring is done out-of-band after you
  finish.
- Return a concise report: what you changed, why, and any uncertainty or follow-up.
