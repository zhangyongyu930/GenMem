# GenMem 规范（Spec）

> 状态：草案 v0.3 · 最后更新：2026-12-10
> 设计要点见 [`spec_brief.md`](spec_brief.md)，项目目标见 [`intent.md`](intent.md)。
> 本文在 `spec_brief.md` 的基础上展开成完整规范。凡是 brief 中没有、由本文补上的设计，都标注 **【补充】** 并说明理由，请重点审阅这些地方。
> **【开放】** 表示尚未确定方案的问题。

---

## 0. 术语

| 术语 | 含义 |
|---|---|
| 消息队列 | 只追加的消息日志，是系统唯一的真实消息来源 |
| 消息 | 队列中的一条记录，由某个 Plugin 按某条规则发出 |
| 全局操作 id（`op_id`） | 每次上层调用分配的 id，随消息一路传递 |
| Plugin | 唯一可以收发消息的对象 |
| 规则 | Plugin 中的一个加工过程：需要的消息到齐后触发，产生输出消息 |
| 门控 Plugin（发） | 接收上层调用，向队列发出第一条消息 |
| 门控 Plugin（收） | 监测队列，取出某条消息作为上层调用的返回值 |
| View Plugin | 持有存储，以 `List[Node]` 或 `Graph[Node]` 组织数据 |
| 执行 Plugin | 语言模型、embedding 模型、RRF 聚合等计算单元 |
| Node | View Plugin 中一个单位的数据 |
| 执行引擎 | 用 Python 实现的运行时，加载 YAML 并驱动所有 Plugin |
| 消息引用 | 用 `<Plugin 名>.<规则名>` 指代"某个 Plugin 经由某条规则发出的消息" |

---

## 1. 总体设计

### 1.1 基本原则

1. **Event Sourcing**：消息队列只追加、不修改，是系统唯一的真实消息来源。
2. **Plugin 是唯一的收发者**：执行引擎本身不产生业务消息，一切消息都由某个 Plugin 的某条规则发出。
3. **Plugin 之间只通过消息协作**，不直接互相调用。
4. **全部用 YAML 声明**：记忆设计者只写 YAML 和 prompt；执行引擎用 Python 实现。
5. **不区分读和写**：存入数据、提取数据都只是 Plugin 规则中的动作，最终都表现为收发消息。

### 1.2 整体结构

```
                     上层调用 add / update / search / …
                        │                          ▲
                        ▼                          │ 返回值
              ┌──────────────────┐       ┌──────────────────┐
              │  门控 Plugin（发）│       │  门控 Plugin（收）│
              └────────┬─────────┘       └────────▲─────────┘
                       │ 发消息（新 op_id）         │ 收消息（按 op_id）
 ══════════════════════▼═══════ 消息队列（只追加）══╧═══════════════════
        ▲   │              ▲   │              ▲   │
   发消息│   │收消息    发消息│   │收消息    发消息│   │收消息
        │   ▼              │   ▼              │   ▼
 ┌────────────────┐ ┌────────────────┐ ┌────────────────┐
 │  View Plugin   │ │  View Plugin   │ │  执行 Plugin    │  …
 │  List[Node]    │ │  Graph[Node]   │ │  LLM / 嵌入 /   │
 │  私有存储       │ │  私有存储       │ │  RRF …         │
 └────────────────┘ └────────────────┘ └────────────────┘

 执行引擎（Python）：加载 YAML → 校验 → 推进每个 Plugin 的指针 → 维护规则执行状态 → 触发规则 → 追加输出消息
```

### 1.3 一次操作的生命周期

1. 上层调用某个操作，比如 `add`。
2. 执行引擎分配一个新的 `op_id`，让门控 Plugin（发）向队列发出一条消息，内容是操作名和输入。
3. 订阅了这条消息的规则把它记入自己的执行状态（按 `op_id` 索引）。某条规则需要的消息都到齐后，规则触发。
4. 规则执行：View Plugin 存入或提取 Node，执行 Plugin 调用模型或做计算。然后发出新消息，继承相同的 `op_id`。
5. 第 3、4 步不断重复，消息在 Plugin 之间逐步加工。
6. 门控 Plugin（收）等到它需要的、带有该 `op_id` 的消息，把消息内容作为返回值交给上层。

---

## 2. 消息

### 2.1 字段

