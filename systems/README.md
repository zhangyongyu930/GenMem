# 用 GenMem 写出的参考记忆系统

| 目录 | 来源 | 声明行数（不含注释和空行） | prompt 行数 | 对应的原实现（主要文件） |
|---|---|---|---|---|
| `spec_example/mem0_spec.yaml` | spec.md §10.3（按 spec_new 改写） | 102 | 11 | — |
| `mem0/mem0.yaml` | `3rdMem/mem0-2.2.1` | 388 | 78 | `memory/main.py` 3912 行 |
| `hindsight/hindsight.yaml` | `3rdMem/hindsight-1.3.1` | 477 | 90 | `retain/orchestrator.py` 5056 行 + `consolidation/consolidator.py` 4525 行 + recall / reflect … |
| `honcho/honcho.yaml` | `3rdMem/honcho-3.8.0` | 540 | 130 | `deriver/`、`crud/document.py` 2214 行、`dreamer/`、`dialectic/`、`utils/summarizer.py` … |
| `letta/letta.yaml` | `3rdMem/letta-0.16.8` | 303 | 89 | `agents/letta_agent_v3.py` 2134 行 + `core_tool_executor.py` + `summarizer/` … |

所有系统都能在不联网的情况下运行（mock LLM + hash embedding），`tests/test_systems.py` 端到端覆盖了每个系统的全部操作。

下面列出每个系统中原有组件和 GenMem 声明的对应关系。标为"偏差"的地方，是有意做的简化，或者框架目前还不提供的能力。

---

## Mem0 2.2.1（`mem0/mem0.yaml`）

**操作：** `add`（infer=True / False）、`add_procedural`、`search`、`get`、`get_all`、`update`、`delete`、`history`。

| Mem0 | GenMem |
|---|---|
| Phase 0 读取 scope 内最近 10 条消息，Phase 8 保存新消息（SQLite `messages`） | `messages.window`：`recent` + `insert`，再把超出 10 条的 `delete` 掉 |
| Phase 1 嵌入整段对话，在向量库中检索 top 10 | `embedder.embed_input` → `memories.similar` |
| Phase 2 用 `ADDITIVE_EXTRACTION_PROMPT` 抽取（只做 ADD） | `extractor.extract`（system 和 user prompt 都在 `prompts/` 中；`output_schema` 与原 `{"memory": [...]}` 格式相同） |
| Phase 3 `embed_batch` | `embedder.embed_facts` |
| Phase 4–6 按 md5 去重、批量插入、写 history ADD | `memories.save`（`insert_new key: [hash, user_id]`）→ `history.record_add` |
| Phase 7 实体链接（完全匹配，否则 cos ≥ 0.95，合并 `linked_memory_ids`） | `entity_extractor.from_memories` → `embedder.embed_entities` → `entities.link`（`upsert key + similar + union`） |
| `infer=False` 原样存入 | `embedder.embed_raw` → `memories.save_raw` |
| 程序性记忆 `PROCEDURAL_MEMORY_SYSTEM_PROMPT` | `procedural.summarize` → `embed_procedural` → `save_procedural` |
| 检索：语义 top max(4k,60)、BM25 + 按查询长度选 sigmoid 参数、实体加分 `sim·0.5/(1+0.001(n−1)²)` | `memories.semantic`、`memories.keyword`、`query_entities` → `entities.boost`（嵌套 `foreach`/`let`） |
| `score_and_rank`：`(sem + bm25 + boost) / max_possible`，threshold，top_k | `scorer.rank`：`rrf mode: formula`，`candidates: sem`，`min: {sem: threshold}` |
| 可选 rerank | `reranker.rerank`（`when: rerank`，否则 `else` 原样透传） |
| `_update_memory` / `_delete_memory` 及实体清理 | `memories.update`（`strict` 失败时发 `#error`，由 `gate_out.update_failed` 订阅）/ `memories.delete` → `history.*` → `entities.unlink`（OR 来源；更新后重新抽取实体并链接） |

**偏差：**
- spaCy 实体抽取（NER、名词短语）改用一个 LLM 执行 Plugin，实体类型相同（PROPER/QUOTED/TOPIC/IDENTIFIER）。
- Qdrant 基于词形还原文本的稀疏 BM25，改用 FTS5 BM25，原始分数的尺度不同。
- md5 去重范围是该用户的全部记忆，而不是只比较检索出的 10 条，比原实现更严格。
- 新消息在 `add` 开始时写入，而不是在 Phase 8。

## Hindsight 1.3.1（`hindsight/hindsight.yaml`）

**操作：** `retain`、`recall`、`reflect`、`consolidate`（retain 之后自动触发，另外每小时运行一次）、`set_bank`、`create_mental_model`、`refresh_mental_model`、`list_mental_models`。

