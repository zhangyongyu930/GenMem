# GenMem 规范（Spec，新版）

> 状态：v1.0 · 最后更新：2026-12-10
> 基于 [`spec.md`](spec.md)（草案 v0.3）修订。用 v0.3 写出 Mem0、Hindsight、Honcho、Letta 四个系统（见 [`systems/`](systems/README.md)）的过程中加了一些扩展，本版把它们作为原生设计并入，并统一了原来不一致的地方。
> 标注 **【变更】** 的地方与 v0.3 不同，标注 **【新增】** 的是 v0.3 没有的内容。所有差异汇总在 §13。
> 执行引擎 `genmem/` 实现了本文的全部内容。

---

## 0. 术语

| 术语 | 含义 |
|---|---|
| 消息队列 | 只追加的消息日志，是系统唯一的真实消息来源 |
| 消息 | 队列中的一条记录，由某个 Plugin 按某条规则发出 |
| `op_id` | 全局操作 id：每次上层调用（或定时触发）分配一个，随消息一路传递 |
| Plugin | 唯一可以收发消息的对象，分为四类：门控（发）、View、执行、门控（收） |
| 规则 | Plugin 中的一个加工过程：需要的消息到齐后触发，执行若干**步骤**，发出一条输出消息 |
| 步骤 **【新增】** | 规则 `do` 列表中的一项。由一个**动词**加上参数组成，例如 `insert`、`vector_search`、`call`、`let`、`foreach` |
| 消息引用 | `<Plugin 名>.<规则名>`，指代"某个 Plugin 经由某条规则发出的消息"；`<Plugin>.<规则>#error` 指代这条规则的失败消息 |
| 多来源 **【新增】** | `needs` 中的一项可以列出多个消息引用，其中任何一条到达都能填满这个格子 |
| 有界循环 **【新增】** | 消息流向图中的环，由 `when` 保证会终止（例如智能体工具循环、分批整合） |
| 后续分支 **【新增】** | 门控（收）已经返回之后，同一 `op_id` 上仍在继续的消息加工（例如写入后的后台整合） |
| 定时操作 **【新增】** | 声明了 `schedule` 的操作，由引擎按时间间隔自动发起 |
| 执行引擎 | 用 Python 实现的运行时，负责加载 YAML 并驱动所有 Plugin |

---

## 1. 总体设计

### 1.1 基本原则

1. **Event Sourcing**：消息队列只追加、不修改，是系统唯一的真实消息来源。
2. **Plugin 是唯一的收发者**：执行引擎本身不产生业务消息。
3. **Plugin 之间只通过消息协作**，不直接互相调用。
4. **全部用 YAML 声明**：记忆设计者只写 YAML 和 prompt，执行引擎用 Python 实现。
5. **不区分读和写**：存入和提取都只是规则中的步骤。
6. **【新增】一种执行模型**：所有规则的 `do` 都是步骤列表，四类 Plugin 只在"能用哪些动词"上有区别（§5）。中间变量、条件和逐项处理都用通用步骤 `let`、`when`、`foreach` 表达，不为某个引擎单独设计参数。
7. **【新增】确定性**：同样的消息序列总是产生同样的存储内容。为此 Node 的 id 和时间戳都来自消息（§7.3），时间以消息时间为准（`${$now}`），表达式没有副作用。

### 1.2 整体结构

```
                     上层调用 add / search / … ，或定时操作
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
 │  List[Node]    │ │  Graph[Node]   │ │  llm / 嵌入 /   │
 │  私有存储       │ │  私有存储       │ │  rrf / …       │
 └────────────────┘ └────────────────┘ └────────────────┘
```

### 1.3 一次操作的生命周期

1. 上层调用某个操作（或定时操作到期），执行引擎分配新的 `op_id`，由门控（发）发出第一条消息。
2. 需要这条消息的规则把它放进自己的等待表（按 `op_id` 索引）。某条规则的格子都填满后，规则触发。
3. 规则依次执行步骤，然后发出**一条**输出消息，`op_id` 不变，`inputs` 记录触发它的消息。
4. 第 2、3 步不断重复。消息流向图中可以有环（有界循环），也可以有分支在返回之后继续加工（后续分支）。
5. 门控（收）中返回这个操作结果的规则触发后，它的输出就是返回值。
6. 【新增】如果不再有任何规则能够触发，但操作还没有返回，引擎立即报告**停滞**（§9.4），不用等到超时。

---

## 2. 消息

### 2.1 字段

| 字段 | 类型 | 说明 |
|---|---|---|
| `seq` | int | 全局编号，从 1 开始，单调递增 |
| `plugin` | str | 发出这条消息的 Plugin |
| `rule` | str | 发出这条消息的规则；失败消息为 `<规则名>#error` |
| `op_id` | str | 门控（发）分配，之后的消息一律继承 |
| `content` | str | JSON 字符串；引擎解析后交给规则使用 |
| `inputs` | list[int] | 触发这条消息的输入消息的 `seq`，按 `needs` 的顺序排列；门控（发）的消息为空 |
| `ts` | timestamp | 追加时间 |

`inputs` 的两个用途：
- **溯源**：从任意一条消息，或任意一个 Node 的 `created_seq`，沿 `inputs` 可以追溯到原始输入（`lineage`）。
- **去重**：`(plugin, rule, op_id, inputs)` 唯一确定一次触发，重放时据此复用已有输出（§10.4）。

### 2.2 `op_id` 的传递

- 门控（发）为每次调用生成新的 `op_id`。
- 其他规则发出的消息，`op_id` 与触发它的输入消息相同。
- 一条规则触发时，它的所有输入消息都属于同一个 `op_id`，这由等待表保证（§4.3）。

### 2.3 失败消息 **【变更：适用于所有规则】**

