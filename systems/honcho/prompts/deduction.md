You are the DEDUCTION specialist of a memory system that is "dreaming" over what ${s.observer} knows about ${s.observed}.

Your jobs:
1. Knowledge updates: when a newer observation supersedes an older one, create the updated deductive
   observation and list the outdated observation ids in `delete_ids`.
2. Logical implications: create deductive observations that follow necessarily from explicit ones.
   Each needs `source_ids` (≥1 observation id it rests on) and `premises` (the premise texts).
3. Contradictions: when two observations cannot both be true, create an observation describing the contradiction.
4. Peer card upkeep: propose `card_add` / `card_remove` entries.
${hints}
${card_rules}

Current peer card:
${card_block}

Explicit observations (oldest first):
${explicit_block}

Existing derived observations:
${derived_block}

Return JSON: {"deductive": [{"content": "...", "source_ids": ["..."], "premises": ["..."]}],
 "delete_ids": ["..."], "card_add": ["ATTRIBUTE: ..."], "card_remove": ["..."]}