| Hindsight | GenMem |
|---|---|
| documents / chunks，按 content hash 做增量 retain，3000 字符分块 | `documents.store`（`upsert` 文档；hash 不变时 `when` 跳过，`gate_out.retain_unchanged` 直接返回） |
| 每个分块调用一次 LLM 抽取事实（what/when/where/who/why、fact_kind、fact_type、entities、causal_relations） | `extractor.extract`（`foreach` + `call` 逐块；`explode` 展平） |
| 拼接文本 `what \| When: … \| Involving: …`（跳过 N/A），把日期和实体加进 embedding 文本 | `embedder.embed_units`（`fmt` + `re_replace`） |
| memory_units 和 entities、unit_entities、memory_links | `memory` graph View：`kind: unit/entity/observation`，边类型 `mentions/semantic/temporal/caused_by/derived_from` |
| 语义链接：同 fact_type、top 50、cos ≥ 0.7 | `memory.retain` 中的 `vector_search` + `link weight: score` |
| 时间链接：24 小时内，`max(0.3, 1−Δh/24)`，双向 | `filter event_date ±24h` + 逐项 `link`（权重由表达式计算） |
| 实体消解，mention_count | `upsert key: [kind, name] inc: {mention_count: 1}` + `link mentions` |
| 因果链接：`target_index` → `caused_by` | `filter(units, chunk_index, pos)` → `link caused_by` |
| 召回分四路：语义（≥0.3）、BM25、图扩展（实体 / 语义 / 因果）、时间扩散（只在有时间窗时） | `memory.semantic / bm25 / graph（spread）/ temporal（when + spread）` |
| RRF k=60 → cross-encoder → 时近性加权 → token 预算 | `fuser.fuse` → `reranker.rerank` → `booster.boost`（`formula`）+ `take_tokens` |
| 整合：每批 8 条事实，取最近的 observations，LLM 判定 repeats/changes/ends/new，0.97 语义去重，标记 consolidated，循环直到处理完 | `memory.unconsolidated` → `consolidator.consolidate`（把原 `to_actions` 写成 `explode/lift/filter`）→ `embedder.embed_observations` → `memory.apply_consolidation`（`insert_new similar 0.97 on_existing inc proof_count`、`update append history`、`delete`、`link derived_from`）；通过 OR 来源形成有界循环，直到 `remaining == 0` |
| reflect：最多 N 轮工具循环（先看 mental models，再看 observations，再 recall），倾向（disposition）影响回答语气，最后一轮强制作答 | `bank.reflect_start` → `mental_models.attach` → [`embedder.embed_reflect` → `memory.reflect_search` → `reflector.step`] 循环，最后 `gate_out.reflect`（`when: done`） |
| mental models（固定的 source_query，用 reflect 刷新） | `mental_models.create/refresh_start/save`；刷新时复用同一个 reflect 循环（state 中 `mode: refresh`） |

**偏差：**
- pg_trgm 和 SequenceMatcher 的实体打分，改成不区分大小写的完全匹配。
- 本地 cross-encoder 改用词面 reranker。
- 查询中时间范围的分析器改成显式的 `start_date` / `end_date` 输入。
- 实体图扩展的 `tanh(0.5·共享实体数)` 用 `spread` 的两跳近似。
- 整合时按 LLM 返回条目的顺序对齐事实（原实现用 F1/O1 标签映射）。
- 没有实现 directives 和 mental model 的增量刷新（delta）模式。

## Honcho 3.8.0（`honcho/honcho.yaml`）

**操作：** `add_messages`、`chat`、`get_context`、`search`、`get_representation`、`get_peer_card`、`set_peer_card`、`get_summaries`、`dream`（显式调用，或达到阈值后自动触发）。

| Honcho | GenMem |
|---|---|
| messages：seq_in_session、token_count、分块 embedding | `embedder.embed_messages` → `messages.store`（`foreach` + `count` 依次编号） |
| deriver：`minimal_deriver_prompt`，消息格式 `<message idx peer target time>`，输出 `{"explicit": [{source_indices, content}]}` | `deriver.derive`（`foreach` + `call` 遍历本批的每个 peer；`equals` 计算 target 标记） |
| `save_representation`：去重（完全匹配加语义距离 ≤ 0.05），`times_derived` 加一，记录 conclusion_source_messages | `conclusions.save_explicit`（`insert_new key + similar 0.95 + on_existing inc`；`lookup` 把 source_indices 映射成 message_ids） |
| summary：每 20 / 60 条消息，带上一次摘要，纯文本 | `messages.summary_window` → `summaries.previous` → `summarizer.short/long`（`json: false`）→ `summaries.save` |
| dream 的触发条件：新增 explicit ≥ 50 条 | `collections.bump`（输出 `dream_due`）→ `conclusions.dream_input`（OR 来源：`gate_in.dream` 或 `collections.bump`） |
| DeductionSpecialist：知识更新、推论、矛盾、peer card 编辑 | `deducer.deduce` → `embedder.embed_deductive` → `conclusions.apply_deduction`（`link derived_from`，删除被取代的结论）→ `collections.apply_card`（前缀规则用 `grep` 检查、最多 40 条；要删除的条目不在卡片上时整次编辑被拒绝） |
| InductionSpecialist | `inducer.induce` → `embedder.embed_inductive` → `conclusions.apply_induction` → `collections.mark_dreamed` |
| dialectic：preflight 读取 peer card，带上会话历史，预取 explicit 和 derived 各 top 25，按 reasoning_level 决定工具循环轮数 | `collections.chat_start` → `messages.chat_history` → [`embedder.embed_dialectic` → `conclusions.chat_search` → `dialectic.step`] 循环 |
| representation：语义 + times_derived 最高 + 最近，按层级输出 markdown | `conclusions.representation`（OR 来源：`get_representation` / `get_context`） |
| get_context：摘要占 40% 预算，之后的消息填满剩余预算，再加 representation 和 peer card | `summaries.for_context` → `messages.for_context`（`take_tokens`）→ `collections.for_context` → `conclusions.representation` |
| 混合检索：语义与全文各取 2×limit，RRF k=60 | `messages.semantic` + `messages.fulltext` → `fuser.fuse` |

