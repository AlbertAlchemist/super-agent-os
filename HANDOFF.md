# Agent OS · 交接文档

**读这一份就够开始干活了。** 三个文件的分工：

| 文件 | 什么时候看 |
|---|---|
| **HANDOFF.md**（本文件） | 第一次接手。这是什么、怎么跑、代码长在哪、动它的时候不能破坏什么 |
| `MIGRATION.md` | 只想把它在新机器上部署起来 |
| `NOTES.md` | **遇到怪现象先翻这个。** 真机上踩过的每一个坑，按阶段排 |

---

## 1. 这是什么

一个自托管的 agent 系统：用户在浏览器里和它对话，它**自己去驱动真实的软件**完成任务，
把产物作为附件交回来。

一次典型交互：

> 「用 Mermaid 画一张下单流程图，渲染成 PNG 给我。」
>
> agent：`cli_mermaid_write`（写 .mmd 源码）→ `cli_mermaid_run -i flow.mmd -o flow.png -s 2`
> （容器里真的跑 mmdc + 无头 Chromium）→ `cli_mermaid_show flow.png`（**模型自己看一眼这张图**）
> → 「图里有下单、库存检查、发货、补货四个节点」→ `cli_mermaid_deliver flow.png`
> → 聊天里出现一个可下载的 PNG。

**核心命题不是「能画图」，而是三条**：

1. 软件是真的在跑，产物是真文件。
2. 模型能看到自己的输出并自我纠正（`_show` 把渲染结果回灌给它）。
3. **接入下一个软件只需要写一个 JSON**，不改代码、不发版。

这三条决定了几乎所有设计取舍。改代码之前先确认你没有破坏其中任何一条。

设计依据是 `agent-os-spec/` 那份规格包（12 篇 spec）。本实现对规格有 10 处主动偏离，
每一处都记在 `NOTES.md` 的「主动偏离」表里，带理由。

---

## 2. 现在做到哪了

`./scripts/selfcheck.sh` → **`80 ok, 0 warnings, 0 failures`**

| 阶段 | 内容 | 状态 |
|---|---|---|
| 0 | 骨架：容器、数据库、健康检查 | ✅ A0（7 项） |
| 1 | 聊天与 agent 循环（流式） | ✅ A1（6 项） |
| 2 | CLI 适配层 + 沙箱 + ffprobe | ✅ A2（5 项 + 沙箱测试 18 项） |
| 3 | mermaid 全链路 write→run→show→deliver | ✅ A3（管道测试 30 项） |
| 4 | 附件入站路由与出站交付 | ✅ A4（附件测试 22 项） |
| 5 | 其余 6 个 CLI 工具 | ✅ A5（17 项） |
| 6 | MCP 客户端（Streamable HTTP + SSE） | ✅ A6（MCP 测试 37 项） |
| 7 | 管理后台四个画面 | ✅ A7（13 项） |
| 8 | computer use 桥（macOS 宿主） | ✅ A8（8 项） |
| **9** | **技能学习与回放** | ❌ **未做**（表和管理画面已就位，缺三个模块） |
| **10** | **演示手册 DEMO.md** | ❌ **未做** |
| 追加 | 文件管理 + 全局搜索 | ✅ A11（6 项 + 38 项） |
| 追加 | 工具策略 + 主/副模型 + 结果审查 | ✅ A12（8 项 + 33 项） |

已上架 12 个工具：`ffprobe` `mermaid` `model3d` `drawio` `qgis` `slides` `libreoffice` `n8n`
（CLI）、`deepwiki`（MCP）、`files` `critic` `subagent`（内建）、`computer`（macOS）。
外加 `objectstore` 作为「未上架」样本，演示 `env_passthrough` 与「binary 未安装」的显示。

---

## 3. 三分钟跑起来

```bash
cp .env.example .env      # 填 ANTHROPIC_API_KEY 和 ADMIN_PASSWORD
docker compose up -d      # 首次会 build；数据库迁移由 entrypoint 自动跑
./scripts/bootstrap.sh    # 下 htmx、编译 Swift（macOS）、上架全部工具 spec
./scripts/selfcheck.sh    # 必须 0 failures
```