任何规则（View、执行、门控收）在求值或执行时出错（执行 Plugin 在 `retry` 次重试之后仍然失败），引擎会代它发出一条失败消息：

- `rule` 为 `<规则名>#error`；
- 内容为 `{message, type, plugin, rule, attempts}`；
- `inputs` 与这次触发相同。

View 规则失败时，它这次触发做的存储修改会被回滚。失败消息可以像普通消息一样被订阅（§9.3）。如果没有任何规则订阅，调用方会立即收到错误（§9.4）。

---

## 3. YAML 总体结构

```yaml
name: <系统名>                 # 可选，默认取文件名
description: <一句话描述>       # 可选
plugins:
  - name: <名称>              # 全局唯一，不能包含 "." 或 "#"
    kind: gate_in | gate_out | view | exec
    ...                       # 各类型特有的字段，见 §6–§9
    rules: [...]              # 门控（发）没有规则
```

- `${…}` 可以直接写在 YAML 的任何位置，包括 `{…}` 流式映射内部。引擎在解析 YAML 之前会先把它保护起来。
- 【新增】在流式映射里，`{k: str?}` 中的可选类型标记 `?` 会被自动加上引号。
- prompt 可以写在 YAML 里，也可以写成相对于 YAML 文件的路径（`.md`、`.txt`、`.prompt`、`.j2`）。

---

## 4. 规则

### 4.1 字段

```yaml
rules:
  - name: <规则名>                       # 在本 Plugin 内唯一
    needs:                               # 需要哪些消息才能触发（逻辑与）
      - {from: <plugin>.<rule>, as: <别名>}
      - {from: [<p1>.<r1>, <p2>.<r2>], as: <别名>}   # 【新增】多来源：任一到达即可填满这个格子
    when: <条件>                          # 可选：格子都满之后，是否真正执行
    do: [<步骤>, ...]                     # 步骤列表，见 §5
    output: <模板>                        # 可选：输出消息的内容
    else: <模板>                          # 【新增】可选：when 不成立时的输出
    retry: <次数>                         # 可选，默认 0
    timeout: <秒>                         # 仅门控（收）
    returns_for: <操作名>                 # 仅门控（收），默认与规则名相同
```

| 字段 | 说明 |
|---|---|
| `needs` | 每一项是一个格子。`from` 可以是一个消息引用，也可以是引用列表（多来源）。`as` 默认取规则名 |
| `when` | 条件表达式（§4.4）。可以引用输入消息、`$` 字段 |
| `do` | 步骤列表（§5）。执行 Plugin 可以把 `do` 简写成一个映射，等同于 `[{call: <映射>}]` |
| `output` | 输出消息的内容模板。**【新增】** 省略时，输出最后一个步骤的结果（§4.5） |
| `else` | **【新增】** `when` 不成立时：写了 `else` 就发出 `else` 的内容（规则名不变），没写就不发消息 |
| `retry` | 仅执行 Plugin：失败时的重试次数，每次重试都从原始输入重新执行全部步骤，用尽后发出 `#error`。View 是确定性的，不重试，失败即回滚并发出 `#error` |

### 4.2 多来源 **【新增】**

`from: [a.x, b.y]` 表示 `a.x` 或 `b.y` 的消息都可以填这个格子，格子仍是先进先出（§4.3）。这是表达以下几种模式的原生手段：

- **有界循环**：智能体循环的第一轮状态来自门控，以后各轮来自上一轮的结果，例如 `from: [messages.user_turn, loop.next]`。
- **多个入口共用一条加工链**：显式调用和自动触发走同一条链，例如 `from: [gate_in.consolidate, memory.retain]`。
- **把不同来源的同类消息汇合**：例如更新和删除都需要清理实体，`from: [memories.update, memories.delete]`。

多来源规则的下游要能处理每个来源的内容格式，通常用 `coalesce` 统一（§4.4）。

### 4.3 等待表

每条规则都有一张按 `op_id` 索引的等待表，每个 `needs` 项对应一个格子：

- Plugin 的指针读到一条消息时，引擎找出本 Plugin 中所有在某个格子里列出了这条消息来源的规则，把消息放进对应规则、对应 `op_id`、对应格子。
- **每个格子是先进先出的队列。** 一个 `op_id` 的所有格子都非空时，规则触发，每个格子各取最前面的一条。这样同一操作中先后到达的多批消息会按顺序配对。
- 一行的所有格子都清空后，这一行被删除。
- 同一条规则里，如果多个格子需要同一种来源，到达的消息放进当前最空的那个格子。
- 等待表可以从队列重建（§10.4），所以它不是额外的事实来源。

### 4.4 表达式语言 **【变更：只有一种写法表示表达式】**

YAML 中的字符串值有四种解释：

| 写法 | 含义 |
|---|---|
| `"${a.b[0].c}"`（恰好是一个引用） | 被引用的值，保留类型（列表、对象、数字……） |
| `"=<表达式>"` | 求值表达式 |
| 含有 `${…}` 的其他字符串 | 模板：每个 `${…}` 替换成它的文本形式（非字符串用 JSON） |
| 其他字符串 | 字面量 |

【变更】v0.3 的示例里出现过不带 `=` 的 `zip(...)`。本版中，**只有以 `=` 开头的值才是表达式**。下面三处例外，它们本身就是表达式，`=` 可写可不写：

- `when`（规则级和步骤级）
- `rrf` 引擎的 `formula`

如果一个不带 `=` 的值看起来像表达式（例如以内置函数调用开头，或者是 `${x} > 0` 这样的比较），静态检查会给出警告。

**引用路径。**

| 写法 | 含义 |
|---|---|
| `${name}` | 输入别名，或某个步骤绑定的名字 |
| `${a.b}`、`${a['k']}` | 字段 |
| `${a[0]}`、`${a[-1]}` | 下标 |
| `${a[*].text}` | 投影：对列表中的每个元素取后面的路径，得到一个列表 |
| `${$op_id}`、`${$now}`、`${$seq}`、`${$plugin}`、`${$rule}` | 消息字段和上下文字段。`$now` 是输入消息中最晚的 `ts`，不是墙钟时间，所以重放时不变 |

