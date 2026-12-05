# Super Agent OS

> **让 AI 像真正的数字员工一样 7×24 小时常驻在线、自动接单干活，并直接驱动真实软件交付结果。**  
> *A resident, event-driven Agent OS unifying **Agent OS** (zero-code CLI software sandboxes) with **DeepSeek `dsh-superagent`** (persistent LLM Router, Inbox Batching, concurrent isolated Workers & Watchdog).*

---

## 为什么做 Super Agent OS？（30 秒看懂）

传统 AI 助手都是**「人敲一句，AI 动一下」**：你得开着窗口盯进度，人同时最多管 3–5 个会话，而且大部分聊天 AI 只会吐文字，干不了实际软件的活。

**Super Agent OS** 把两件事合二为一：
1. **常驻事件驱动（DeepSeek `dsh-superagent` 架构）**：系统在后台 7×24 小时监听 **IM 群聊（Slack / 飞书 / 通用）**、**GitHub PR 评论**、**CI 构建结果**。来消息先攒进 Inbox，由**常驻 LLM Router** 批量过滤闲聊噪音、动态建单（Ticket），再丢给**并发隔离 Worker 池**去干活，干完统一汇报——人类只在需要拍板时被打扰。
2. **驱动真实软件（Agent OS 理念）**：*不让人去学软件，让 Agent 去用软件。* 写一份 **JSON Spec** 就能把任何软件接成沙箱化的 CLI 工具，Agent 自己写源码、跑真实软件、用视觉自检渲染结果（`_show`），最后把真实文件（图表、PPT、Word/Excel、3D 模型、地图等）作为附件交付。

---

## 系统架构

```mermaid
flowchart LR
  subgraph External["外部事件源"]
    IM["IM 群聊<br/>(Slack / 飞书 / 通用)"]
    PR["GitHub PR 评论 / 更新"]
    CI["CI 结果<br/>(workflow_run / check_suite)"]
  end

  subgraph Inbox["Router Inbox"]
    WH["Webhook 接入<br/>HMAC-SHA256 校验 + delivery_id 去重"]
    DB[("Pending Events")]
  end

  subgraph Router["常驻 LLM Router (Inbox Batching)"]
    RB["run_router_batch() 单次批量分流"]
    IGN["ignore: 静默过滤群聊闲聊噪音"]
    REP["reply: 简短直答 / 汇总汇报"]
    SPW["spawn_worker: 创建 WorkItem Ticket"]
  end

  subgraph Workers["并发隔离 Worker 池 (ThreadPoolExecutor)"]
    W1["Worker 1<br/>(独立会话 + 独立 CLI 沙箱)"]
    W2["Worker 2<br/>(独立会话 + 独立 CLI 沙箱)"]
    WD["Watchdog 超时自愈"]
  end

  subgraph Tools["统一 ToolSet 能力层"]
    CLI["JSON Spec CLI 软件<br/>Mermaid / Slides / LibreOffice / n8n / QGIS / OpenSCAD / Git"]
    MCP["MCP 客户端 (HTTP + SSE)"]
    EVT["跨 Agent 事件总线 (events)"]
    CRITIC["副模型独立审查 (critic_review)"]
  end

  IM --> WH
  PR --> WH
  CI --> WH
  WH --> DB
  DB -->|批量抓取| RB
  RB --> IGN
  RB --> REP
  RB --> SPW
  SPW --> W1
  SPW --> W2
  W1 --> Tools
  W2 --> Tools
  W1 -->|worker_report 回到 Inbox| DB
  W2 -->|worker_report 回到 Inbox| DB
  WD -->|ticket_timed_out 告警| DB
```

---

## 核心亮点

