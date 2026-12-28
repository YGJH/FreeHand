Goal round {{round}}: {{objective}}
- Rounds completed: {{stops}}
- Rules: {{rules}}
- Verified best: {{best_text}}
{{#if last_text}}- Last round: {{last_text}}
{{/if}}- No-progress rounds: {{no_progress}}
{{#if stuck}}
- No-progress warning: {{no_progress}} consecutive round(s) did not improve the verified metric.
{{/if}}{{#if duplicate_of}}
- Duplicate deliverable: the last artifact is structurally identical to attempt {{duplicate_of}}.
{{/if}}{{#if stuck}}
- Do not repeat your previous reply or the same approach. Try a substantively different method, or gather new
  evidence first (papers, competition discussions, data, error analysis), then change the deliverable.
- Before replying again, make a concrete change to the deliverable or run a new investigation step; a status
  report alone is not progress.
{{/if}}{{#if budget_text}}
- Budget: {{budget_text}}
{{/if}}
- Suggested direction: {{direction}}
{{#if advice_text}}
- Reviewer advice: {{advice_text}}
- Target not yet achieved; keep going with the reviewer's suggestion.
{{/if}}{{action_line}}