| 字段 | 类型 | 说明 | 来源 |
|---|---|---|---|
| `seq` | int | 全局编号，单调递增，由执行引擎在追加时分配 | brief |
| `plugin` | str | 发出这条消息的 Plugin 名称 | brief |
| `rule` | str | 发出这条消息所用的规则名称 | brief |
| `op_id` | str | 全局操作 id。门控 Plugin（发）分配，之后的消息一律继承 | brief |
| `content` | str | JSON 字符串，消息的具体内容。引擎用 `json.loads` 解析后交给规则处理 | brief |
| `inputs` | list[int] | 触发这条消息的输入消息 `seq` 列表 | 【补充】 |
| `ts` | timestamp | 追加时间 | 【补充】 |

【补充】理由：
- `inputs`：一是用于溯源，可以从任意一条消息追溯到它由哪些消息加工而来；二是用于重放时去重（见 §7.4）。由门控 Plugin（发）发出的消息，其 `inputs` 为空。
- `ts`：记忆系统常常需要按时间组织和检索（如最近的消息、时间线），View Plugin 生成 Node 时也需要时间。

### 2.2 示例

```json
{
  "seq": 1024,
  "plugin": "gate_in",
  "rule": "add",
  "op_id": "op-7f3a",
  "content": "{\"op\": \"add\", \"input\": {\"messages\": [{\"role\": \"user\", \"content\": \"我下周去东京出差\"}]}}",
  "inputs": [],
  "ts": "2026-12-10T10:00:00Z"
}
```

### 2.3 消息引用

规则用 `<Plugin 名>.<规则名>` 指定自己需要哪种消息，例如 `gate_in.add`、`extractor.extract`。这一对 `(plugin, rule)` 唯一确定了一类消息的来源。

### 2.4 `op_id` 的传递规则

- 门控 Plugin（发）为每次上层调用生成新的 `op_id`。
- 其他规则发出的消息，`op_id` 与触发它的输入消息相同。
- 一条规则触发时，它的所有输入消息必须属于同一个 `op_id`。这由规则执行状态保证（见 §4.3）。

---

## 3. YAML 总体结构

一个记忆系统就是一个 YAML 文件，内容是 Plugin 的列表：

```yaml
plugins:
  - name: <名称>
    kind: gate_in | gate_out | view | exec
    ...            # 各类型特有的字段，见 §5–§8
    rules: [...]   # 规则列表（门控 Plugin（发）没有规则）
```

prompt 可以直接写在 YAML 里，也可以引用单独的文件。

---

## 4. Plugin 的通用结构

### 4.1 字段

| 字段 | 是否声明 | 说明 |
|---|---|---|
| `name` | 声明 | Plugin 名称，全局唯一 |
| `kind` | 声明 | Plugin 类型：`gate_in` / `gate_out` / `view` / `exec` |
| `rules` | 声明 | 规则列表 |
| `storage` | 声明（仅 View） | 私有的存储后端，见 §6.2 |
| `config` | 声明（仅执行 Plugin） | 模型等配置，见 §7.2 |
| 指针 | 引擎维护 | 该 Plugin 已经读到了队列的哪个 `seq` |
| 规则执行状态 | 引擎维护 | 按 `op_id` 索引的等待表，见 §4.3 |

### 4.2 规则的字段

```yaml
rules:
  - name: <规则名>                 # 在本 Plugin 内唯一，写入输出消息的 rule 字段
    needs:                         # 需要哪些消息才能触发
      - {from: <plugin>.<rule>, as: <别名>}
      - {from: <plugin>.<rule>, as: <别名>}
    do: ...                        # 加工动作，格式取决于 Plugin 类型
    output: ...                    # 输出消息的内容（JSON 模板）
```

| 字段 | 说明 | 来源 |
|---|---|---|
| `name` | 规则名称 | brief |
| `needs` | 需要的消息列表，每项用"从哪个 Plugin 经过哪条规则发出"指定，`as` 是在本规则中使用的别名 | brief |
| `do` | 加工动作 | brief（"加工过程"） |
| `output` | 输出消息的内容 | brief |
| `when` | 可选的触发条件：消息都到齐后，再判断是否真正执行 | 【补充】 |
| `retry` | 可选的失败重试次数 | 【补充】 |