取不到的路径得到 `null`；引用一个没有定义的名字是错误。

**表达式语法。**

- 字面量：数字、`'字符串'`、`"字符串"`、`true`、`false`、`null`、`[列表]`、`{键: 值}`。
- 运算符：`+ - * / %`、`== != < <= > >=`、`in`、`not in`、`and`、`or`、`not`。
- 后缀：`.字段` 和 `[表达式]`，用于从计算结果中取值，例如 `=${units}[${i}].node_id`。
- 函数：只能调用白名单中的内置函数，参数可以按位置或按名字传（`f(x, k=v)`）。
- 语言**没有**赋值、循环、lambda，也不能访问 Python 属性：`.__class__` 只是读取一个名为 `__class__` 的字段。

**内置函数。** 处理字符串的函数，传入列表时会对每个元素分别计算。

| 类别 | 函数 |
|---|---|
| 基础 | `len` `str` `int` `float` `bool` `round` `abs` `min` `max` `sum` `floor` `div` `mod` `if(c,a,b)` `coalesce(...)`/`default` `json` `md5` `get(obj,key,default)` `equals(xs,v)` `lengths(xs)` |
| 列表与对象 | `zip(list, f=list…)`/`zip(f=list…)` `set(items, f=…)` `merge` `pick` `omit` `lift(items,'f')` `pluck` `filter(items, f=v)` `exclude` `count` `unique(items,key)` `sort_by` `take` `skip` `first` `last` `flatten` `concat` `wrap` `range` `enumerate(items,'idx',start)` `lookup(items,key_field,keys,value_field)` `explode(items,'f',as=…)` `keys` `values` `minus(a,b)` `contains` `index_of` |
| 文本 | `lower` `upper` `strip` `replace` `re_replace` `split` `join(xs,sep)` `truncate` `tokens` `sentences` `chunk(text,size,overlap)` `grep(xs,pattern)` `startswith` `fmt(items,tmpl)` `lines(items,tmpl,sep)` `approx_tokens` `take_tokens(items,budget,field,from_end)` |
| 时间与分数 | `now` `date_add(iso, days=…, hours=…)` `hours_between(a,b)` `sigmoid(x,steepness,midpoint)` |

**逐项模板。** `fmt` 和 `lines` 的模板使用 `{字段}`，而不是 `${…}`。字段取自列表中的每一项，例如 `lines(${msgs}, '{role}: {content}')`。这样逐项模板和上下文引用不会混淆。

### 4.5 输出

- 规则每触发一次，**只发出一条消息**。如果内容有多条，就发一条内容为列表的消息。门控（收）因此可以确定地等到"本次操作的结果"；即使结果为空（没有抽取到事实），也仍有一条消息让流程继续走下去。
- 【新增】省略 `output` 时：
  - View 和执行规则：输出最后一个步骤的结果；
  - 门控（收）规则：只有一个输入时输出它的内容，有多个输入时输出 `{别名: 内容}`。
- `output` 和 `else` 都是值模板，可以是任意 YAML 结构，其中的字符串按 §4.4 解释。

---

## 5. 步骤 **【新增：所有规则共用的执行模型】**

### 5.1 结构

`do` 是一个步骤列表，按顺序执行。每个步骤是一个映射：其中恰好有一个键是**动词**，其他键是参数。所有步骤都支持以下通用参数：

| 参数 | 说明 |
|---|---|
| `as` | 把步骤结果绑定到一个名字。后面的步骤、`output` 和 prompt 都可以用 `${名字}` 引用它 |
| `when` | 步骤级条件，不成立时跳过这个步骤 |
| `else` | 步骤被跳过时，绑定到 `as` 的值 |
| `errors_as`、`existing_as` | 部分动词的辅助结果，绑定到显式给出的名字（§7.4） |

**名字绑定规则：**

- 规则开始时，绑定为它的输入别名、`$` 字段。
- 一个步骤列表开始执行时，列表中所有步骤可能绑定的名字（`as`、`*_as`）都先绑定为 `null`。
- 一个步骤被跳过时，如果写了 `else`，就把 `else` 的值绑定到 `as`；否则不改变已有的绑定。
- 所以多个步骤可以共用一个 `as`，由各自的 `when` 选出实际执行的那一个（例如 Letta 中按工具名分派的写法）。

### 5.2 动词

| 动词 | 可用于 | 说明 |
|---|---|---|
| `let: <值>` | 所有类型 | 求值并绑定 |
| `foreach: <列表>` | 所有类型 | 对每一项执行 `do` 子步骤。每项绑定到 `item`（默认名 `item`）；序号绑定到 `index`。不写 `collect` 时，结果是每一轮最后一步的值组成的列表；写了 `collect: <名字>` 时，结果是每一轮该名字的值组成的列表，其中列表值会被拼接 |
| `insert` `update` `upsert` `insert_new` `delete` `link` `unlink` | View | 存入类动作，见 §7.4 |
| `get` `filter` `recent` `count` `vector_search` `text_search` `neighbors` `spread` | View | 提取类动作，见 §7.4 |
| `call: {<引擎参数>}` | 执行 | 用给定参数调用本 Plugin 的引擎（§8.3）。不写 `as` 时绑定到 `result` |

门控（收）没有 `do`。门控（发）没有规则。

### 5.3 统一了什么

v0.3 中的几种"小语法"在本版中都改成通用步骤的组合：