**偏差：**
- deriver 每次 `add_messages` 运行一次，没有实现 512 token 的工作单元批处理。
- 只推导自我观察（observer = observed = 发言者），没有实现 `observe_others`。
- 语义去重时保留已有文档并强化它，而不是比较内容丰富度后替换。
- dreamer 的 specialist 各运行一轮（输出结构化编辑），而不是多轮工具调用，也没有 surprisal 采样。
- 硬删除取代了软删除。

## Letta 0.16.8（`letta/letta.yaml`）

**操作：** `send_message`、`create_block`、`get_blocks`、`insert_archival`、`search_archival`、`list_messages`。

| Letta | GenMem |
|---|---|
| 核心记忆 block（label/value/limit/description/read_only），用 `Memory.compile` 渲染成 `<memory_blocks>` | `blocks` View；`blocks.render` 在每一步重新渲染，所以编辑立即可见 |
| 智能体 step 循环：调用 LLM → 执行工具 → 继续，直到 send_message 或不再调用工具，最多 max_steps | `agent.step` → `embedder.embed_tool_args` → `blocks.apply` → `archival.apply` → `messages.apply` → `loop.next`（OR 来源回到 `blocks.render`）/ `loop.finish` |
| `core_memory_append/replace`、`memory_replace`（必须唯一）、`memory_insert`（按行）、`memory_rethink`、read_only 检查，错误作为工具结果返回 | `blocks.apply`：按工具名带 `when` 的 `update`（`append`、`replace`、`replace unique`、`insert_line`、`set`、`only_if`），错误写进结果 |
| `archival_memory_insert/search`（向量检索、tags 过滤） | `archival.apply`（向量由上游的 embedding 执行 Plugin 先算好） |
| `conversation_search`（recall，只查 user/assistant） | `messages.apply` 中的 `text_search` |
| 消息持久化，`in_context` 窗口 | `messages.user_turn` / `messages.apply`（assistant 和 tool 消息） |
| 滑动窗口压缩：驱逐最早的 30%，用 SLIDING_PROMPT 生成滚动摘要，再插入 system_alert 摘要消息 | `messages.compaction_check` → `summarizer.summarize`（`json: false`）→ `messages.apply_summary` |
| sleep-time agent：每 5 轮运行一次，编辑共享 block | `messages.sleeptime_window`（`when: mod(turn, 5) == 0`）→ `blocks.for_sleeptime` → `sleeper.edit` → `blocks.apply_sleeptime` |

**偏差：**
- 用 JSON 的 tool-call 协议代替原生 function calling。
- 压缩在上下文消息数超过 30 条时触发，原实现按上下文窗口 token 数的 90% 触发。
- sleep-time agent 每次只运行一轮，输出一组编辑。
- 没有实现 `memory_apply_patch`、`memory` 统一命令和文件系统 block。

---

## 这些声明用到的语言能力

写这四个系统时加到框架里的扩展，现在都是 [`spec_new.md`](../spec_new.md) 的原生内容，对照如下：

| 能力 | spec_new 章节 |
|---|---|
| 统一的步骤模型：`let`、`foreach`、步骤级 `when`/`else`；执行 Plugin 的 `call` | §5 |
| `needs` 多来源（有界循环、多个入口共用一条链） | §4.2 |
| `update` 的各种修改操作和 `errors_as`；`upsert`/`insert_new` 的 `similar`、`union`、`inc`、`keep`、`on_existing`、`existing_as` | §7.4 |
| 带权重和类型的边，`spread` 扩散激活 | §7.4 |
| `rrf` 的 `mode: formula`；`llm` 的 `json: false`；`transform` 引擎 | §8.3 |
| 定时操作 `schedule` | §6 |
| 内置函数：`explode`、`lift`、`fmt`、`lines`、`lookup`、`take_tokens`、`hours_between`、`re_replace`、`grep`、`minus`、`equals` 等 | §4.4 |

四个系统中都是这些语言能力的组合，没有一行系统专用的 Python。按 spec_new 迁移后，静态检查对它们不报任何错误，也没有"疑似漏写 `=`"的警告；仅剩的警告只有两类，都是有意设计的：有界循环形成的环，以及后续分支末端没有被其他规则需要的输出。