【补充】理由：
- `when`：有些情况下消息到齐了也不需要执行，比如抽取出的事实为空时，不必再调用 embedding 模型。
- `retry`：执行 Plugin 调用外部模型可能失败，需要声明重试策略。失败的后续处理见 §8.5。

### 4.3 规则执行状态

每条规则在执行引擎中都有一张**等待表**，按 `op_id` 索引：

```
等待表（规则 extractor.extract）
┌─────────┬──────────────────────┬──────────────────────┐
│ op_id   │ ctx ← session.append │ sim ← fact.similar   │
├─────────┼──────────────────────┼──────────────────────┤
│ op-7f3a │ seq 1027 ✓           │ （等待中）            │
│ op-8c21 │ seq 1031 ✓           │ seq 1033 ✓  → 触发    │
└─────────┴──────────────────────┴──────────────────────┘
```

- Plugin 的指针读到一条消息时，执行引擎找出本 Plugin 中所有 `needs` 包含该消息来源 `(plugin, rule)` 的规则，把消息放进对应规则、对应 `op_id`、对应别名的格子里。
- 某个 `op_id` 的所有格子都填满时，规则触发，所用的消息就是格子里的这些。触发后清除这一行。
- 只需要一种消息的规则，每到一条就触发一次。

【补充】同一个 `op_id` 下，同一个格子在规则触发前又收到一条消息时：**每个格子是一个先进先出的队列**，只要所有格子都非空就触发，每次各取最前面的一条。这样同一操作中先后到达的多批消息会按顺序配对，结果是确定的。

【补充】等待表本身也可以由消息队列重建：从指针的起点重放消息，就能得到相同的等待表。所以它不是额外的事实来源。

### 4.4 引用消息内容

在 `do`、`output`、`when` 和 prompt 中，用 `${别名.路径}` 引用输入消息解析后的 JSON 内容。在 `do` 中给某个动作的结果命名后，也可以用 `${结果名.路径}` 引用。

| 写法 | 含义 |
|---|---|
| `${facts}` | 别名为 `facts` 的输入消息的全部内容 |
| `${facts.items}` | 内容中的 `items` 字段 |
| `${facts.items[0].text}` | 下标访问 |
| `${hits}` | `do` 中名为 `hits` 的动作的结果 |
| `${$op_id}` | 当前 `op_id`（以 `$` 开头的是消息字段而不是内容） |

【补充】需要一种很小的表达式能力来写 `when` 条件，比如 `${facts.items} != []`、`len(${facts.items}) > 0`。具体语法见 §11 开放问题。

### 4.5 输出

- 规则每触发一次，**发出一条消息**。`output` 是这条消息的 JSON 内容模板。
- 内容可以包含列表。比如一次抽取出 5 条事实，就发一条消息，内容是 5 条事实的列表，而不是发 5 条消息。

【补充】理由：一次触发对应一条输出，门控 Plugin（收）就能确定地等到"这次操作的最终结果"。如果拆成很多条消息，就很难判断什么时候所有结果都已到齐；内容为空时（比如没有抽取到事实），也仍然会有一条消息让流程继续走到结束。

---

## 5. 门控 Plugin（发）

### 5.1 作用

一切的起点，直接对接上层。它没有推导规则，收到上层调用后，按固定格式发一条消息。

### 5.2 字段

```yaml
- name: gate_in
  kind: gate_in
  operations:                      # 用户自定义的操作
    add:
      input: {messages: list}      # 上层调用要传入的参数
    search:
      input: {query: str, k: int}
```

| 字段 | 说明 |
|---|---|
| `name` | Plugin 名称 |
| `operations` | 用户自定义的操作列表，每个操作声明输入参数 |

【补充】操作的 `input` 参数声明：执行引擎据此在调用时校验参数，减少格式错误的消息进入队列。

### 5.3 发出的消息

每次上层调用 `<操作名>(参数)`：

| 字段 | 值 |
|---|---|
| `plugin` | 门控 Plugin（发）的名称，如 `gate_in` |
| `rule` | 操作名，如 `add` |
| `op_id` | 新分配的全局操作 id |
| `content` | `{"op": "<操作名>", "input": {<参数>}}` |
| `inputs` | 空 |

其他 Plugin 用 `gate_in.add`、`gate_in.search` 这样的消息引用来订阅某种操作。

---

## 6. View Plugin

### 6.1 作用

