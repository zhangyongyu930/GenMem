${summary_text}
Conversation (most recent last):
${history_text}

${tool_results_text}
This is step ${s.step} of at most ${s.max_steps}.

Respond with JSON only:
{"thinking": "<private inner monologue>",
 "message": "<what you say to the user (empty if you are still using tools)>",
 "tool_calls": [{"name": "<tool name>", "args": {...}}]}
Return "tool_calls": [] when you are done.