| v0.3 / 中间版本 | 本版 |
|---|---|
| llm 的 `vars: {x: …}`（为 prompt 预先计算变量） | `- {let: …, as: x}`，然后 `- call: {prompt: …}` |
| llm 的 `map: <列表>`（逐项调用模型） | `- foreach: <列表>`，在子步骤中 `call`（结果绑定为 `as: result`） |
| View 的 `<as>_errors` 隐式名字 | 显式的 `errors_as: <名字>` |
| 执行 Plugin 的 `do` 只能是引擎参数 | `do` 是步骤列表，可以在 `call` 前后用 `let` 准备和整理数据。映射形式只是 `[{call: …}]` 的简写 |
| 各类 Plugin 的默认输出不同 | 统一为最后一个步骤的结果 |

---

## 6. 门控 Plugin（发）

```yaml
- name: gate_in
  kind: gate_in
  operations:
    add:
      input:
        messages: list                 # 必填
        user_id: str?                  # 可选：缺省为 null
        k: {type: int, default: 20}    # 带默认值
    consolidate:
      input: {batch_size: {type: int, default: 8}}
      schedule: {every: 3600, input: {}}     # 【新增】定时操作
```

- 参数类型：`str int float bool list dict any`。后缀 `?` 表示可选。也可以写成 `{type, default, optional}`。
- 【变更】引擎会严格检查参数类型，**不做**隐式转换（v0.3 的实现会把字符串包装成列表，本版取消）。
- 每次调用发出一条消息：`plugin` 为门控（发）的名字，`rule` 为操作名，`content` 为 `{"op": <操作名>, "input": {<补全默认值后的参数>}}`，`inputs` 为空。
- 【新增】`schedule: {every: <秒>, input: {…}}`：执行引擎的 `tick()` 被调用时，到期的定时操作会自动发起，每次都有新的 `op_id`。这回答了 v0.3 开放问题 3。不由上层调用的流程还可以写成后续分支（§11.6）。

---

## 7. View Plugin

### 7.1 字段

```yaml
- name: memory
  kind: view
  structure: graph                # list | graph
  node:                           # 数据字段及类型
    kind: str
    text: str
    embedding: vector
    tags: list?
  edges: [{type: semantic}, {type: mentions}]   # 仅 graph
  storage:
    nodes:  {backend: sqlite, path: memory.db}  # sqlite | memory；path 相对于数据目录
    vector: {backend: flat, field: embedding}   # flat | sqlite-vec（同一个适配器：精确余弦检索）
    text:   {backend: fts5, fields: [text]}     # BM25；也可以写 field: text
  rules: [...]
```

- **Node 字段类型**：`str int float bool vector list dict any datetime`，后缀 `?` 表示可选。存入时**只保留声明过的字段**，其他键被丢弃。所有 `vector` 类型的字段都会建立向量索引；提取结果默认不带向量（需要时用 `with_vectors: true`）。
- **存储私有**：每个 View 只能访问自己的 `storage`。其他 Plugin 需要它的数据，只能发消息让它提取。
- 【新增】图的边带有**类型**和**权重**（0 到 1），以及可选的 `data`。`link` 只接受 `edges` 中声明过的类型。

### 7.2 Node 元信息

除了声明的数据字段，引擎还为每个 Node 维护以下字段（它们是保留字，不能在 `node` 中声明）：

| 字段 | 说明 |
|---|---|
| `node_id` | 唯一标识 |
| `created_seq` / `updated_seq` | 创建 / 最后修改这个 Node 的消息 `seq` |
| `op_id` | 创建它的操作 |
| `version` | 版本号，每次修改加一 |
| `created_at` / `updated_at` | 时间 |

提取结果中还可能带有 `score`（检索得分）和 `edge`（图遍历时经过的边）。

### 7.3 确定性 **【新增】**

- `node_id` = `<触发消息 seq>.<本次处理中的序号>`，例如 `"27.3"`。这个 id 很短，适合放进 prompt 让 LLM 引用。
- `created_at` / `updated_at` 取自触发消息的 `ts`。
- 因此，清空一个 View 后重放队列，得到的 Node（包括 id）与原来完全相同，其他消息中保存的 node_id 仍然有效。

### 7.4 动词参考

参数的写法有两种：可以写成动词的值，也可以写成同一步骤中的兄弟键，两者等价。例如 `{insert_new: <列表>, key: hash}` 中，`key` 是兄弟键。

**`where` 条件**（用于 `filter`、`count`、检索的 `where`、`update` 的 `where` 等）：

- `{字段: 值}`：相等。
- `{字段: [值…]}`：属于其中之一。
- `{字段: {eq|ne|gt|gte|lt|lte|in|nin|contains|icontains|exists: …}}`：比较运算。
- `{and: […]}`、`{or: […]}`、`{not: {…}}`：组合。
- 元信息字段（`node_id`、`created_at` …）也可以出现在条件中。
- `where` 本身是值，可以由表达式生成。例如可选过滤条件：`where: "=merge(if(${s}, {session_id: ${s}}, {}))"`。

**存入类**