存储需要的信息，比如因果图、entity 图、session 总结。它拥有自己的存储后端，有两种基本动作：
- **存入**：把收到的消息内容提取出来，形成 Node 存入存储。
- **提取**：从 Node 中取出数据，形成新的消息发出去，交给后续的 Plugin 处理。

### 6.2 字段

```yaml
- name: fact_store
  kind: view
  structure: list                  # list | graph
  node:                            # Node 的数据字段
    text: str
    embedding: vector
    hash: str
  edges:                           # 仅 graph：边的类型
    - {type: causes}
    - {type: mentions}
  storage:                         # 私有的存储后端
    nodes:  {backend: sqlite, path: data/fact_store.db}
    vector: {backend: sqlite-vec, field: embedding}
    text:   {backend: fts5, field: text}
  rules: [...]
```

| 字段 | 说明 | 来源 |
|---|---|---|
| `name`、`rules` | 同通用结构 | brief |
| `structure` | `list` 或 `graph` | brief |
| `node` | Node 的数据字段：明文、embedding 等 | brief |
| `storage` | 私有的存储后端：Node 存储、向量库、明文索引等 | brief |
| `edges` | 图的边类型 | 【补充】graph 结构需要声明边的类型 |

**存储私有**：每个 View Plugin 只能访问自己的 `storage`。其他 Plugin 要用它的数据，只能通过消息让它提取。具体后端（SQLite、向量库等）由执行引擎提供适配器，YAML 只做选择和配置。

### 6.3 Node 的元信息

除了 `node` 中声明的数据字段，执行引擎为每个 Node 自动维护以下元信息【补充】：

| 元信息 | 说明 |
|---|---|
| `node_id` | 唯一标识 |
| `created_seq` | 创建它的消息 `seq` |
| `updated_seq` | 最后修改它的消息 `seq` |
| `op_id` | 创建它的操作 |
| `version` | 每次修改加一 |
| `created_at` / `updated_at` | 时间 |

理由：brief 提到 Node "可能包含元信息"。上面这些元信息让每个 Node 都能追溯到产生它的消息，从而通过消息的 `inputs` 追溯到原始输入。

### 6.4 规则中的动作

View Plugin 规则的 `do` 是一串按顺序执行的动作，每个动作可以用 `as` 给结果命名，供后面的动作和 `output` 引用：

```yaml
do:
  - {insert: ${new.input.messages}, as: inserted}
  - {recent: 10, as: recent}
output:
  recent: ${recent}
```

**存入类动作**

| 动作 | 说明 |
|---|---|
| `insert` | 把一个或一组对象作为新 Node 存入 |
| `update` | 按 `node_id` 修改 Node 的字段 |
| `upsert` | 按指定字段匹配，存在则修改，否则插入 |
| `insert_new` | 按指定字段去重，只插入不存在的 |
| `link` | 仅 graph：在两个 Node 之间建立某种类型的边 |
| `unlink` | 仅 graph：删除边 |

**提取类动作**

| 动作 | 说明 |
|---|---|
| `get` | 按 `node_id` 取 Node |
| `filter` | 按字段条件取 Node |
| `recent` | 取最近的 n 个 Node |
| `vector_search` | 向量相似度检索 |
| `text_search` | 明文索引检索 |
| `neighbors` | 仅 graph：沿指定类型的边取相邻 Node |

【补充】这些动作的具体列表是本文补充的，对应 brief 中的"存入 Node"和"从 Node 中提取数据"。存入和提取可以出现在同一条规则里。动作由执行引擎用 Python 实现，YAML 只负责组合和传参。

### 6.5 处理顺序

【补充】View Plugin 按指针顺序**一条一条**处理消息。因为它有状态，按顺序处理能保证：同样的消息序列，总是产生同样的存储内容。

---

## 7. 执行 Plugin

### 7.1 作用

语言模型、embedding 模型、RRF 聚合等计算单元。它接收其他 Plugin 发出的消息，按规则执行，再把结果作为消息发出去。它没有存储。

### 7.2 字段

```yaml
- name: extractor
  kind: exec
  engine: llm                      # llm | embedding | rrf | rerank | …
  config: {model: deepseek-chat, temperature: 0}
  rules:
    - name: extract
      needs:
        - {from: session.append, as: ctx}
        - {from: fact_store.similar, as: sim}
      do:
        prompt: |
          你是记忆抽取器。已有记忆：
          ${sim.items}
          最近的对话：
          ${ctx.recent}
          请抽取新的事实，返回 JSON：{"facts": [{"text": "..."}]}
      output: ${result}
```

