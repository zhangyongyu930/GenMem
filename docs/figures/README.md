# 四个参考系统的流程图

每个系统各有三张图（都同时提供 `.svg` 矢量版和 `.png`）：

| 图 | 内容 | 怎么得到的 |
|---|---|---|
| `<系统>_original` | **原系统自身的流程**：接口 → 代码步骤 → LLM 调用 / 嵌入检索 → 存储。节点中注明了源码位置和关键参数 | 根据阅读 `3rdMem/` 源码的结果手写（数据在 [`originals.py`](originals.py)） |
| `<系统>_plugins` | **GenMem 形式：消息队列 + Plugin**。中间是只追加的消息队列；上方是门控（发）和执行 Plugin，下方是 View 和门控（收）。每个 Plugin 框中列出它的规则，以及每条规则订阅哪些消息（`←` 后为来源，`|` 为多来源） | 从 `systems/<系统>/<系统>.yaml` **自动生成** |
| `<系统>_flow` | **GenMem 形式：各操作的消息流**。每个方框是一条规则，每条箭头是一条经由队列传递的消息（`plugin.rule`）。紫色虚线是有界循环，红色虚线表示订阅了 `#error`。若一条规则同时也是另一个操作的入口，就画到这里为止，并标注"后续流程同 X 操作" | 从 YAML **自动生成** |

`_plugins` 和 `_flow` 两种图都由声明直接生成，所以它们与可以运行的系统始终一致。

重新生成全部图：

```bash
.venv/bin/python docs/figures/make_figures.py          # 或者只生成某几个系统：… make_figures.py mem0 letta
```

生成只依赖 Pillow 和系统字体（默认是 Hiragino Sans GB，可以用环境变量 `GENMEM_FIG_FONT` 换成别的字体）。布局和绘制代码在 [`draw.py`](draw.py)：分层（Sugiyama 式）布局，同时导出 SVG 和 PNG。

---

## Mem0 2.2.1

**原系统流程**
![Mem0 原系统流程](mem0_original.png)

**消息队列 + Plugin**
![Mem0 Plugin](mem0_plugins.png)

**各操作的消息流**
![Mem0 消息流](mem0_flow.png)

## Hindsight 1.3.1

**原系统流程**
![Hindsight 原系统流程](hindsight_original.png)

**消息队列 + Plugin**
![Hindsight Plugin](hindsight_plugins.png)

**各操作的消息流**
![Hindsight 消息流](hindsight_flow.png)

## Honcho 3.8.0

**原系统流程**
![Honcho 原系统流程](honcho_original.png)

**消息队列 + Plugin**
![Honcho Plugin](honcho_plugins.png)

**各操作的消息流**
![Honcho 消息流](honcho_flow.png)

## Letta 0.16.8

**原系统流程**
![Letta 原系统流程](letta_original.png)

**消息队列 + Plugin**
![Letta Plugin](letta_plugins.png)

**各操作的消息流**
![Letta 消息流](letta_flow.png)
