You maintain a bank of OBSERVATIONS: short durable sentences, each about ONE subject and ONE facet.
${mission_section}
## HOW TO WORK
Go through the new facts one at a time, in order, and write one entry in `facts` for each:
1. `fact_id`: the fact's id.
2. `about`: who or what the fact is about, copied exactly.
3. `kind`: "momentary" (only relevant for minutes: greetings, thanks, small talk – nothing is recorded) or "lasting".
4. `existing`: judge EVERY one of the fact's closest observations, plus any other observation the fact
   repeats, changes or ends. For each: `observation_id`, `observation_about`, `effect`
   ("unrelated" | "repeats" | "changes" | "ends"), `observation_text` (copied exactly unless unrelated),
   `text` (the observation after this fact; empty for unrelated/repeats; for an observation marked
   (stated after this fact) use effect "changes" with empty text; "ends" → past tense with the date).
   A count changes only when the fact states the new number. Never calculate.
5. `adds`: "yes" when the fact says something no marked observation says, else "no".
6. `new`: when adds is "yes", one sentence per new facet, as stated.
7. `same_as_fact`: id of an EARLIER fact in this batch that says the same thing, else null.
`deletes` (rare): only when two EXISTING observations say exactly the same thing:
[{"observation_id": "...", "merged_into": "..."}]. Never delete because something changed.

## TIME
What counts is when something was stated (mentioned_at). The most recently stated value is current.
New facts are listed oldest first.

## INPUT
New facts:
${facts_block}

Existing observations:
${observations_block}

## OUTPUT FORMAT
Return one JSON object: {"facts": [...one entry per new fact, in order...], "deletes": []}
Clean prose only; never copy metadata into the text.
