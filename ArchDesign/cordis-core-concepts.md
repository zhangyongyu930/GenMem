# DeepSeek Harness (`dsh`) 核心架构理念总结

本文聚焦 `deepseek-harness`（基于 Cordis 微内核框架）最核心的四大设计支柱：**Event 机制**、**`ctx` 挂载服务机制**、**路由机制**，以及**插件声明依赖机制**。理解这四者，即可掌握整个插件生态“低耦合、可热插拔、声明式编排”的底层逻辑。

---

## 一、`ctx` 挂载服务机制（1 对 1 能力契约）

在 `dsh` 中，插件之间**禁止直接 `import` 彼此的实现类**，所有跨插件的能力调用都通过上下文对象 `ctx` 上的稳定插槽（如 `ctx.tools`、`ctx.fs`、`ctx.llm`、`ctx.systemPrompt`、`ctx.agents`）完成。

### 1. 实现原理
- **代理容器（`Context` & `ReflectService`）**：`ctx` 本质上是一个由 `ReflectService` 驱动的 `Proxy` 对象（见 `vendor/cordis/src/context.ts`）。插件访问 `ctx.<key>` 时，由 `ReflectService` 负责解析并返回对应的服务实例。
- **服务注册（`Service` 基类）**：核心能力提供方继承 `Service`（`vendor/cordis/src/service.ts`），在其 `constructor(ctx, name)` 中调用 `ctx.reflect.provide(name, self, this[Service.check])`，将自身挂载到上下文上，并绑定 `Tracker` 用于链路追踪。

### 2. 核心特征
- **面向接口而非实现**：例如 `packages/fs/tool-fs` 只调用 `ctx.fs.writeText()`，它完全不关心底层提供 `ctx.fs` 的究竟是 `LocalFileSystem` 还是带沙箱的 `SandboxedFileSystem`（`packages/fs/fs-sandbox`）。
- **1 对 1 确定性调用**：`ctx.<service>` 强调“谁能提供这项能力”。调用方明确期待一个确定的返回值或副作用（如 `ctx.tools.execute()`、`ctx.llm.stream()`）。

---

## 二、Event 机制（1 对多观察与拦截）

如果说 `Service` 解决了“谁来干活”，那么 `EventsService`（`vendor/cordis/src/events.ts`）解决的就是**“在干活前后，如何允许未知数量的第三方插件围观、审批、修改或短路”**。

### 1. 订阅与自动清理
- 插件通过 `ctx.on(eventName, callback)` 将监听器写入内部的 `_hooks[eventName]` 数组（记录 `{ ctx, callback, removed }`）。
- 所有注册都会自动包裹在 `ctx.fiber.effect()` 中：一旦该插件被卸载或重载，其挂载的所有事件监听器会自动移除，彻底杜绝幽灵回调。

### 2. 五种分发模式
| 模式 | 是否 `await` | 执行顺序与语义 | 典型场景 |
| :--- | :--- | :--- | :--- |
| `emit` | 否 | 按注册顺序同步广播通知，不关心返回值 | `tools/result`、`agent/disposed` |
| `waterfall` | 否/链式 | **洋葱/环绕中间件**：签名 `(...args, next)`，调用 `next()` 进入下游，不调用则短路 | `tools/pre-execute`、`tools/execute`、`tools/post-execute`、`llm/stream`、`system-prompt/assemble` |
| `serial` | 是 | 按注册顺序依次 `await` 执行所有监听器 | `agent/created` |
| `parallel` | 是 | 并发 `Promise.all` 执行所有监听器 | 并行扇出通知 |
| `bail` | 否 | 依次执行，遇到首个非 `undefined` 返回值即短路返回 | 单一决策抢占 |

### 3. `Service` 与 `Event` 的协作边界
以一次工具调用为例，`ToolsService`（`packages/core/tools/src/pipeline.ts`）通过 `ToolExecutionPipeline` 将两者结合：
1. 调用方发起 **1 对 1** `Service` 调用：`ctx.tools.execute(...)`。
2. 管线内部触发 **1 对多** `waterfall`：`tools/pre-execute`（鉴权、参数改写或短路拦截）。
3. 执行守卫与内核：`serviceAsk`（`ctx.get('approval')`）-> `tools.checkGuards()` -> `tools/execute` waterfall -> `tool.execute()`。
4. 管线收尾：触发 `tools/post-execute` waterfall -> 广播 `tools/result` `emit` 通知。

---

## 三、路由机制（配置、上下文与执行的三层分发）

在 `dsh` 中，“路由”并不是单一的 HTTP URL 路由，而是贯穿**启动装配、上下文解析、运行时调度**三个层面的分发机制：