- 聊天 <http://localhost:8080>
- 管理后台 <http://localhost:8080/admin/tools>
- 详细部署与机器相关的坑 → `MIGRATION.md`

---

## 4. 架构

### 进程拓扑

```
浏览器 http://localhost:8080
   ├── GET /            聊天页（单页，原生 JS + SSE，无构建步骤）
   └── GET /admin/*     管理页（Jinja2 服务端渲染 + HTMX）
   ▼
┌──────────────────────────────────────────────────────────┐
│ backend 容器 (Debian bookworm + Python 3.12)              │
│  FastAPI (uvicorn :8080)                                 │
│    ├─ agent loop ──► Anthropic Messages API               │
│    ├─ CLI 适配层 ──► subprocess ──► /workspaces/<tool>/<conv>/ │
│    ├─ MCP 客户端 ──► https://…/mcp                         │
│    ├─ 文件管理  ──► /data/library, /data/attachments       │
│    └─ computer use ──► host.docker.internal:8800          │
│  SQLite /data/agentos.db · 附件 /data/attachments          │
│  容器内软件：mmdc / openscad / assimp / qgis / drawio /     │
│              libreoffice / ffmpeg / n8n                   │
└──────────────────────────────────────────────────────────┘
   ▼（仅 computer use）
┌────────────────────────────────────────┐
│ 宿主 macOS                              │
│  bridge/bridge.py (:8800, 纯标准库)     │
│    └─ MCP over stdio ──► agentos-computer (Swift) │
│         └─ Accessibility API ──► App    │
└────────────────────────────────────────┘
```

**为什么桥在宿主**：macOS 的 TCC 把辅助功能/屏幕录制权限授给**持有进程的那个 App**
（你启动它的终端），Linux 容器拿不到。

### 一次请求的数据流

```
POST /api/chat {conversation_uuid, text, attachment_uuids[], enabled_tools[],
                autonomous, critic_enabled, model, secondary_model}
  1. 落库 user message；附件按「这条消息勾了哪些工具」路由（三选一，见 §7）
  2. 解析工具策略（policy.py）→ 本轮真正可用的 toolset 集合
  3. 组装 system prompt = 基础 + 工具策略 + 各 toolset 的 extra_instructions + 技能索引
  4. 流式调模型，SSE 把 text 增量推给浏览器
  5. stop_reason == "tool_use" → 串行执行全部 tool_use
     → 所有 tool_result 放进**一条** user message → 回到 4
  6. end_turn → 落库 → SSE done
```

### 技术栈（规格定死，别换）

Python 3.12 + FastAPI + uvicorn / SQLAlchemy 2.x + alembic + SQLite /
Jinja2 + HTMX + 原生 JS（**无 Node 构建步骤**）/ 官方 `anthropic` SDK / 单个 Dockerfile。

依赖只有 12 个（`requirements.txt`）。**加依赖前先想清楚**——规格的原则是依赖越少越好。

---

## 5. 代码地图

> 约 14,150 行 / 87 个文件。下面按「改动频率 × 重要性」排，不是按目录字母序。

### 5.1 最核心的四个文件

| 文件 | 行 | 职责 |
|---|---|---|
| `app/chat/loop.py` | 460 | **agent 循环**。工具执行、tool_result 聚合、循环上限、落库。§6 的硬规则都在这 |
| `app/tools/cli/toolset.py` | 418 | **spec → 6 个函数的生成器**。「接一个软件 = 写一个 JSON」就是靠它 |
| `app/tools/cli/spec.py` | 215 | `CliToolSpec` 的解析与校验。**未知字段必须报错** |
| `app/tools/cli/workspace.py` | 169 | 沙箱路径检查。逃逸防护全在这里 |

### 5.2 chat/（对话与循环）