| 字段 | 说明 | 来源 |
|---|---|---|
| `name`、`rules` | 同通用结构 | brief |
| `engine` | 执行的类型：语言模型、embedding 模型、RRF 聚合等 | brief |
| `config` | 模型名称、参数等 | 【补充】不同的执行 Plugin 需要指定不同的模型 |

### 7.3 各类引擎的 `do`

| `engine` | `do` 的内容 | `${result}` |
|---|---|---|
| `llm` | `prompt`：用户写的 prompt，可以引用输入消息内容 | 模型输出解析成的 JSON |
| `embedding` | `texts`：要嵌入的文本或文本列表 | 向量或向量列表 |
| `rrf` | `lists`：要融合的若干排名列表；`k`：RRF 参数 | 融合后的列表 |
| `rerank` | `query`、`candidates` | 重新排序的列表 |

- **`llm` 的功能完全由用户写的 prompt 决定。** 模型输出必须是 JSON，因为它会成为输出消息的内容。
- 【补充】`llm` 可以选择声明 `output_schema`，执行引擎据此校验模型输出，不符合时按 `retry` 重试。

### 7.4 处理顺序

【补充】执行 Plugin 没有状态，执行引擎可以**并发**执行它的多次触发，因为调用模型很慢。每次触发完成后，追加一条输出消息。同一 `op_id` 内的先后顺序由 `needs` 的依赖关系自然保证。

---

## 8. 门控 Plugin（收）

### 8.1 作用

监测消息队列。当某次操作需要的消息到达时，取出消息内容，作为这次操作的返回值交给上层。

### 8.2 字段

```yaml
- name: gate_out
  kind: gate_out
  rules:
    - name: add                    # 与门控 Plugin（发）中的操作名对应
      needs: [{from: fact_store.save, as: saved}]
      output: ${saved}
    - name: search
      needs: [{from: fuser.fuse, as: res}]
      output: ${res.items}
```

| 字段 | 说明 | 来源 |
|---|---|---|
| `rules[].name` | 对应的操作名 | brief |
| `rules[].needs` | 哪条消息到达时就返回 | brief |
| `rules[].output` | 返回给上层的值 | brief |
| `rules[].timeout` | 超时时间 | 【补充】 |

### 8.3 返回机制

- 上层调用操作后，执行引擎等待门控 Plugin（收）中同名规则、在同一 `op_id` 上触发。
- 规则触发时，`output` 就是返回值。执行引擎把它交给对应的调用者。
- 门控 Plugin（收）也是 Plugin，它的触发同样会作为一条消息记入队列（`plugin` 为 `gate_out`，`rule` 为操作名）。【补充】理由：这样每次操作的完成情况也在队列里，整个过程都可以追溯。

### 8.4 超时

【补充】`timeout` 超时后返回错误。已经发出的消息不会撤回，后续消息继续处理（队列不回滚）。

### 8.5 失败的消息

【补充】执行 Plugin 重试仍然失败时，执行引擎代它发出一条失败消息：`rule` 为 `<规则名>#error`，内容包含错误信息。门控 Plugin（收）的规则可以订阅它，把失败作为返回值：

```yaml
- name: add_failed
  returns_for: add
  needs: [{from: extractor.extract#error, as: err}]
  output: {error: ${err.message}}
```

---

## 9. 执行引擎

### 9.1 组成

| 组件 | 职责 |
|---|---|
| 加载器 | 读取 YAML，解析 Plugin 和规则 |
| 校验器 | 静态检查，见 §9.3 |
| 消息队列 | 追加消息、分配 `seq`、按 `seq` 读取 |
| 路由表 | 由所有规则的 `needs` 生成：`(plugin, rule)` → 订阅它的规则列表 |
| 调度器 | 推进每个 Plugin 的指针，维护规则执行状态，触发规则 |
| 动作执行器 | 实现 View Plugin 的存入和提取动作、执行 Plugin 的各类引擎 |
| 存储适配器 | 对接各 View Plugin 声明的存储后端 |
| 上层接口 | 接收操作调用，分配 `op_id`，等待门控 Plugin（收）返回 |

### 9.2 主循环