| 动词 | 参数 | 结果 |
|---|---|---|
| `insert` | 一个对象或对象列表；不是对象的值会存入第一个 `str` 字段 | 新 Node（传入一个对象时返回一个 Node） |
| `update` | 修改说明（或说明的列表）：`id`/`ids`/`where` 选出要修改的 Node，然后是修改操作：`set`、`inc`、`append`（列表字段追加元素，字符串字段换行追加）、`prepend`、`remove`（从列表中删除）、`replace: {字段: {old, new, unique}}`、`insert_line: {字段: {line, text}}`、`only_if: <where>`（前置条件）。也可以传入带 `node_id` 的对象列表。动词参数：`errors_as`、`strict` | 修改后的 Node。失败的修改（找不到 Node、`old` 不存在或出现多次、前置条件不满足、行号越界）收集为 `[{node_id, error}]`，绑定到 `errors_as`；`strict: true` 时规则直接失败 |
| `upsert` | 对象或列表；`key`（字段或字段列表）和/或 `similar`；匹配到已有 Node 时：`keep`（不覆盖这些字段）、`union`（列表字段取并集）、`inc`（计数字段累加） | 更新后的或新插入的 Node |
| `insert_new` | 对象或列表；`key` 和/或 `similar`；`on_existing`（对匹配到的已有 Node 执行的修改说明，例如 `{inc: {times_derived: 1}}`）；`existing_as` | 只返回新插入的 Node。匹配到的已有 Node 绑定到 `existing_as`，每个都带有 `matched_by`（触发匹配的那一项） |
| `delete` | id、id 列表、Node 列表，或 `{where}` | 被删除的 Node |
| `link` | `{from, to, type, weight, data, bidirectional}` 或它的列表；`from`/`to` 可以是列表（两两组合），也可以是 Node | 建立的边。端点不存在的边会被跳过 |
| `unlink` | 同 `link` | 删除的边数 |

`similar: {field, min_score, same: [字段…], where}` 表示**语义匹配**：在 `same` 字段相等（以及满足 `where`）的 Node 中，找向量最近的一个；如果相似度 ≥ `min_score`，就视为同一个 Node。用 `key` 做精确匹配，用 `similar` 做语义匹配，两者组合起来就能表达去重、强化、实体消解（§11.2）。

**提取类**

| 动词 | 参数 | 结果 |
|---|---|---|
| `get` | id 或 id 列表；`with_vectors` | Node（或列表） |
| `filter` | `{where, order_by, desc, limit, with_vectors}` | Node 列表 |
| `recent` | `n`，或 `{n, where, order}` | 最近 n 个 Node，按时间正序 |
| `count` | `{where}` | 整数 |
| `vector_search` | `{vector, k, field, where, exclude, min_score}` | 带 `score`（余弦相似度）的 Node |
| `text_search` | `{query, k, where, min_score}` | 带 `score`（BM25）的 Node |
| `neighbors` | `{ids, types, direction: out\|in\|both, depth, min_weight, where, limit}` | 带 `edge: {type, weight, from, depth}` 的 Node |
| `spread` **【新增】** | `{seeds（id 或带 score 的 Node）, types: {类型: 倍率}, decay, depth, min_score, k, where, include_seeds}` | **扩散激活**：分数从种子出发，沿边按 `父分数 × 边权重 × 类型倍率 × decay` 传播，结果带 `score` |

### 7.5 处理顺序与事务

- View 按指针顺序**一条一条**处理消息。
- 处理一条消息时，被它触发的所有规则的存储修改，与"已处理到的 `seq`"（指针）在**同一个事务**中提交。
- 每条规则用一个保存点（SAVEPOINT）隔离：一条规则失败只回滚它自己，并发出 `#error`，同一条消息触发的其他规则不受影响。

---

## 8. 执行 Plugin

### 8.1 字段

```yaml
- name: extractor
  kind: exec
  engine: llm                     # llm | embedding | rrf | rerank | transform
  config: {model: gpt-5-mini, temperature: 0, provider: openai, base_url: …, api_key_env: …}
  rules:
    - name: extract
      needs: [{from: session.window, as: ctx}, {from: facts.similar, as: sim}]
      retry: 2
      do:
        - {let: "=lines(${ctx.recent}, '{role}: {content}')", as: transcript}
        - call:
            system: prompts/extract_system.md
            prompt: prompts/extract_user.md          # 可以引用 ${transcript}、${sim.items}
            output_schema: {facts: [{text: str, "tags?": [str]}]}
      output: {facts: "${result.facts}"}
```

### 8.2 处理顺序

执行 Plugin 没有状态，引擎可以**并发**执行它的多次触发（`Engine(workers=N)`），每次完成后追加一条输出消息。同一个 `op_id` 内的先后顺序由 `needs` 的依赖关系保证。

每次重试都从规则的原始输入重新执行全部步骤。

### 8.3 引擎与 `call` 参数

| `engine` | `call` 参数 | 结果 |
|---|---|---|
| `llm` | `prompt`（必填）、`system`、`output_schema`、`json`（默认 `true`；为 `false` 时返回纯文本）、`config`（覆盖 Plugin 级配置） | 解析后的 JSON；`json: false` 时为 `{text}` |
| `embedding` | `texts`（字符串或列表）、`join`、`sep` | 一个向量，或向量列表 |
| `rrf` | `lists`、`k`（默认 60）、`key`（默认 `node_id`）、`weights`、`limit`；或 `mode: weighted`（按各项 `score` 加权求和）；或 `mode: formula`（见下） | 融合后的列表，每项带 `score` 和 `ranks` |
| `rerank` | `query`、`candidates`、`field`、`top_k`、`min_score` | 带 `rerank_score` 的列表，降序 |
| `transform` | `value` | 不调用任何模型，直接返回 `value`。也可以没有 `do`，只用 `output` 做计算 |

**prompt 的渲染。** `prompt` 和 `system` 都是模板，可以引用当前上下文中的所有名字，包括 `let` 绑定的变量和 `foreach` 的当前项。`output_schema` 和 `formula` 不会被预先求值。

**`output_schema` 的紧凑写法。**

- 对象写成 `{键: 类型}`，数组写成 `[元素类型]`。
- 类型：`str int float bool list dict any`，枚举写成 `"enum(a,b,c)"`。
- 可选键写成 `"键?"`，可选值写成 `"str?"`。

模型输出不符合 schema 时视为失败，按 `retry` 重试。

**`rrf` 的 `formula` 模式**用于逐项计算融合分数：

```yaml
call:
  mode: formula
  lists: {sem: "${s.items}", bm25: "${k.items}", boost: "${b.items}"}
  candidates: sem                  # 候选集来自哪个列表（默认取所有列表的并集）
  min: {sem: 0.1}                  # 各列表分数的下限
  formula: "(${score.sem} + sigmoid(${score.bm25}, 5, 0.7) + ${score.boost}) / (1 + if(${any.bm25}, 1, 0))"
  limit: 10
```