| 文件 | 行 | 职责 |
|---|---|---|
| `provider.py` | 195 | **唯一碰 anthropic SDK 的地方**。`stream()` 流式、`complete()` 给 sub-agent、`generate_title()` |
| `loop.py` | 460 | agent 循环（见上） |
| `policy.py` | 137 | 工具策略：自主选择 / 锁定 / 限定 / 无工具四档，「指定越少执念越深」 |
| `prompt.py` | 58 | system prompt 组装。**顺序固定**，否则 prompt cache 全废 |
| `attachments.py` | 419 | 附件入站路由 + 出站交付 + 图片尺寸收敛 |
| `history.py` | 76 | 从 DB 的 `blocks` 字段重建 messages 数组 |
| `critic.py` | 214 | 结果审查的提示词、消息组装、结论解析 |
| `subagent.py` | 128 | 副模型上的嵌套 agent 循环（critic 和 subagent_run 都建在它上面） |
| `routes.py` | 303 | `/api/chat`（SSE）、`/api/conversations`、`/api/attachments` |

### 5.3 tools/（三类工具收敛到一个抽象）

| 文件 | 行 | 职责 |
|---|---|---|
| `base.py` | 104 | `ToolFunction` / `ToolSet` / `ToolResult` 三个抽象。**所有工具都实现它们** |
| `registry.py` | 104 | slug → ToolSet 的解析、20 秒 TTL 缓存、按 kind 分派 builder |
| `cli/runner.py` | 123 | 子进程执行。**从零构建环境**、stdin=DEVNULL、shell=False、输出首尾截断 |
| `cli/specs/*.json` | 9 个 | 随仓库分发的工具 spec。**加工具就是往这里加一个 JSON** |
| `mcp/client.py` | 328 | Streamable HTTP + **按字节切行的 SSE 解析** + SSRF 防护 |
| `mcp/schema.py` | 119 | 把 draft-07 收窄成模型 API 吃得下的子集 |
| `mcp/toolset.py` | 154 | 发现缓存 300 秒、失败降级 30 秒 |
| `builtin/files.py` | 238 | 文件搜索/读取/取用/交付 5 个函数 |
| `builtin/review.py` | 216 | `critic_review` 和 `subagent_run`，都跑在副模型上 |
| `computer/bridge.py` | 115 | 调宿主桥的客户端。只做拼 URL、加 token、超时、渲染失败 |
| `computer/toolset.py` | 339 | 9 个 computer_* 函数 + 快照缓存 |

### 5.4 cli_tools/（容器内的包装脚本）

**这些不是后端代码，是被 subprocess 调起来的独立程序。** shebang 规矩见 §9。

| 文件 | 行 | 职责 |
|---|---|---|
| `model3d` | 541 | OpenSCAD + assimp。**渲染前做可打印性检查**（连通性 / 2-manifold / 坐在 Z=0） |
| `qgis-map` | 624 | PyQGIS。**shebang 必须是 `/usr/bin/python3`**（见 §9） |
| `office` | 428 | LibreOffice：Markdown/HTML → docx、CSV → xlsx |
| `deck_build.py` | 486 | **幻灯片的版式设计**。字号阶梯、主题、槽位全在这里，不在提示词里 |
| `n8n-run` | 376 | 把 n8n 的三步收成两步，3.4 KB 噪声变成一段报告 |
| `drawio-cli` | 366 | mxGraph XML 操作 + 调 draw.io 导出 |
| `deck_common.py` | 184 | `take` / `preview` 管道，slides 和 office 共用 |
| `slides` | 179 | slides 的 CLI 外壳 |
| `scad_lib/stdlib.scad` | 173 | 14 个 OpenSCAD 模块，保证「坐在 Z=0」和「接缝有重叠」 |
| `bin/drawio` | 8 | `xvfb-run -a /opt/drawio/drawio --no-sandbox` |

### 5.5 其余