### 1. 上下文与服务解析路由（`Context` 层）
`Context` 形成一棵树状作用域，插件通过派生、隔离与拦截来控制服务和配置的可见性：
- **`ctx.extend()`**：派生子上下文，向下传递父级服务的同时允许附加局部属性。
- **`ctx.isolate(name, label)`**：在子树中建立服务隔离边界，使特定分支拥有独立的服务实例，不与外部串扰。
- **`ctx.intercept(name, config)`**：对特定子树内的服务调用或配置读取进行局部拦截与覆写。

### 2. 启动配置与 Profile 路由（`Loader` & `Include` 层）
不同的运行形态（`web`、`headless`、`sdk`、`sdk-minimal`、`acp`）决定哪些插件被激活：
- **入口路由**：`apps/cli/src/bin.ts`（`runCli`）读取启动参数并交由 `packages/boot/app-boot` 校验 `required` 入口。
- **补丁叠加路由**：`Loader`（`vendor/loader/`）通过 `applyEntryPatches` 依次合并 `dsh-base` -> 模式 bundle（`packages/bundle/base/cordis.patch.yml`）-> profile 补丁（如 `packages/bundle/headless/cordis.patch.yml`）-> `--patch`。
- **条件求值**：`@deepseek-ai/cordis-plugin-include` 解析 YAML 中的 `!!js` 表达式；`Loader` 在声明的注入激活后插值 `config`，并在每次挂载决策时求值 `disabled` 字段，动态决定插件是否挂载。

### 3. 运行时消息与指令路由（`agent-loop` 双队列层）
用户的输入与系统的纠偏指令并非直接硬编码调用，而是通过 `ReactLoopInbox`（`packages/core/agent-loop/src/inbox.ts`）按语义路由到两条事件溯源队列：
- **`'next-turn'` 队列（`followup`）**：常规新对话或后续指令，路由至当前回合结束后开启新 `turn()`。
- **`'next-step'` 队列（`steer`、`inject`）**：高优先级纠偏或注入指令，直接路由到当前回合的下一个 `preStep()` / `step()` 前插入。
- 所有队列变更均作为 `agent/inbox/spliced` 事件写入 `SessionEvent`（JSONL 日志），再通过 `inboxProjectionDefinition` 纯函数 fold 出当前队列状态并调用 `wakeDriver()` 唤醒驱动器。

---

## 四、插件声明依赖机制（`inject` 与 `Fiber` 生命周期）

`dsh` 不需要手写冗长的“初始化顺序脚本”，加载顺序和热插拔安全完全由 **声明式依赖（`inject`）+ `Fiber` 状态机** 自动保证。

### 1. 如何声明依赖
- **强依赖（`static inject` / `inject` 数组）**：插件在启动前声明所需服务名。例如：
  - `SystemPrompt` 声明 `static inject = ['sessionProjections']`
  - `ToolsService` 声明 `static inject = ['systemPrompt']`
  - `SandboxedFileSystem` 声明 `static inject = ['sandboxPolicy']`
  - `tool-fs` 声明 `inject = ['tools', 'fs', 'systemPrompt', 'workingDirectory']`
- **条件/可选依赖（`ctx.inject(deps, callback)`）**：在插件内部按需探测可选能力。例如 `packages/fs/tool-fs` 通过 `ctx.inject(['attachments'], ...)` 在 `attachments` 服务存在时才注册 `read_image` 工具；缺失时不影响主插件运行。

### 2. `Fiber` 如何保障加载与卸载顺序
每个插件实例在 Cordis 中都对应一个 `Fiber` 节点（`vendor/cordis/src/fiber.ts`），经历 `PENDING -> LOADING -> ACTIVE -> UNLOADING -> DISPOSED`（或 `FAILED`）状态流转：
- **依赖就绪才激活**：`Fiber` 通过 `_store` 追踪 `inject` 中的每个服务；只要任意依赖未就绪，插件就保持在 `PENDING` 等待，直到上游调用 `provide()` 触发 `_refresh()` / `_reload()`。
- **逆序级联卸载（`_unload()`）**：当上游服务（如 `fs-sandbox`）准备卸载或替换时，`Fiber._unload()` 会**先等待所有依赖它的下游 `dependents`（如 `tool-fs`）完成卸载**，再执行自身的 `_disposables` 清理资源。
- **可逆副作用（`ctx.effect()`）**：所有工具注册、提示词片段、事件监听器都登记在 `ctx.effect()` 中，确保插件停用时 100% 干净回收，实现真正安全的运行时热插拔。

---

## 五、总结：四大机制如何协同运转

1. **插件声明依赖（`inject` + `Fiber`）** 决定“**何时生、何时死、按什么拓扑序装卸**”。
2. **路由机制（`Loader` / `Context` / `Inbox`）** 决定“**加载哪套插件、作用域如何隔离、消息往哪条队列走**”。
3. **`ctx` 挂载服务（`Service`）** 提供“**1 对 1 的确定性能力插槽**”。
4. **Event 机制（`EventsService`）** 提供“**1 对多的无侵入式观察与洋葱拦截**”。