- **常驻 LLM Router + Inbox Batching（降本降噪）**
  - 外部 Webhook 统一进入 `external_event` Inbox，支持 **HMAC-SHA256 签名验证** 与 **`delivery_id` 幂等去重**。
  - 后台 `SuperAgentRuntime` 一次抓取一批（最多 `ROUTER_BATCH_SIZE=16` 条）事件，单次调用轻量副模型批量决策：`ignore` / `reply` / `spawn_worker`，消息越密单条摊销成本越低。
- **Ticket 状态机 + 并发隔离 Worker 池**
  - 每个有效需求生成一条 `WorkItem`（`queued → running → completed / failed / timed_out`），由 `ThreadPoolExecutor` 并发执行。
  - 每个 Worker 绑定独立 `Conversation` 与独立 CLI 沙箱目录（防路径逃逸、`shell=False`、环境变量白名单），多任务并行互不踩踏。
- **Worker → Router 汇报闭环 + Watchdog 自愈**
  - Worker 完成后自动投递 `worker_report` 回 Router Inbox 进行汇总；`check_watchdog()` 定期扫描超时卡死任务，自动标记 `timed_out` 并告警。
- **零代码接入新软件（1 JSON = 1 Tool）+ 视觉自检 + 独立审查**
  - 声明式 JSON Spec 自动生成 `write / run / show / deliver` 工具链；支持 Mermaid、Draw.io、OpenSCAD 3D、QGIS、Slides、LibreOffice、n8n 与只读 `git_inspect`。
  - 支持主/副模型分层：`critic_review` 在独立副模型上盲审产出，不看主模型推理过程，避免自圆其说。

---

## 快速启动

### 方式 A：Docker Compose（含全套 CLI 软件栈）

```bash
cp .env.example .env      # 填入 ANTHROPIC_API_KEY 和 ADMIN_PASSWORD
docker compose up -d      # 首次启动自动构建镜像并执行 Alembic 迁移
curl http://localhost:8080/api/health
```

### 方式 B：本地开发运行

```bash
pip install -r requirements.txt
alembic upgrade head
uvicorn app.main:app --host 127.0.0.1 --port 8080
```

> 没有 `ANTHROPIC_API_KEY` 也可以直接启动界面、管理后台、Webhook 接入与离线测试。

### 控制台与 1 分钟演示

- **聊天主界面**：`http://localhost:8080/`
- **事件驱动 & Ticket 看板**：`http://localhost:8080/admin/events`（内置 **模拟 IM 闲聊噪音 / IM 群聊需求 / PR 评论 / CI 失败** 四个一键演示按钮）
- **常驻 Agent 管理**：`http://localhost:8080/admin/agents`
- **工具管理（CLI / MCP）**：`http://localhost:8080/admin/tools`
- **健康检查**：`http://localhost:8080/api/health`

---

## 离线自动化验证

无需真实 API Key，即可跑通全链路测试：

```bash
python scripts/events_test.py          # Router Batching + 并发 Worker + 汇报闭环 + Watchdog + HTTP 冒烟 (27 项)
python scripts/policy_test.py --offline  # 工具策略四档 + Critic 审查解析 (27 项)
```

---

## 目录结构

```text
app/
  events/         # 常驻 LLM Router、Inbox Batching、并发 Worker 池、Watchdog、GitHub/IM Webhook
  chat/           # Agent 循环 (TurnRunner)、主/副模型封装、工具策略、Critic 审查、附件路由
  tools/          # 统一 ToolSet 抽象：cli (JSON Spec 沙箱)、mcp (HTTP+SSE)、builtin (files/review/events)、computer
  admin/          # 管理后台路由与统计
  templates/      # Jinja2 + HTMX 界面（无前端构建步骤）
cli_tools/        # 容器内软件包装脚本
migrations/       # Alembic 数据库迁移
scripts/          # 自动化验证脚本与工具注册 CLI
```

更多架构细节与面试对照请查看 [SUPER_AGENT_OS_GUIDE.md](SUPER_AGENT_OS_GUIDE.md) 与 [HANDOFF.md](HANDOFF.md)。