| 文件 | 行 | 职责 |
|---|---|---|
| `app/admin/routes.py` | 810 | 五个管理画面（工具/软件/文件/行动历史/技能）+ 全部管理 API |
| `app/files/service.py` | 437 | 三个存储区、Everything 式搜索、索引失效 |
| `app/static/app.css` | 1492 | 全部样式。没有构建步骤，改了刷新就生效 |
| `app/static/app.js` | 422 | 聊天前端：SSE 解析、工具面板、模型选择 |
| `app/models.py` | 199 | 6 张表的 ORM |
| `scripts/selfcheck.sh` | 754 | **验收脚本**。每加一个功能就在这里加一段 |
| `bridge/executor.swift` | 609 | 宿主侧执行程序（Accessibility API + MCP over stdio） |

---

## 6. 不能破坏的硬规则

改 `loop.py` 或工具相关代码之前，把这一节读完。每一条都是踩过的坑。

1. **所有 tool_result 必须放进同一条 user message。** 拆成多条会让模型以后不再并行调用。
2. **失败的工具也要回 tool_result**（`is_error: true`）。丢了模型会卡住。
3. **CLI 工具串行执行。** 它们共享沙箱目录，同一轮并行会互相覆盖文件。
4. **任何未捕获异常都要转成 `tool_result(is_error=True)`**，绝不冒泡成 HTTP 500。
   这个系统的所有错误最终是给**模型**读的，必须让它能据此改正。
5. **子进程环境从零构建，不是 `os.environ.copy()`。** 凭据只能通过 spec 的
   `env_passthrough` 点名进入，而且变量没设置时**不注入空串**。
6. **`message.blocks` 存原始 content blocks，重放历史时用它**，不要从 `content` 文本反推——
   工具调用参数里的转义会在往返中损坏。
7. **system prompt 顺序固定、内容确定**（不塞时间戳/随机 id），否则 prompt cache 全废。
   volatile 的东西放最后。
8. **图片附加前必须收到长边 ≤2000px 且 ≤4MB。** 超了会被 API 拒，而这个拒绝发生在
   「工具已经返回之后」，炸的是整轮而不是这个工具。
9. **MCP 的 SSE 必须按字节切行再解码。** 按 str 切行会让 `splitlines()` 把 U+0085 当换行，
   中日文里含 `0x85` 字节的字符（`態` `✅`）会把响应撕碎。
10. **MCP 的 inputSchema 必须白名单式收窄。** 一个 schema 被拒，整轮所有工具一起失败。

---

## 7. 几个关键机制

### 7.1 CLI 适配层：一个 JSON 变成 6 个函数

`spec.py` 解析 → `toolset.py` 按字段生成：

| 函数 | 生成条件 |
|---|---|
| `cli_<slug>_run` / `_ls` / `_deliver` | 总是 |
| `cli_<slug>_write` | 声明了 `writable_extensions` |
| `cli_<slug>_import` | 声明了 `importable_mimetypes` |
| `cli_<slug>_show` | 声明了 `visual_extensions` |

**`usage` 字段是整个 spec 里最值钱的东西**——它是给模型的说明书。凡是有限集合
（图种、节点类型、算法名）都要在 usage 里列全并写「只能用这些，不要发明」，
否则模型会编（`fishboneDiagram` 就是这么来的，正确的是 `ishikawa`）。

沙箱：`/workspaces/<slug>/<conversation_uuid>/`，按 (工具, 会话) 双重隔离。
跨工具搬运只有一条明路：slides/office 的 `take`，且只能取同一会话的文件。

### 7.2 附件三选一路由

在**建 user message 时**按「这条消息勾了哪些工具」决定：

```
有 toolset 认领这个 mimetype  → tool_only     不进 prompt，等模型调 _import
可提取文本（txt/md/csv/…）    → embedded_text 抽成文本塞进消息
图片                          → native        作为 image block 直接给模型
```

**后果**：勾了 n8n 之后再上传 `.json`，这个文件**不会**进 prompt。想让模型直接读 JSON
内容，就别同时开着 CLI 工具。这是设计如此，要写进演示手册。

### 7.3 工具策略（自主选择 + 执念）