```
loop:
  for plugin in plugins:
    while plugin.指针 < 队列末尾:
      msg = 队列[plugin.指针 + 1]
      for rule in 路由表[(msg.plugin, msg.rule)] 中属于 plugin 的规则:
        把 msg 放入 rule.等待表[msg.op_id][对应别名]
        while rule.等待表[msg.op_id] 的所有格子都非空:
          inputs = 各格子取出最前面的一条
          if rule.when 不成立: continue
          result = 执行 rule.do(inputs)
          追加消息(plugin, rule, op_id, content=result, inputs=各输入 seq)
      plugin.指针 += 1
```

- View Plugin：严格按上面的顺序串行执行。
- 执行 Plugin：`执行 rule.do` 可以交给并发的工作者，完成后再追加输出消息。

### 9.3 静态检查

加载时根据所有规则的 `needs` 生成"消息流向图"并检查【补充】：

- `needs` 中引用的 `<plugin>.<rule>` 必须存在（错误）。
- 门控 Plugin（发）的每个操作，都应该能沿着消息流向图到达门控 Plugin（收）的同名规则（错误）。
- 某条规则的输出没有任何规则需要（警告）。
- `${...}` 引用的别名必须在 `needs` 或 `do` 中定义（错误）。
- 消息流向图中有环（警告：可能无限循环）。

### 9.4 一致性与重放

这是 Event Sourcing 带来的性质：

- **View 的存储可以重建**：清空某个 View Plugin 的存储，把它的指针归零，重放队列，就能得到相同的存储内容。
- **重放时不重复调用模型**：执行 Plugin 的输出已经作为消息在队列里了。【补充】重放时，执行引擎检查"由这些 `inputs` 经这条规则产生的消息"是否已经存在，存在就直接复用，不再执行、不再追加。这正是 `inputs` 字段的用途之一。
- **崩溃恢复**：【补充】View Plugin 把"已处理到的 `seq`"保存在自己的私有存储中，和存储修改一起提交。重启后从这个位置继续，不会重复存入。

---

## 10. 示例：用本设计表达 Mem0 的 add 和 search

### 10.1 add 的消息流

```
上层 add(messages)
   │
   ▼
gate_in.add ─────────────┬──────────────────────────────┐
                         ▼                              ▼
              session.append                    embedder.embed_input
              （存入消息，提取最近 10 条）          （嵌入本次消息）
                         │                              ▼
                         │                     fact_store.similar
                         │                     （向量检索已有事实）
                         └───────────┬──────────────────┘
                                     ▼
                           extractor.extract（LLM 抽取新事实）
                                     ▼
                           embedder.embed_facts（嵌入新事实）
                                     ▼
                           fact_store.save（按 hash 去重后存入）
                                     ▼
                           gate_out.add ──► 返回给上层
```

### 10.2 search 的消息流

```
上层 search(query, k)
   │
   ▼
gate_in.search ──────────┬─────────────────────────┐
                         ▼                         ▼
              embedder.embed_query        fact_store.text_hits
                         ▼                （明文检索）
              fact_store.vector_hits               │
              （向量检索）                          │
                         └────────────┬────────────┘
                                      ▼
                            fuser.fuse（RRF 融合）
                                      ▼
                            gate_out.search ──► 返回给上层
```

### 10.3 YAML

