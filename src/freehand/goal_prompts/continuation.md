Goal round {{round}}: {{objective}}
- Rounds completed: {{stops}}
{{#if rules}}- Rules: {{rules}}
{{/if}}- Target: {{target_text}}
- Baseline: {{baseline_text}}
- Verified best: {{best_text}}
- Acceptance: keep only a {{accept_text}} over the verified best.
{{#if last_text}}- Last round: {{last_text}}
{{/if}}{{#if receipt_text}}- {{receipt_text}}
{{/if}}{{#if no_progress_line}}{{no_progress_line}}
{{/if}}{{#if duplicate_line}}{{duplicate_line}}
{{/if}}{{#if stall_line}}{{stall_line}}
{{/if}}{{#if stuck_line}}{{stuck_line}}
{{/if}}{{#if budget_text}}- Budget: {{budget_text}}
{{/if}}
{{#if direction}}- Suggested direction: {{direction}}
{{/if}}{{#if advice_line}}{{advice_line}}
- Target not yet achieved; continue with the reviewer's guidance where the rules allow.
{{/if}}{{action_line}}