`policy.py`。两个开关组合出四档，**指定得越少，非用不可的程度越强**：

| 自主 | 点名 | 结果 |
|---|---|---|
| 开 | 无 | 全部可用，模型自己挑 |
| 开 | a,b | 全部可用，a/b 排最前 |
| 关 | a | **只有 a**，指令写到「不许用记忆里的东西替代」 |
| 关 | a,b,c | 只有这几个 |
| 关 | 无 | 一个工具都没有（纯对话） |

**critic 不算进策略**——它有独立开关。否则「锁定一个工具」会因为多了个 critic
降级成「限定两个」，执念就散了。

### 7.4 preview 与 critic 是两层，不要合并

- **preview（`_show`）**：模型渲完自己看一眼。同一个模型、同一条思路，**倾向自圆其说**。
- **critic（`critic_review`）**：另开一次调用，用**副模型**，只看「用户要什么 + 实际产出了什么」，
  **看不到主模型的推理**。

critic **不是循环里的阶段**，是一个工具——模型自己决定什么时候调、要不要照着改。
这是使用者明确要求的设计。别把它改回硬编码流程。

### 7.5 主/副模型

`conversation.model`（主，跑对话）+ `conversation.secondary_model`（副，默认
`claude-sonnet-5`）。副模型负责 sub-agent、critic、会话标题——都是不该占主对话上下文、
也不值得用最贵模型的活儿。

### 7.6 模型调用参数（不要凭记忆改）

```python
client.messages.stream(
    model="claude-opus-5",          # 模型 id 不带日期后缀
    max_tokens=64000,               # 流式，给足空间
    thinking={"type": "adaptive"},  # 不要传 budget_tokens，新模型上是硬 400
    output_config={"effort": "high"},
    # 不要传 temperature / top_p：新一代模型上是硬 400
)
```

`anthropic` SDK **必须 ≥ 0.125.0**：更早的版本 `messages.stream()` 没有 `output_config` 参数。

---

## 8. 怎么加东西

### 加一个 CLI 工具（不改任何 Python）

1. 写 `app/tools/cli/specs/<slug>.json`（字段见 `agent-os-spec/spec/04-cli-adapter.md`
   和 `assets/spec-schema.json`）
2. binary 装进 `docker/Dockerfile`
3. `docker compose exec backend python scripts/register_tool.py --file app/tools/cli/specs/<slug>.json`
   —— 它会当场 build 一次 toolset 并打印生成了哪几个函数
4. 用 `scripts/drive_chat.py --tools <slug> '……'` 跑真实一轮验说明书写得好不好

**什么时候该包一层脚本而不是直接接原生 CLI**（放 `cli_tools/`，spec 的 binary 指向它）：
原生接口逼模型做蠢事、原生输出是噪声、有必须永远打开的开关、产物人和模型都看不了、
设计规范要固化。

### 加一台 MCP server

```bash
python scripts/register_tool.py --mcp --slug exa --url https://mcp.exa.ai/mcp
python scripts/probe_mcp.py <url> --show-schema     # 先单独探，判断是 server 的问题还是我们的
```

### 加一个内建工具

`app/tools/builtin/` 下写一个 `ToolSet`，在 `registry.py` 的 `_builtin` 分派里加 slug，
在 `main.py` 的 `_ensure_builtin_tools` 里加一行（启动时自动建表行，不用管理员上架）。

---

## 9. 两条相反的 shebang 规矩（最容易搞混）

- `cli_tools/` 里的脚本一律 **`#!/usr/bin/env python3`**。写死 `/usr/bin/python3` 会掉到
  Debian 的 python，`import pptx` / `import PIL` 全失败。
- **唯独 `cli_tools/qgis-map` 必须写死 `#!/usr/bin/python3`**。PyQGIS 是针对 Debian 自带的
  python 3.11 编译的，镜像的 python 3.12 里根本没有 `qgis` 模块。

---

## 10. 测试与验收