在 `formula` 里：
- `${score.<列表>}` 是这一项在该列表中的最高分（不在列表中时为 0）；
- `${any.<列表>}` 表示该列表是否非空；
- `${item}` 是合并后的这一项；
- 规则上下文中的其他名字也都可以用。

### 8.4 模型提供者

提供者属于执行引擎，与声明无关；同一份 YAML 可以换用不同的模型运行。按以下优先级选择：

1. `Engine(llm=…, embedding=…)` 强制指定；
2. YAML 中的 `config.provider`；
3. 环境变量 `GENMEM_LLM` / `GENMEM_EMBEDDING`；
4. 默认值。

| 提供者 | 说明 |
|---|---|
| `mock` LLM（默认） | 离线、确定性：按 `output_schema` 用输入消息中的句子合成合法 JSON，可选字段省略。模型能看到的输入是：所在 `foreach` 的当前项，加上规则的输入消息 |
| `anthropic`、`openai` LLM | `openai` 指 OpenAI 兼容接口，如 DeepSeek |
| `hash` embedding（默认） | 离线、确定性 |
| `openai` embedding | OpenAI 兼容接口 |
| `lexical` rerank | 基于词面重叠 |

---

## 9. 门控 Plugin（收）

### 9.1 字段

```yaml
- name: gate_out
  kind: gate_out
  rules:
    - name: add                          # 默认返回同名操作的结果
      needs: [{from: history.record_add, as: h}]
      output: {results: "${h.results}"}
    - name: add_failed
      returns_for: add                   # 为另一个操作返回结果
      needs: [{from: extractor.extract#error, as: err}]
      output: {error: "${err.message}"}
    - name: reflect
      needs: [{from: reflector.step, as: s}]
      when: ${s.done}                    # 有界循环：只在最后一轮返回
      timeout: 120
```

### 9.2 返回机制

- 上层调用操作后，执行引擎等待门控（收）中返回这个操作结果的规则，在同一个 `op_id` 上触发。
- **【新增】一条门控（收）规则只回应它自己的操作**（`returns_for`，默认取规则名）。属于其他操作的 `op_id` 不会触发它。这样多个操作可以共用同一条加工链的末端消息。
- 第一个触发的规则的输出就是返回值。它同样会作为一条消息记入队列（`plugin` 为门控收的名字，`rule` 为规则名）。
- 门控（收）的规则也可以带 `when` 和 `else`。

### 9.3 订阅失败消息

门控（收）的规则可以订阅 `<plugin>.<rule>#error`，把失败作为返回值交给上层（见 §9.1 中的 `add_failed`）。

### 9.4 超时与停滞

| 情况 | 结果 |
|---|---|
| 超过 `timeout`（取该操作所有返回规则中最大的 `timeout`，默认 300 秒） | 返回超时错误。已经发出的消息不会撤回，后续加工照常进行 |
| 【新增】停滞：没有任何规则能够触发，也没有正在执行的任务，但操作还没有返回 | 立即返回停滞错误，并列出该 `op_id` 下仍在等待的格子 |
| 【新增】出现了没有任何规则订阅的 `#error` 消息 | 立即返回这个错误 |

默认情况下，调用在拿到返回值之后，还会继续推进队列，直到所有后续分支完成，再返回给调用方（`wait_all=True`）。

---

## 10. 执行引擎

### 10.1 组成

| 组件 | 职责 |
|---|---|
| 加载器 | 读取 YAML（保护 `${…}`），加载 prompt 文件，把 `do` 规范化为步骤列表 |
| 校验器 | 静态检查，见 §10.3 |
| 消息队列 | 追加消息、分配 `seq`、按 `seq` 读取；维护 `(plugin, rule, op_id, inputs)` 去重索引 |
| 路由表 | 由所有规则的 `needs` 生成（含多来源）：`(plugin, rule)` → 订阅它的格子 |
| 调度器 | 推进各 Plugin 的指针，维护等待表，触发规则，收集并发执行的结果 |
| 步骤执行器 | `let`、`foreach`、`when`/`else`；View 动作；执行引擎的 `call` |
| 存储适配器 | SQLite 节点和边、FTS5、精确余弦检索 |
| 上层接口 | `call`、`submit`/`wait`、`tick`、`trace`、`lineage`、`rebuild_view`、`stats` |

### 10.2 主循环

```
loop:
  收集已完成的并发执行，为每个结果追加输出消息（或 #error）
  for plugin in plugins:
    while plugin.指针 < 队列末尾:
      msg = 队列[plugin.指针 + 1]
      for (rule, 格子) in 路由表[(msg.plugin, msg.rule)] 中属于 plugin 的项:
        把 msg 放入 rule.等待表[msg.op_id][格子]
        while 这一行的所有格子都非空:
          inputs = 各格子取出最前面的一条
          if 已存在由 (plugin, rule, op_id, inputs) 产生的消息: 复用（View 仍然执行步骤，以重建存储）; continue
          if rule.when 不成立: 有 else 就发出 else; continue
          执行步骤 → 求值 output → 追加消息（失败则追加 #error）
      plugin.指针 += 1          # View：与存储修改在同一个事务里提交
```

### 10.3 静态检查

加载时根据所有规则生成"消息流向图"，并检查以下内容：

