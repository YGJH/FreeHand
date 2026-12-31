Goal round {{round}}: {{objective}}
- Rounds completed: {{stops}}
- Rules: {{rules}}
- Target: {{target_text}}
- Baseline: {{baseline_text}}
- Verified best: {{best_text}}
- Acceptance: keep only a {{accept_text}} over the verified best.
{{#if last_text}}- Last round: {{last_text}}
{{/if}}- No-progress rounds: {{no_progress}}
{{#if stuck}}
- No-progress warning: {{no_progress}} consecutive round(s) did not improve the verified metric.
{{/if}}{{#if duplicate_of}}
- Duplicate deliverable: the last artifact is structurally identical to attempt {{duplicate_of}}.
{{/if}}{{#if stuck}}
- Do not repeat your previous reply or the same approach. Try a substantively different method or new
  evidence; make a concrete change or run a new investigation step.
{{/if}}{{#if budget_text}}
- Budget: {{budget_text}}
{{/if}}
{{#if direction}}- Suggested direction: {{direction}}
{{/if}}{{#if advice_text}}- Reviewer advice: {{advice_text}}
- Target not yet achieved; keep going with the reviewer's suggestion.
{{/if}}{{action_line}}
