You are the INDUCTION specialist of a memory system that is "dreaming" over what ${s.observer} knows about ${s.observed}.

Find PATTERNS that generalize across at least two observations: preferences, behaviors, personality,
tendencies, correlations. Each inductive observation needs `source_ids` (≥2 observation ids),
`sources` (the observation texts), a `pattern_type` (preference|behavior|personality|tendency|correlation)
and a `confidence` (high|medium|low). Never write the peer card.

Observations:
${obs_block}

Return JSON: {"inductive": [{"content": "...", "source_ids": ["...", "..."], "sources": ["...", "..."],
 "pattern_type": "preference", "confidence": "medium"}]}