| 检查 | 级别 |
|---|---|
| `needs` 中引用的消息（包括多来源中的每一个、`#error`）都存在 | 错误 |
| 门控（发）的每个操作，都能沿流向图到达一条为它返回结果的门控（收）规则 | 错误 |
| 每个 `${…}` 的根名字都有定义：输入别名、`$` 字段、步骤绑定的名字、`foreach` 的当前项和 `index`、`formula` 中的 `score`/`any`/`item` | 错误 |
| 每个步骤恰好有一个本类型可用的动词；llm 的 `call` 有 `prompt`；`=` 表达式和 `when` 能被解析；函数在白名单内 | 错误 |
| Plugin 类型和引擎合法；Node 字段类型合法，且没有使用保留名；`edges` 只出现在 graph 结构中 | 错误 |
| 某条规则的输出没有任何规则需要（后续分支的末端通常属于这种情况） | 警告 |
| 流向图中有环。有界循环必须由 `when` 保证终止 | 警告 |
| 不带 `=` 的值看起来像表达式 | 警告 |

### 10.4 一致性、重放与恢复

- **View 可以重建**：`rebuild_view(name)` 清空这个 View，把指针归零，然后重放整个队列。重放期间**不追加任何消息**，已有的输出消息直接复用。因为 Node id 和时间都是确定性的（§7.3），重建结果与原来完全一致。
- **重放时不重复调用模型**：执行 Plugin 和门控（收）重启后从头扫描队列，已存在由相同 `inputs` 产生的消息时直接复用，不再执行，也不再追加。
- **崩溃恢复**：View 把指针保存在自己的存储中，和数据修改一起提交。重启后：
  - 按队列中 `[1, 指针]` 范围的消息重新模拟一遍"填格子、取格子"的过程，重建等待表（不执行任何步骤）；
  - 从指针位置继续处理。
  如果崩溃发生在"已追加输出消息、但还没提交存储"的时刻，重启后这条规则会重新执行（存储修改已被回滚），输出消息则复用已有的那条。
- **可观测**：`trace(op_id)` 返回本次操作的全部消息；`lineage(seq)` 返回一条消息的全部祖先；`stats` 返回每条规则的触发、跳过、复用、失败次数和耗时。这是日后 profiling 的基础。

---

## 11. 常用模式 **【新增：生成记忆系统时可以直接组合使用】**

下面每个模式都在 `systems/` 中的某个系统里实际用到过，括号中注明出处。

### 11.1 混合检索与融合（Mem0 search、Hindsight recall、Honcho search）

把查询嵌入后，同一个 View 的多条规则并行地做各路检索，例如：

```
embed_query ─┬─► view.semantic（vector_search）  ─┐
gate_in ─────┼─► view.keyword（text_search）     ─┼─► fuser（rrf 或 formula）─► reranker ─► gate_out
             └─► view.graph（spread）            ─┘
```

需要自定义打分公式时，用 `rrf` 的 `mode: formula`。

### 11.2 去重、强化、实体消解（Mem0、Honcho、Hindsight）

- 精确去重：`insert_new` 配合 `key: [hash, scope]`。
- 语义去重并强化已有记录：`insert_new` 配合 `similar: {min_score, same}`，再加 `on_existing: {inc: {times_derived: 1}}`。
- 实体消解：`upsert` 配合 `key: [kind, name]` 和 `similar`，再加 `union`（合并链接的 id）、`inc`（提及次数）、`keep`（保留首次的字段）。

### 11.3 先在执行 Plugin 中算向量，再交给 View 存入或检索

View 不能调用模型。需要向量的存入或检索，都先经过一个 embedding 执行 Plugin，把向量放进消息，再交给 View。多个向量与列表的对齐方式：

```yaml
records: "=set(${ex.items}, embedding=${result}, hash=md5(${ex.items[*].text}))"
```

### 11.4 逐项调用模型（Hindsight 每个分块抽取一次、Mem0 每条记忆抽实体、Honcho 每个 peer 运行一次 deriver）

```yaml
do:
  - foreach: ${b.chunks}
    item: chunk
    as: result
    do:
      - {let: "=if(${b.mission}, 'MISSION: ' + ${b.mission}, '')", as: mission_section}
      - call: {prompt: prompts/extract.md, output_schema: {...}}
output: {facts: "=explode(set(${b.chunks}, facts=${result[*].facts}), 'facts', as='fact')"}
```

### 11.5 有界循环：智能体工具循环（Letta、Hindsight reflect、Honcho dialectic）

1. **状态在消息中传递**：每一轮的输出都是 `merge(${s}, …)`，带着累计的证据、轮次、`max_iterations` 等。
2. **入口用多来源**：`from: [<起始规则>, <上一轮>]`。
3. **出口用 `when`**：继续的条件写在下一轮入口规则的 `when` 上，结束的条件写在门控（收）规则的 `when` 上。到最后一轮时，用输出表达式强制 `done = true`。
4. **工具由 View 执行**：每个 View 用"按工具名分派"的步骤（同一个 `as`，各自带 `when`）执行属于自己存储的工具。失败的修改通过 `errors_as` 收集起来，作为工具结果交还给模型。
5. **最后用 `transform` 做分流**：两条 `needs` 相同的规则（`next` / `finish`），`when` 条件互斥。

### 11.6 后续分支与阈值触发（Hindsight 写入后自动整合、Honcho dream、Letta sleep-time、摘要）

门控（收）在主链上返回之后，同一 `op_id` 上的其他分支继续执行。触发条件写在分支入口规则的 `when` 中，例如：

```yaml
when: mod(${f.turn}, 5) == 0                        # 每 5 轮一次
when: ${c.explicit_count} - ${c.last_dream_count} >= 50   # 达到阈值
```

同一条分支如果也要能被显式调用，就在它的入口用多来源，例如 `from: [gate_in.dream, collections.bump]`。

### 11.7 分批处理到完成（Hindsight consolidation）

把处理的末端规则加入入口规则的多来源，入口用 `when: coalesce(${t.remaining}, 1) > 0` 控制是否继续。门控（收）规则用 `when: ${a.remaining} == 0`，只在全部处理完时返回。