```yaml
plugins:
  # ---------- 门控 Plugin（发） ----------
  - name: gate_in
    kind: gate_in
    operations:
      add:    {input: {messages: list}}
      search: {input: {query: str, k: int}}

  # ---------- View Plugin：会话消息 ----------
  - name: session
    kind: view
    structure: list
    node: {role: str, content: str}
    storage:
      nodes: {backend: sqlite, path: data/session.db}
    rules:
      - name: append
        needs: [{from: gate_in.add, as: req}]
        do:
          - {insert: ${req.input.messages}}
          - {recent: 10, as: recent}
        output: {recent: ${recent}}

  # ---------- View Plugin：事实库 ----------
  - name: fact_store
    kind: view
    structure: list
    node: {text: str, embedding: vector, hash: str}
    storage:
      nodes:  {backend: sqlite, path: data/facts.db}
      vector: {backend: sqlite-vec, field: embedding}
      text:   {backend: fts5, field: text}
    rules:
      - name: similar
        needs: [{from: embedder.embed_input, as: q}]
        do:
          - {vector_search: {vector: ${q.vector}, k: 10}, as: hits}
        output: {items: ${hits}}

      - name: save
        needs: [{from: embedder.embed_facts, as: f}]
        do:
          - {insert_new: ${f.facts}, key: hash, as: added}
        output: {added: ${added}}

      - name: vector_hits
        needs: [{from: embedder.embed_query, as: q}]
        do:
          - {vector_search: {vector: ${q.vector}, k: ${q.k}}, as: hits}
        output: {items: ${hits}}

      - name: text_hits
        needs: [{from: gate_in.search, as: req}]
        do:
          - {text_search: {query: ${req.input.query}, k: ${req.input.k}}, as: hits}
        output: {items: ${hits}}

  # ---------- 执行 Plugin：embedding ----------
  - name: embedder
    kind: exec
    engine: embedding
    config: {model: text-embedding-3-small}
    rules:
      - name: embed_input
        needs: [{from: gate_in.add, as: req}]
        do: {texts: ${req.input.messages[*].content}, join: true}
        output: {vector: ${result}}

      - name: embed_facts
        needs: [{from: extractor.extract, as: ex}]
        when: len(${ex.facts}) > 0
        do: {texts: ${ex.facts[*].text}}
        output:
          facts: zip(${ex.facts}, embedding=${result}, hash=md5(${ex.facts[*].text}))

      - name: embed_query
        needs: [{from: gate_in.search, as: req}]
        do: {texts: ${req.input.query}}
        output: {vector: ${result}, k: ${req.input.k}}

  # ---------- 执行 Plugin：LLM 抽取 ----------
  - name: extractor
    kind: exec
    engine: llm
    config: {model: deepseek-chat, temperature: 0}
    rules:
      - name: extract
        needs:
          - {from: session.append,     as: ctx}
          - {from: fact_store.similar, as: sim}
        do:
          prompt: prompts/additive_extraction.md
        output: ${result}          # 约定 prompt 要求模型返回 {"facts": [...]}

  # ---------- 执行 Plugin：RRF 融合 ----------
  - name: fuser
    kind: exec
    engine: rrf
    rules:
      - name: fuse
        needs:
          - {from: fact_store.vector_hits, as: v}
          - {from: fact_store.text_hits,   as: t}
        do: {lists: [${v.items}, ${t.items}], k: 60}
        output: {items: ${result}}

  # ---------- 门控 Plugin（收） ----------
  - name: gate_out
    kind: gate_out
    rules:
      - name: add
        needs: [{from: fact_store.save, as: saved}]
        output: ${saved}
      - name: search
        needs: [{from: fuser.fuse, as: res}]
        output: ${res.items}
```

### 10.4 示例中暴露的问题

- **`when` 不成立时流程会中断**：上例中抽取结果为空时，`embed_facts` 不执行，`fact_store.save` 就收不到消息，`gate_out.add` 会一直等到超时。可选的解决办法：`when` 不成立时仍然发出一条内容为空的消息；或者干脆去掉 `when`，让下游自己处理空列表。【开放】
- **跨字段组装**：`embed_facts` 的 `output` 需要把事实、向量和 hash 拼成一个列表，这里用了 `zip(...)`、`md5(...)` 这样的函数。表达式里需要哪些内置函数，见 §11。

---

## 11. 开放问题

1. **表达式能力**：`${...}` 的路径语法，以及 `when` 和 `output` 中允许的运算和内置函数（如 `len`、`zip`、`md5`）。要足够用，但不能变成通用编程语言。
2. **`when` 不成立时的行为**：不发消息，还是发一条空消息（见 §10.4）。
3. **没有上层操作的流程**：后台整合、衰减、遗忘等不由上层调用触发。它们从哪里获得 `op_id`？是否需要一个定时发消息的门控 Plugin？
4. **Graph View 的完整动作集**：除了 `link` / `unlink` / `neighbors`，因果图、entity 图还需要哪些存入和提取动作。
5. **一条消息被多个操作需要**：当前每条消息只属于一个 `op_id`。是否存在需要跨操作汇合消息的场景。
6. **修改 YAML 后的重建**：改了某个 View 的结构或规则后，是清空重放整个队列，还是只重放部分。
7. **存储后端的选择**：第一版支持哪些后端（如 SQLite + sqlite-vec + FTS5，或 PostgreSQL + pgvector）。
