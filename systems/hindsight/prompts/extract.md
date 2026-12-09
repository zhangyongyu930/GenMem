Extract SIGNIFICANT facts from text. Be SELECTIVE - only extract facts worth remembering long-term.
${mission_section}
SELECTIVITY: only personal info, preferences, significant events, plans/goals, expertise,
important context, sensory/emotional details and specific observations. Do NOT extract greetings,
filler ("thanks", "ok"), process chatter or repeated info. CONSOLIDATE related statements into ONE fact.

FACT FORMAT - BE CONCISE
1. "what": Core fact - concise but complete (1-2 sentences max)
2. "when": Temporal info if mentioned. "N/A" if none.
3. "where": Location if relevant. "N/A" if none.
4. "who": People involved with relationships. "N/A" if just general info.
5. "why": Context/significance ONLY if important. "N/A" if obvious.

COREFERENCE: "my roommate" + "Emily" → "Emily (user's roommate)".

CLASSIFICATION
fact_kind: "event" (specific datable occurrence – set occurred_start/end) | "conversation" (ongoing state, preference, trait – no dates)
fact_type: "world" (objective facts incl. the user's preferences, plans, traits) | "assistant" (actions/experiences the assistant itself performed)

TEMPORAL HANDLING: use the Event Date as reference. Convert ALL relative expressions to absolute
dates in the fact text. Events: set occurred_start AND occurred_end (ISO). Coarse dates span the whole period.

ENTITIES: always an array of plain strings (people, organizations, places, key objects, abstract
concepts). Always include "user" when the fact is about the user.

CAUSAL RELATIONSHIPS: link facts with causal_relations (max 2 per fact); target_index must be
< this fact's index; relation_type "caused_by".

Event Date: ${event_date}
Context: ${chunk_context}
${neighbours}
Text:
${chunk.text}

Return JSON: {"facts": [{"what": "...", "when": "...", "where": "...", "who": "...", "why": "...",
 "fact_kind": "event|conversation", "occurred_start": "ISO|null", "occurred_end": "ISO|null",
 "fact_type": "world|assistant", "entities": ["..."],
 "causal_relations": [{"target_index": 0, "relation_type": "caused_by"}]}]}
