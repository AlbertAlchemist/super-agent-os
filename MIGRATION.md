# 把 Agent OS 部署到一台新机器

这份文件是给**执行部署的 agent**看的。代码已经写好了，你的任务是**让它在这台机器上跑起来**，
不是重写它。凡是「重新下载 / 重新编译 / 重新构建镜像」能解决的，都在这台机器上做。

结束标准只有一条：`./scripts/selfcheck.sh` 最后一行是 `N ok, ... 0 failures`。

---

## 这个包里有什么

| | |
|---|---|
| 源码 | 87 个文件、约 14,150 行（Python 9.6k / CSS 1.5k / Shell 0.8k / Swift 0.6k / JS 0.4k / HTML 0.6k） |
| 体积 | 约 1 MB |
| 不在包里 | Docker 镜像（10.4 GB，重新 build）、`app/static/htmx.min.js`（重新下）、`bridge/agentos-computer`（swiftc 重新编译）、`.env`（有密钥）、`data/` 和 `workspaces/`（运行时数据） |

系统本身的设计依据是 `agent-os-spec/` 那份规格包（如果一并拷过来了）。
**`NOTES.md` 比 README 更值钱**：里面是这套东西在真机上踩过的每一个坑，遇到怪现象先翻它。

---

## 机器要求

- **Docker**（Desktop 或 Engine 都行）。磁盘至少留 **15 GB**，内存给 Docker 至少 6 GB。
- 架构 arm64 / amd64 都验过路径；本项目原先跑在 **linux/arm64** 上。
- 出网：构建镜像要拉 apt / npm / pip / GitHub release；运行时要连 Anthropic API。
- **computer use（可选，只有宿主是 macOS 才有）**：需要 `swiftc`（装了 Xcode 或 Command Line Tools 就有）。
  宿主不是 macOS 的话，跳过它，其余功能不受影响。

---

## 步骤

### 1. 配置

```bash
cp .env.example .env
```

必须填的两个：

- `ANTHROPIC_API_KEY` —— 不填也能起，但发消息会返回一句「未配置 API key」
- `ADMIN_PASSWORD` —— 不填就登不进管理后台

`AGENTOS_BUILD_TARGET` 决定镜像大小：

| 值 | 含 | 大小 | 构建时间 |
|---|---|---|---|
| `base` | LibreOffice / ffmpeg / Node+Chromium+mermaid / OpenSCAD+assimp / xvfb | 约 4.5 GB | 约 4 分钟 |
| `full` | 再加 QGIS / draw.io / n8n(Node 22) | 约 10.4 GB | 约 8 分钟 |

先用 `base` 把链路跑通，再切 `full`，能少一次长等待。

### 2. 构建并启动

```bash
docker compose up -d          # 首次会 build；数据库迁移由 entrypoint 自动跑
curl localhost:8080/api/health
```

### 3. 补齐不随仓库分发的东西 + 上架工具

```bash
./scripts/bootstrap.sh
```

它会：下载 htmx、（macOS 上）编译 Swift 执行程序、把 `app/tools/cli/specs/*.json` 全部上架、
把 binary 不在镜像里的工具标成「未上架」而不是留个坏工具。

### 4. 验收

```bash
./scripts/selfcheck.sh                  # 全部
./scripts/selfcheck.sh A0 A1 A2         # 只跑某几段
```

**`0 failures` 才算部署完成。** 有 warning 是正常的（比如没配 computer use）。

---

## 每台机器都要重做一遍的事（这些不是代码问题）

| 事情 | 怎么做 | 怎么判断做好了 |
|---|---|---|
| htmx | `bootstrap.sh` 自动下 | `app/static/htmx.min.js` 存在；管理后台的开关能点动 |
| Docker 镜像 | `docker compose build` | `docker images agentos` |
| 数据库 | 容器 entrypoint 自动 `alembic upgrade head` | selfcheck 的 A0 那条「全部表都在」 |
| 工具上架 | `bootstrap.sh` | `python scripts/register_tool.py --list` |
| Swift 执行程序 | `bootstrap.sh`（仅 macOS） | `bridge/agentos-computer` 存在 |
| macOS 权限 | 见下 | `computer_doctor` 两项都 granted |

### computer use（仅 macOS 宿主）

```bash
export COMPUTER_USE_BRIDGE_TOKEN=$(openssl rand -hex 16)   # 同一个值写进 .env
COMPUTER_USE_BRIDGE_PORT=8800 ./bridge/bridge.py
```

三个必须知道的点，错一个就整条不通：

1. **桥只能跑在宿主的终端里，不能在容器里。** macOS 的 TCC 把辅助功能/屏幕录制权限授给
   **持有进程的那个 App**（你启动它的 Terminal / iTerm），Linux 容器拿不到。
2. **系统设置 → 隐私与安全性 → 辅助功能 + 屏幕录制**，勾上那个终端 App。
   **改完要重启桥**——权限变更只对新启动的进程生效。
3. **端口**：默认 8799。原机器上 8799 被另一个项目占了，所以现在默认配成 8800。
   换机器时确认这个端口是空的，`.env` 的 `COMPUTER_USE_BRIDGE_URL` 要和实际端口一致。

---

## 已知的、换机器时最可能咬人的地方

按被咬概率排：

1. **arm64 上的三个大件**。QGIS / draw.io / n8n 在 arm64 的 Debian bookworm 上都验过能装。
   换成 amd64 理论上更顺，但 draw.io 的 `.deb` 文件名里带架构，Dockerfile 已经按
   `dpkg --print-architecture` 自动选了。装不上的**不要删代码**，按规格标成「未上架」
   并在报告里写清原因。
2. **`qgis_process` 开箱即坏**。Debian 的包装脚本会把 `/etc/default/qgis` 里的
   `--noversioncheck` 传下去，导致所有调用报 `Command --noversioncheck not known!`。
   代码里已经绕开了（直接调 `/usr/bin/qgis_process.bin`），别「修」回去。
3. **n8n 的 npm 安装必须先把 `/opt/node22/bin` 放进 PATH**。不然 npm 跑在系统 Node 18 上，
   把 n8n 装错位置、还降级成 1.97.1，而且**构建退出码仍然是 0**。Dockerfile 里有三条断言挡着。
4. **`docker compose restart` 不会重读 `.env`**。改完环境变量要 `docker compose up -d`。
5. **改 Python 代码立刻生效**（bind mount），**装新的系统包或 pip 包必须重新 build**。
6. **bash 里 `$var` 紧跟中文标点会把标点吃进变量名**（`$slug：` → `unbound variable`）。
   脚本里一律写 `${var}`。

---

## 如果要继续往下做

`README.md` 的阶段表里，**阶段 9（技能学习与回放）和阶段 10（演示手册 + 自检收尾）还没做**。
阶段 9 依赖 macOS 宿主和一轮成功的 computer use 操作记录。
数据表（`computer_skill` / `computer_skill_run`）和管理画面已经建好了，缺的是
`app/tools/computer/skills/` 下的记录、蒸馏、回放三块。设计写在
`agent-os-spec/spec/08-skills.md` 里。
