# GenMem

为智能体记忆系统设计的**声明式语言（YAML）及其执行引擎（Python）**。设计见 [`intent.md`](intent.md)、[`spec_brief.md`](spec_brief.md)、[`spec.md`](spec.md)（草案 v0.3）。**当前规范是 [`spec_new.md`](spec_new.md)（v1.0）**：它把实现四个参考系统时加的扩展并入了原生设计，执行引擎完全按它实现。

- 消息队列只追加，是唯一的真实消息来源（Event Sourcing）；
- Plugin（门控发 / View / 执行 / 门控收）是唯一的收发者，只通过消息协作；
- 记忆设计者只写 YAML 和 prompt，所有规则执行、模型调用、存储读写都由引擎发起。

`systems/` 下用这门语言完整写出了 `3rdMem/` 中的四个记忆系统（Mem0、Hindsight、Honcho、Letta），以及 spec §10 的示例。四个系统都可以直接运行，见 [`systems/README.md`](systems/README.md)。每个系统都有三张图：原系统流程、消息队列 + Plugin、各操作的消息流，见 [`docs/figures/`](docs/figures/README.md)。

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

完整定义见 [`spec_new.md`](spec_new.md)；生成新的记忆系统时，可以直接组合 §11 中的常用模式。

```yaml
name: my_memory
plugins:
  - name: gate_in
    kind: gate_in
    operations:
      add:  {input: {text: str, user_id: str?, k: {type: int, default: 5}}}   # 定时操作可加 schedule: {every: 秒}
  - name: store
    kind: view
    structure: graph                                          # list | graph
    node: {text: str, hash: str, embedding: vector, n: int?}  # node_id、created_seq 等元信息由引擎维护
    edges: [{type: mentions}]
    storage: {vector: {backend: flat, field: embedding}, text: {backend: fts5, field: text}}
    rules:
      - name: save
        needs: [{from: embedder.embed, as: e}]
        do:                                                   # 所有规则的 do 都是步骤列表
          - {insert_new: "${e.items}", key: hash, similar: {min_score: 0.95}, on_existing: {inc: {n: 1}}, as: added}
          - {count: {}, as: total, when: "len(${added}) > 0", else: 0}
        output: {added: "${added}", total: "${total}"}        # 省略 output 时输出最后一步的结果
  - name: embedder
    kind: exec
    engine: embedding
    rules:
      - name: embed
        needs: [{from: [gate_in.add, store.save], as: r}]     # 多来源：任一到达即可
        when: ${r.input}
        do: {texts: "${r.input.text}"}                        # 简写，等同于 [{call: {...}}]
        output: {items: [{text: "${r.input.text}", embedding: "${result}", hash: "=md5(${r.input.text})"}]}
  - name: extractor
    kind: exec
    engine: llm
    rules:
      - name: per_chunk
        needs: [{from: gate_in.add, as: r}]
        do:
          - {let: "=chunk(${r.input.text}, 2000)", as: chunks}
          - foreach: ${chunks}                                # 逐项调用模型
            item: c
            as: result
            do:
              - call: {prompt: "Extract facts from: ${c}", output_schema: {facts: [{text: str}]}}
  - name: gate_out
    kind: gate_out
    rules:
      - {name: add, needs: [{from: store.save, as: s}, {from: extractor.per_chunk, as: f}], output: {added: "${s.total}", facts: "=flatten(${f[*].facts})"}}
```

**通用规则。**

- 动词：`let`、`foreach` 在所有类型中可用；View 额外有存储动词；执行 Plugin 额外有 `call`。
- 每个步骤都可以带 `as`、`when`、`else`；辅助结果用显式的 `errors_as`、`existing_as` 绑定。
- 规则级参数：`when` / `else` / `retry`；门控收还有 `returns_for` / `timeout`；失败消息为 `<plugin>.<rule>#error`。

**表达式。** 只有以 `=` 开头的值才是表达式；`when` 和 `formula` 本身就是表达式。

- 恰好一个 `${a.b[0]}` 时保留原值的类型；其他含 `${…}` 的字符串是模板。
- 逐项模板（`fmt`、`lines`）使用 `{字段}`。
- 内置函数表见 spec_new §4.4。

## 规范的演进

v0.3 的开放问题怎样得到结论、v1.0 改了什么，见 spec_new §13。主要的统一点：

- 步骤模型统一了中间变量和逐项处理。llm 的 `vars`/`map` 改为 `let`/`foreach`，`<as>_errors` 改为 `errors_as`。
- 去掉了"以内置函数调用开头就当表达式"的启发式，改为只认 `=`，并对疑似漏写的情况给出警告。
- 所有规则（包括门控收）都通过 `#error` 报告失败；省略 `output` 时统一输出最后一步的结果；输入不再做隐式类型转换。