```bash
./scripts/selfcheck.sh              # 全部，最后一行 N ok, N warnings, N failures
./scripts/selfcheck.sh A2 A6        # 只跑某几段
```

| 脚本 | 行 | 覆盖 |
|---|---|---|
| `escape_test.py` | 180 | 沙箱逃逸、环境隔离、超时、二进制缺失（A2，18 项） |
| `pipeline_test.py` | 219 | write→run→show→deliver、大图收敛、交付黑名单（A3，30 项） |
| `attachment_test.py` | 228 | 上传上限、三种路由、`_import`、下载 mimetype（A4，23 项） |
| `mcp_test.py` | 258 | SSE 字节切行、SSRF、schema 收窄、真实 server（A6，37 项） |
| `files_test.py` | 218 | 路径安全、权限、搜索语法、agent 取用（A11，38 项） |
| `policy_test.py` | 215 | 四档策略、执念梯度、审查判定（A12，33 项） |
| `drive_chat.py` | 178 | **跑真实一轮对话**，打印模型自己决定的工具调用序列 |

**别用「手工构造 ctx 直接调 execute」代替端到端验证**——那样测不出说明书写得好不好，
而说明书是这个系统的主要工作量。安全边界可以直接测（`escape_test.py` 就是），
但「模型会不会正确使用这个工具」必须用 `drive_chat.py`。

---

## 11. 还没做的：阶段 9 和 10

### 阶段 9 · 技能学习与回放

**已经就位**：`computer_skill` / `computer_skill_run` 两张表、管理画面
`/admin/skills`（含未确认记录的手动昇格）、`ComputerToolSet.skill_index()` 的挂点、
`app/tools/computer/skills/` 空目录。

**缺三块**（设计写在 `agent-os-spec/spec/08-skills.md`）：

| 模块 | 职责 |
|---|---|
| `skills/recorder.py` | 每执行一个 computer 动作就写 journal，攒成 `ComputerSkillRun` |
| `skills/distill.py` | **只在被确认时**把记录蒸馏成可回放步骤；`promote_run_to_skill()` 已被管理 API 引用 |
| `skills/replay.py` | 回放：identity 优先（identifier → role+title → 路径 → 坐标） |
| `skills/functions.py` | `computer_skill_list` / `computer_run_skill` / `computer_confirm_task` |

**三条不能省的规矩**：
- **未经确认的记录不产生技能**。自动积累如果把错的也记下来，就是净负价值。
- **纯回放的那一轮不改写技能**。没有这条，每成功一次配方就退化一点。
- 技能索引进 system prompt 的表记必须是 `slug = title [args: a, b]`。
  写成 `slug(text)` 时模型会把整串当函数名去调。

预期收益（规格里的实测）：同一个操作第二遍，累积上下文降一个数量级（36× / 391×）。

### 阶段 10 · 演示手册

`DEMO.md`：每个工具一节，写清「勾哪个工具、粘什么提示词、应该看到什么、坏了怎么救」，
并标注 ✅（一次通过）/ ⚠️（需要重试）。素材已经有了——`NOTES.md` 里每个工具都记了
实测过的提示词和结果。

---

## 12. 交接时最该知道的五件事

1. **`NOTES.md` 里的坑是花时间换来的。** 遇到「明明该work却不work」，先搜那里。
   比如 `qgis_process` 开箱即坏、draw.io 加 `--disable-gpu` 会把导出搞掉、
   `n8n --version` 会骗人、CSV→xlsx 不指定 UTF-8 会静默乱码。
2. **`docker compose restart` 不会重读 `.env`**，要 `docker compose up -d`。
3. **改 Python 代码立刻生效**（bind mount），**装新的系统包或 pip 包必须重新 build**。
4. **bash 脚本里 `$var` 紧跟中文标点会把标点吃进变量名**，一律写 `${var}`。
   这个坑在本项目里咬了三次。
5. **别偷偷缩小范围。** 某个依赖装不上，就把它标记成「未上架」并写清原因
   （`objectstore` 就是这么处理的样本），不要默默删掉。
