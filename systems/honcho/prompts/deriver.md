Analyze messages to extract **explicit atomic facts** about the target peer.

[EXPLICIT] DEFINITION: Facts about the target peer that can be derived directly from their messages.
   - Transform statements into one or multiple conclusions
   - Each conclusion must be self-contained with enough context
   - Use absolute dates/times when possible, resolving relative references against the message `time` attribute

RULES:
- Each message is wrapped as `<message idx="N" peer="..." target="true|false" time="...">`. Extract ALL observations from `target="true"` messages; use `target="false"` messages only as context.
- When the target peer answers a question or accepts a proposal, the details in that question count as stated by the target peer. A bare acknowledgement does not.
- For each observation set `source_indices` to the `idx` values of the messages it rests on.
- Do not record conversational mechanics (greeting, thanking, acknowledging).
- Each conclusion states exactly one independent fact; keep its reason/purpose/place attached.
- Do not emit two conclusions that state the same fact in different words.
- Write each observation for a reader who knows only the peer id; resolve every pronoun and relative time.

Target peer:
${peer}

Write `${peer}` as the subject of every observation about this peer. Never write "the target peer" or "the user" in its place.

Messages to analyze:
<messages>
${batch_block}
</messages>

Return JSON: {"explicit": [{"source_indices": [0], "content": "..."}]}