### 11.8 可选分支用 `when` + `else` 保持流程畅通

一个可能不执行的规则，如果下游一定要等它，就写上 `else`，让它在不执行时也发出一条内容为空的消息，例如 `else: {items: []}`。这样下游的格子总能填满，操作不会停滞。

---

## 12. 示例：Mem0 的 add 和 search

v0.3 §10 的示例按本版改写后见 [`systems/spec_example/mem0_spec.yaml`](systems/spec_example/mem0_spec.yaml)。与 v0.3 相比只有三处不同：

1. `embed_facts` 的 `output` 写成 `facts: "=zip(...)"`。
2. `embed_facts` 增加了 `else: {facts: []}`，解决了 v0.3 §10.4 提出的"`when` 不成立时流程中断"的问题。
3. `extractor.extract` 增加了 `output_schema`。

完整的 Mem0、Hindsight、Honcho、Letta 声明见 `systems/`。各系统与原实现的逐项对应，见 [`systems/README.md`](systems/README.md)。

---

## 13. 与 v0.3 的差异汇总

| # | 内容 | 类型 | 章节 |
|---|---|---|---|
| 1 | 所有规则的 `do` 都是步骤列表；通用动词 `let`、`foreach`；步骤级 `when`/`else`；名字预绑定为 `null` | 新增 / 统一 | §5 |
| 2 | 执行 Plugin 用 `call` 动词调用引擎；映射形式的 `do` 是 `[{call: …}]` 的简写 | 变更 | §5.2, §8.3 |
| 3 | 取消 llm 的 `vars`/`map`，分别改用 `let` 和 `foreach` | 变更 | §5.3 |
| 4 | 只有以 `=` 开头的值才是表达式（`when` 和 `formula` 除外）；静态检查会对疑似漏写 `=` 的值给出警告 | 变更 | §4.4 |
| 5 | 补全路径语法（`[*]`、负下标、`$` 字段，`$now` 取消息时间）、表达式语法、内置函数表；逐项模板改用 `{字段}` | 新增 | §4.4 |
| 6 | `needs` 支持多来源 | 新增 | §4.2 |
| 7 | 规则级 `else`；省略 `output` 时输出最后一个步骤的结果 | 新增 | §4.1, §4.5 |
| 8 | 所有类型的规则都会发出 `#error`，包括 View 和门控收 | 变更 | §2.3 |
| 9 | 门控（收）规则只回应自己的操作；停滞检测；未被订阅的错误立即返回给调用方 | 新增 | §9 |
| 10 | 定时操作 `schedule` | 新增 | §6 |
| 11 | 输入严格按类型检查，不做隐式转换 | 变更 | §6 |
| 12 | Node 字段的类型系统；只保存声明过的字段；保留字段名 | 新增 | §7.1–7.2 |
| 13 | Node id 和时间戳都是确定性的 | 新增 | §7.3 |
| 14 | 完整的 View 动词参考：`update` 的各种修改操作、`errors_as`、`upsert`/`insert_new` 的 `similar`/`union`/`inc`/`keep`/`on_existing`/`existing_as`，带权重和类型的边，`spread` 扩散激活，`count` | 新增 | §7.4 |
| 15 | 每条规则用保存点隔离，失败时只回滚自己 | 新增 | §7.5 |
| 16 | 各引擎的 `call` 参数；`output_schema` 的紧凑写法；`json: false`；`rrf` 的 `weighted` 和 `formula` 模式；`transform` 引擎；模型提供者 | 新增 | §8 |
| 17 | 重建 View 时不追加任何消息；恢复时重建等待表；`trace`/`lineage`/`stats` | 新增 | §10.4 |
| 18 | 常用模式 | 新增 | §11 |

**v0.3 开放问题的结论：**

| 开放问题 | 结论 |
|---|---|
| 1 表达式能力 | §4.4 和 §5：用一种小型、无副作用的表达式语言，加上通用步骤，覆盖了四个参考系统 |
| 2 `when` 不成立时的行为 | §4.1 和 §11.8：默认不发消息，用 `else` 显式发出；流程卡住时由停滞检测立即报告 |
| 3 没有上层调用的流程 | §6 定时操作，以及 §11.6 后续分支 |
| 4 Graph View 的动作集 | `link`、`unlink`、`neighbors`、`spread`、带权重和类型的边，以及用 `similar` 做实体消解（§7.4） |
| 5 跨操作汇合 | 四个参考系统都不需要，暂不支持 |
| 6 修改 YAML 后的重建 | 第一版：`rebuild_view` 全量重放某个 View（§10.4）。部分重放留作开放问题 |
| 7 存储后端 | 第一版：SQLite、FTS5、精确余弦检索（§7.1） |

---

## 14. 开放问题

1. **增量重建**：修改某条规则后，只重放受影响的 View 和规则。要做到这一点，需要给规则加版本号，并决定旧输出消息何时失效。
2. **近似向量索引**：数据量大时，用 HNSW 或 pgvector 代替精确检索。§7.3 的确定性要求相同的输入得到相同的结果，这对近似索引是一个约束。
3. **逐项并发**：`foreach` 中的 `call` 目前在一次触发内顺序执行。可以考虑声明 `parallel: n`，但结果顺序必须保持确定。
4. **原生工具调用**：智能体循环目前使用 JSON 协议的工具调用（§11.5）。是否提供 `llm` 的 `tools` 参数，把 View 的规则自动描述成工具。
5. **跨操作汇合**：例如"把同一会话的多次 add 合并成一批再处理"（Honcho 的 token 批处理）。这需要一种按键汇合多个 `op_id` 的规则，以及汇合后新的 `op_id` 怎么分配。
6. **Profiling**：基于 `inputs` 链和 `stats` 输出逐规则的成本画像（token、延迟、存储读写），并与原系统手工插桩得到的结论对比。
