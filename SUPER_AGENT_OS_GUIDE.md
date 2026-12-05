# Super Agent OS（DeepSeek `dsh-superagent` × Agent OS）说明与面试指南

本项目已重构为 **Agent OS × DeepSeek `dsh-superagent` 架构**：在保留 Agent OS 原有「JSON Spec CLI 沙箱 + MCP 客户端 + 主/副模型 + Critic 审查」的基础上，融合了 `dsh-superagent` 的 **常驻 LLM Router（Inbox Batching）+ 隔离 Ticket 并发 Worker 池 + Worker→Router 汇报闭环 + Watchdog 自愈**。核心运行时仅用单个精简模块 `app/events/runtime.py`（约 340 行）实现，无冗余路由规则代码。

---

## 一、整体架构

```mermaid
flowchart LR
  subgraph External["外部事件源"]
    IM["IM 群聊 (Slack / 飞书 / 通用，含无 @ 闲聊)"]
    PR["GitHub PR 评论 / 更新"]
    CI["CI 结果 (workflow_run / check_suite)"]
  end

  subgraph Inbox["Router Inbox (external_event)"]
    WH["/api/events/webhooks/{github,im}<br/>HMAC-SHA256 校验 + delivery_id 幂等去重"]
    DB[("Pending Events")]
  end

  subgraph Router["常驻 LLM Router (Inbox Batching)"]
    RB["run_router_batch() 单次批量决策"]
    IGN["ignore: 过滤群聊噪音"]
    REP["reply: 简短直答 / 汇总汇报"]
    SPW["spawn_worker: 创建 WorkItem Ticket"]
  end

  subgraph Workers["并发隔离 Worker 池 (ThreadPoolExecutor)"]
    W1["Worker 1 (独立 Conversation + CLI 沙箱)"]
    W2["Worker 2 (独立 Conversation + CLI 沙箱)"]
    WD["Watchdog 超时自愈"]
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
  W1 -->|worker_report 回到 Inbox| DB
  W2 -->|worker_report 回到 Inbox| DB
  WD -->|ticket_timed_out 告警| DB
```

---

## 二、简历要点 ↔ 真实代码映射（面试 Q&A）

1. **「常驻 LLM Router 与 Inbox Batching 降本降噪」**
   - 代码位置：`app/events/runtime.py` → `SuperAgentRuntime` & `run_router_batch()`
   - 实现机制：外部事件先落库 `external_event (status="pending")`。常驻后台 Router 线程被唤醒后，**一次抓取一批（最多 `ROUTER_BATCH_SIZE=16` 条）事件**，打上同一个 `batch_id`，单次调用副模型（`secondary_model`）进行批量决策：`ignore`（自动过滤群聊闲聊噪音）、`reply`（直接回复或汇总）或 `spawn_worker`（派发任务）。

2. **「Ticket 状态机与并发隔离 Worker 池」**
   - 代码位置：`app/models.py` → `WorkItem`；`app/events/runtime.py` → `run_worker_ticket()` & `ThreadPoolExecutor(max_workers=WORKER_MAX_CONCURRENCY)`
   - 实现机制：每个 `WorkItem`（Ticket）拥有独立状态机（`queued → running → completed / failed / timed_out`），在并发线程池中执行。每个 Worker 拥有独立 `Conversation`（按 `thread_key` 复用或按 Ticket 隔离），从而天然拥有 Agent OS 的独立 CLI 沙箱目录（`/workspaces/<tool>/<conv_uuid>/`），多任务并行互不覆盖。

3. **「Worker → Router 汇报闭环与 Watchdog 自愈」**
   - 汇报闭环：`run_worker_ticket()` 执行结束后，自动向 `external_event` 投递一条 `source="worker_report"` 事件并唤醒 Router，由 Router 统一决定静默归档、汇总回复人类或继续派发下游。
   - Watchdog：`check_watchdog()` 定期扫描超过 `WORKER_TIMEOUT_SECONDS` 仍处于 `running` 的 Ticket，自动标记 `timed_out` 并向 Router Inbox 发送 `ticket_timed_out` 告警。

4. **「将现有软件以 CLI 形式接入并跨工具/跨 Agent 编排」**
   - CLI 接入：`app/tools/cli/spec.py` + `app/tools/cli/toolset.py`（新增只读 Git 检查工具 `app/tools/cli/specs/git_inspect.json`）。
   - 跨 Agent 协同：内建 `events` 工具集（`app/tools/builtin/events.py`）提供 `agent_list` 与 `event_emit`，Worker 在执行过程中可向 Router Inbox 发送新事件唤醒其他专业 Agent。
   - 管理后台：`/admin/events`（Router Inbox 流水 + Ticket 看板 + 4 个一键模拟按钮：IM 闲聊噪音 / IM 群聊需求 / PR 评论 / CI 失败）与 `/admin/agents`（常驻 Agent 画像管理）。

---

## 三、本地启动与验证（Windows PowerShell）

数据库已完成 Alembic 迁移（`e7c2b9a4d110`）：

```powershell
cd G:\Agent_os\agent-os
$env:DATABASE_URL="sqlite:///G:/Agent_os/data/agentos.db"
$env:ATTACHMENT_ROOT="G:\Agent_os\data\attachments"
$env:WORKSPACE_ROOT="G:\Agent_os\workspaces"
& "G:\Agent_os\venv\Scripts\uvicorn.exe" app.main:app --host 127.0.0.1 --port 8080
```

- 事件驱动与 Ticket 看板：`http://127.0.0.1:8080/admin/events`
- 常驻 Agent 管理：`http://127.0.0.1:8080/admin/agents`
- 运行状态 API：`http://127.0.0.1:8080/api/events/status`

### 离线测试命令
```powershell
cd G:\Agent_os\agent-os
& "G:\Agent_os\venv\Scripts\python.exe" scripts\events_test.py
& "G:\Agent_os\venv\Scripts\python.exe" scripts\policy_test.py --offline
```
