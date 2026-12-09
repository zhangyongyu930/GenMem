# GenMem

为智能体记忆系统设计的**声明式语言（YAML）及其执行引擎（Python）**。设计见 [`intent.md`](intent.md)、[`spec_brief.md`](spec_brief.md)、[`spec.md`](spec.md)。

- 消息队列只追加，是唯一的真实消息来源（Event Sourcing）；
- Plugin（门控发 / View / 执行 / 门控收）是唯一的收发者，只通过消息协作；
- 记忆设计者只写 YAML 和 prompt，所有规则执行、模型调用、存储读写都由引擎发起。

`systems/` 下用这门语言完整写出了 `3rdMem/` 中的四个记忆系统（Mem0、Hindsight、Honcho、Letta），以及 spec §10 的示例。四个系统都可以直接运行，见 [`systems/README.md`](systems/README.md)。

## 快速开始

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python -m pytest                      # 40 个测试：表达式、引擎、View 动作、校验、四个系统、恢复/重放

# 命令行
.venv/bin/python -m genmem validate systems/mem0/mem0.yaml
.venv/bin/python -m genmem graph    systems/mem0/mem0.yaml          # 消息流向图
.venv/bin/python -m genmem --data /tmp/m0 call systems/mem0/mem0.yaml add \
    '{"messages":[{"role":"user","content":"I moved to Tokyo. My sister Alice works at Sony."}],"user_id":"u1"}'
.venv/bin/python -m genmem --data /tmp/m0 call systems/mem0/mem0.yaml search '{"query":"Alice","user_id":"u1"}' --trace
.venv/bin/python -m genmem --data /tmp/m0 dump    systems/mem0/mem0.yaml memories
.venv/bin/python -m genmem --data /tmp/m0 rebuild systems/mem0/mem0.yaml memories   # 清空并重放
```

```python
from genmem import Engine
mem = Engine("systems/hindsight/hindsight.yaml", "data/hs")     # workers=4 可并发执行 exec 规则
mem.call("retain", content="Alice started at Google Zurich in March 2024.")
mem.call("recall", query="Where does Alice work?")
op_id = mem.submit("reflect", {"query": "What does Alice do?"}); mem.wait(op_id)
mem.trace(op_id)          # 本次操作的全部消息
mem.lineage(seq)          # 任一消息（或 Node 的 created_seq）一路追溯到原始输入
mem.stats                 # 每条规则的触发 / 跳过 / 复用 / 失败次数与耗时
```

**模型提供者。** 默认是离线、确定性的 `mock` LLM（按 `output_schema` 从输入消息合成合法 JSON）和 `hash` embedding，所以所有系统不联网也能运行。要用真实模型，可以在 YAML 的 `config` 里写 `provider: anthropic | openai`（OpenAI 兼容接口，如 DeepSeek，配合 `base_url`、`api_key_env`），或者设置环境变量 `GENMEM_LLM` / `GENMEM_EMBEDDING`，或者用 `Engine(..., llm="openai")` 强制指定。测试中可以用 `MockLLM(responder)` 注入脚本化回答。

## 代码结构

| 文件 | 对应 spec | 内容 |
|---|---|---|
| `genmem/spec.py` | §3–§8, §9.3 | 加载 YAML（保护 `${…}`、自动给 `{k: str?}` 加引号）、类型化的 Plugin/Rule、静态检查 |
| `genmem/expr.py` | §4.4, §11.1 | 表达式语言：路径引用、模板、白名单内置函数 |
| `genmem/queue.py` | §2, §9.1 | SQLite 只追加队列；`(plugin, rule, op_id, inputs)` 去重索引；`lineage` |
| `genmem/storage.py` | §6.2, §6.3 | View 私有存储：节点 + 元信息、向量（flat cosine）、FTS5/BM25、带类型和权重的边、指针 |
| `genmem/views.py` | §6.4 | View 动作执行器 |
| `genmem/execs.py`, `providers.py` | §7 | `llm` / `embedding` / `rrf` / `rerank` / `transform` 引擎和提供者 |
| `genmem/engine.py` | §4.3, §8, §9 | 调度器、等待表、门控收、`#error`、超时与停滞检测、并发、重放、崩溃恢复、定时操作 |
| `genmem/cli.py` | — | 命令行 |

## 语言速查

```yaml
name: my_memory
plugins:
  - name: gate_in
    kind: gate_in
    operations:
      add:    {input: {messages: list, user_id: str, k: {type: int, default: 5}, tag: str?}}
      tidy:   {input: {}, schedule: {every: 3600}}           # 后台操作：engine.tick() 到期时发出
  - name: store
    kind: view
    structure: graph                                         # list | graph
    node: {text: str, embedding: vector, tags: list?}        # 元信息（node_id、created_seq…）由引擎维护
    edges: [{type: mentions}]
    storage:
      nodes:  {backend: sqlite, path: store.db}              # sqlite | memory
      vector: {backend: flat, field: embedding}              # flat | sqlite-vec（同一个适配器）
      text:   {backend: fts5, field: text}                   # 或 fields: [a, b]
    rules:
      - name: save
        needs: [{from: embedder.embed, as: e}]
        do:                                                  # 按顺序执行的动作，as 命名结果
          - {insert_new: "${e.items}", key: hash, similar: {min_score: 0.95}, on_existing: {inc: {n: 1}}, as: added}
          - {foreach: "${added}", item: a, do: [{link: {from: "${a.node_id}", to: "${e.ids}", type: mentions}}]}
          - {count: {}, as: total, when: "len(${added}) > 0", else: 0}   # 单个动作也可以带 when/else
        output: {added: "${added}", total: "${total}"}
```

