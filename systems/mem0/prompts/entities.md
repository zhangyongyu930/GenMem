Extract the entities mentioned in each numbered text below — the same entity types Mem0's
spaCy-based extractor produces:
  PROPER     – named people, places, organisations, products (NER / proper names)
  QUOTED     – strings in quotes
  TOPIC      – salient topic noun phrases
  IDENTIFIER – technical identifiers (versions, file names, ids, emails, urls)
Resolve overlaps by preferring PROPER > IDENTIFIER > QUOTED > TOPIC. Keep surface forms.

Texts:
${texts}

Return JSON: {"items": [{"index": <text number>, "entities": [{"text": "...", "type": "PROPER|QUOTED|TOPIC|IDENTIFIER"}]}]}