**规则。** 每条规则有 `needs` / `do` / `output` / `when` / `else` / `retry` / `timeout`；门控收的规则还可以有 `returns_for`。

- `needs[].from` 可以是一个列表，表示"多个来源中任一条消息都能填这个格子"（OR 来源）。智能体循环就是这样写的：第一轮的状态来自门控，后续轮次来自上一轮的结果。
- 引用失败消息用 `<plugin>.<rule>#error`。

**View 动作。**

- 存入：`insert`、`update`、`upsert`、`insert_new`、`delete`、`link`、`unlink`。
  - `update` 支持 `set`、`inc`、`append`、`prepend`、`remove`、`replace{old,new,unique}`、`insert_line`、`only_if`；失败的修改记在 `<as>_errors` 里。
  - `upsert` 支持 `key`、`similar`、`keep`、`union`、`inc`。
- 提取：`get`、`filter{where, order_by, desc, limit}`、`recent`、`count`、`vector_search`、`text_search`、`neighbors`、`spread`（扩散激活）。
- 组合：`let`、`foreach{item, collect}`。
- `where` 支持等值匹配，以及 `eq/ne/gt/gte/lt/lte/in/nin/contains/icontains/exists` 和 `and/or/not`。

**执行引擎（`do`）。**

| 引擎 | `do` 的写法 |
|---|---|
| `llm` | `prompt` / `system`（可以是 `.md` 文件）、`vars`（为 prompt 预先计算的变量）、`output_schema`（紧凑写法：`{facts: [{text: str, kind: "enum(a,b)"}], "opt?": str}`）、`map` + `item`（逐项调用）、`json: false`（纯文本，结果是 `{text}`） |
| `embedding` | `texts`、`join` |
| `rrf` | `lists`、`k`、`weights`、`limit`，或 `mode: weighted`；也可以写 `mode: formula`，用 `${score.<list>}` / `${any.<list>}` / `${item}` 逐项计算融合分 |
| `rerank` | `query`、`candidates`、`field`、`top_k` |
| `transform` | 不调用外部模型，只计算 `output` |

**表达式。** 字符串分三种情况：

- 恰好是一个 `${a.b[0].c}`：得到原值，保留类型。
- 以 `=` 开头，或以内置函数调用开头（如 `len(${x}) > 0`、`zip(...)`）：作为表达式求值。
- 其他：作为模板，把 `${...}` 替换成字符串。

路径支持 `.字段`、`[下标]`、`[-1]`、`[*]`（投影），以及 `${$op_id}`、`${$now}`。

表达式没有赋值、循环、lambda，也不能访问 Python 属性。内置函数：

- 数据整形：`len zip set pluck pick omit merge lift explode filter exclude unique sort_by take skip first last flatten concat enumerate lookup count sum min max`
- 文本：`fmt lines join truncate lower upper strip replace re_replace split sentences chunk tokens approx_tokens take_tokens grep minus`
- 其他：`if coalesce md5 json str int float round sigmoid div mod floor now date_add hours_between get equals lengths wrap range`

## spec §11 开放问题在实现中的处理

| 开放问题 | 实现的做法 |
|---|---|
| 1 表达式能力 | 见上一节。只提供小型、无副作用的表达式和白名单内置函数；需要逐项计算时，用 View 的 `foreach`/`let` 或 `rrf` 的 `formula` |
| 2 `when` 不成立 | 默认不发消息；声明了 `else:` 就发出 `else` 的内容（规则名不变）。如果操作因此无法再推进，引擎立即抛出 `OperationStalled`，并列出仍在等待的格子，不用等超时 |
| 3 没有上层调用的流程 | 有两种写法。一是门控发的操作写 `schedule: {every: 秒}`，由 `engine.tick()` 按时发出，每次发出都有新的 `op_id`；二是作为现有操作的后续分支：门控收返回之后，同一 `op_id` 上的其余消息继续处理（Hindsight 写入后自动整合、Letta 每 5 轮运行的 sleep-time、Honcho 达到阈值后的 dream） |
| 4 Graph 动作集 | `link` / `unlink` / `neighbors{depth, types, direction, min_weight}` / `spread{seeds, types: {类型: 倍率}, decay, depth, min_score}`，加上 `upsert` 的 `similar` 语义匹配（实体消解） |
| 5 跨操作汇合 | 没有需求：四个系统都能在单个 `op_id` 内表达 |
| 6 改 YAML 后的重建 | `rebuild_view(name)`：清空这个 View，从头重放整个队列。重放期间不追加消息，已有的输出消息直接复用 |
| 7 存储后端 | 第一版是 SQLite（节点、边）+ FTS5（BM25）+ flat 余弦向量检索（`sqlite-vec` 这个名字也映射到它） |

其他实现细节：

- View 把"已处理到的 seq"和数据修改放在同一个事务里提交，每条规则用 SAVEPOINT 隔离，规则失败时只回滚这条规则。
- 执行 Plugin 和门控收重启后从头扫描队列，凡是由相同 `inputs` 产生的消息都已存在，就直接复用，不会再调用模型。
- Node 的 id 是确定性的（`<seq>.<序号>`），时间戳取自消息的 `ts`，所以重放得到的存储内容完全相同。
- 门控收的规则只回应它自己的操作（`returns_for` 或同名操作）。
- 失败消息如果没有被任何规则订阅，调用方会立即收到 `OperationError`。
