# NOTES · 实测偏差与踩坑记录

规格 `PROMPT.md` 第 5 条要求：每一个「实际行为和预期不一致」的地方都记在这里。
本机环境：macOS（Darwin 25.5）宿主，Docker 29.7.2，**linux/arm64**，Docker 可用内存 8.8 GB。

---

## 相对规格的主动偏离

| # | 偏离 | 理由 |
|---|---|---|
| D1 | **不引入 Rust。** 一度考虑把沙箱执行器和 macOS 桥写成 Rust 二进制 | 规格 `01-architecture.md` 的技术栈表写明「定死，不要换」，`PROMPT.md` 第 6 条禁止引入规格外的框架。使用者确认服从规格 |
| D2 | 仓库目录用 `agent-os` 而不是带空格的 `Agent OS` | 空格会污染 compose 项目名、bind mount 与所有 shell 脚本里的路径。界面标题、README 里仍写「Agent OS」 |
| D3 | compose 的 build target 由 `AGENTOS_BUILD_TARGET` 决定，默认值 `full`，本机 `.env` 暂设为 `base` | 规格说默认构建 full。阶段 0–4 只用得到 base 段的软件，先省 3 GB 与一次长构建；进入阶段 5 时改成 full |
| D4 | 登录态用标准库 `hmac` 签名 cookie，没有引入 `itsdangerous` / starlette SessionMiddleware | 规格的依赖清单里没有它们，「依赖越少越好」 |
| D5 | 容器 entrypoint 里自动跑 `alembic upgrade head` | 规格的验收命令是手动跑迁移。自动跑是幂等的，且避免「起来了但表没建」这种一眼看不出的状态。手动跑仍然有效 |
| D6 | **没有 user 表。** 行动历史画面里的「用户」固定是本地单账号 `local` | `02-data-model.md` 没有定义 user 表，`00-overview.md` 明确单机单组织。ChatContext 里的 `user` 就是这个常量 |

---

## 实测记录

### 环境（阶段 0）

- 容器内 apt / npm / pip 全部直连成功，**不需要任何证书或代理配置**。
- `base` 段镜像 **4.46 GB**（arm64，含 LibreOffice + Chromium + OpenSCAD + ffmpeg）。
  比规格暗示的体感大，主要是 LibreOffice 和 Chromium。
- 装出来的实际版本：

  | 软件 | 版本 |
  |---|---|
  | Python | 3.12.14 |
  | Node（Debian 自带） | v18.20.4 |
  | mermaid-cli (mmdc) | **11.16.0** — 正好是规格里列图种清单的那一版 |
  | ffprobe | 5.1.9 |
  | OpenSCAD | 2021.01 |
  | assimp | 5.2 |
  | Chromium | 151.0.7922.137 |
  | LibreOffice | 7.4.7.2 |

- Anthropic API：宿主上用 `curl` 打 `claude-opus-5` 一次最小请求成功
  （`{"model":"claude-opus-5","max_tokens":32,...}` → `stop_reason: end_turn`），
  确认模型 id 不带日期后缀这条是对的。**仓库里不写死任何 key**，`.env` 里的 key 目前留空。

### 待验证 / 已知风险

- **arm64**：阶段 5 的 draw.io `.deb` 与 QGIS 包在 arm64 上能否装齐还没验证。
  装不上的按 `PROMPT.md` 第 4 条标记为「未上架」并写明原因，不静默跳过。
- **mermaid 的 `-p puppeteer-config.json`**：`base_args` 里写相对路径会相对沙箱 CWD 解析，
  每个会话沙箱里都得有一份。计划改用绝对路径 `/app/cli_tools/puppeteer-config.json`，
  阶段 3 实测后回来更新这一条。

### 阶段 1（聊天与循环）

- **`anthropic` SDK 的版本很关键。** 我最初按记忆把它钉在 `0.75.0`，实测那一版
  `messages.stream()` **没有 `output_config` 参数**（规格要求 `output_config={"effort":"high"}`）。
  PyPI 上当时的最新是 `0.125.0`，实测 `output_config` / `thinking={"type":"adaptive"}` 都在，
  `ThinkingConfigAdaptiveParam` 还多一个 `display: "summarized"|"omitted"`。
  → 钉 `anthropic==0.125.0`。这条正是「照着脑子里记的接口写」的典型代价。
- **Opus 5 上 `thinking.display` 默认是 `omitted`**，即 thinking block 的文本是空的。
  规格只写了 `thinking={"type":"adaptive"}`，所以按规格照写，界面上也就不展示思考内容。
  想在界面显示思考摘要的话，要显式传 `display: "summarized"`。
- `token_count` 存的是**这次模型调用的 input+output 之和**（不是「这条消息自己的 token 数」）。
  衡量技能效果要的「累积上下文」由 `scripts/drive_chat.py` 在运行时按每次调用的
  `input_tokens` 累加打印（spec/12 第 32 条）。
- FastAPI 的 `status_code=204` 路由不能有返回体，函数签名标成 `-> None` 会直接
  `AssertionError` 起不来。要 `response_class=Response` 并返回 `Response(status_code=204)`。

### 阶段 2（CLI 适配层）

- **沙箱内的软链能穿出去，形状检查拦不住。** `check_args` 只看参数长相
  （`/` 开头、`~` 开头、`..`、`--flag=value` 拆开再看），
  但 `etc_link/passwd` 这种**看上去完全合法**的相对路径，在沙箱里先种一个
  `ln -s /etc etc_link` 就能读到 `/etc/passwd`——实测确实读出来了。
  → `check_args` 现在额外拿 workspace 把每个参数 `resolve()` 一次（resolve 会跟随软链），
  落在沙箱外就拒绝。规格 A2 把这条列为验收项是有道理的。
- **子命令白名单要能分清「布尔 flag」和「带取值的 flag」。** 规格提醒了
  `--project deck.json export` 里 `deck.json` 不能被当成子命令；
  但一律「跳过 flag 及其取值」又会让 `--json export` 里的 `export` 被跳掉。
  → 判据：下一个 token 如果本身就在白名单里，就当这个 flag 是布尔开关。
- **bash 里 `$var` 紧跟中文标点会把标点吃进变量名**（`$esc_tail）` → `esc_tail）: unbound variable`）。
  selfcheck 里凡是 `$var` 后面直接跟中日文的地方都要写成 `${var}`。
- `_show` 对 `.svg` 直接返回一句「SVG 不是位图，渲染成 PNG 再 show」：
  模型 API 的 image block 只吃 png/jpeg/gif/webp，Pillow 也读不了 SVG。
  规格里 mermaid 的 `visual_extensions` 含 `.svg`，所以这条要在 usage 里说清楚。

### 阶段 3（mermaid）

- **装出来的是 mermaid 11.17.0**（mmdc 11.16.0 里包的 core 是 11.17.0），
  规格里那份「11.16 的图种清单」和实际的检测器**对不上几处**。
  直接从 dist 里把检测器正则抠出来看，才是准的：

  | 规格里写的 | 这一版实际 |
  |---|---|
  | `cynefin` | 只认 `cynefin-beta` |
  | `wardley` | 只认 `wardley-beta` |
  | `treemap-beta` | `treemap` / `treemap-beta` 都行 |
  | （没提） | 多出 `packet` `info` `eventmodeling` `swimlane-beta` `treeView-beta` `railroad-*-beta` `C4Context/Container/Component/Dynamic/Deployment` `flowchart-elk` `classDiagram-v2` |

  `fishboneDiagram` 确实不存在（grep 整个 dist 是 0 个命中），`ishikawa` / `ishikawa-beta` 存在。
  实测 `cynefin` 和 `fishboneDiagram` 都报
  `UnknownDiagramError: No diagram type detected`。usage 里钉的是**实测出来的**这份清单。
- **规格第 9 条那个坑完全复现了。** mmdc 的语法错误输出是：
  第 3–6 行是 `Error: Parse error on line 4:` + 出错的那行 + `^` 指位 + `Expecting ...`，
  **之后才是 40 行 puppeteer 调用栈**。只取尾部就等于把唯一有用的信息全丢掉。
  首 6 行 + 尾 4 行的策略实测能完整保住报错。
- **`-p puppeteer-config.json` 必须写绝对路径。** `base_args` 里的相对路径会相对
  沙箱 CWD 解析，等于每个会话沙箱里都要放一份配置。改成
  `/app/cli_tools/puppeteer-config.json`（`base_args` 是我们自己给的，不过沙箱检查）。
- **`-w` / `-H` 只是页面尺寸，不决定输出像素**：`-w 3000 -H 2400 -s 3` 出来还是 1413px，
  真正放大的是 `-s`（`-s 6` → 2826px）。测「大图自动缩小」时要用 `-s`。
- 中日文方块的自动化检测：渲染**两段不同的中文**，如果 PNG 字节完全相同，
  说明字形是同一个方块 = 缺 `fonts-noto-cjk`。比人眼看更适合放进 selfcheck。

### 阶段 4（附件）

- `mimetypes.guess_type` 在这套镜像里认得 `video/mp4`，但 OOXML 那几个仍要靠 spec 的
  `mimetypes` 覆盖表（规格已经写明，这里确认了一遍）。
- 入站路由的三条分支都实测过：同一个 `.json`，**勾了认领 `application/json` 的 CLI 工具时
  走 `tool_only`（内容不进 prompt）**，不勾工具时走 `embedded_text`（内容进 prompt）。
  这正是规格警告的「素材根本用不了」的成因，演示手册里必须写。

### 阶段 6（MCP 客户端）

- **规格描述的实际行为全部复现。** 两台真实 server 实测（容器内 curl）：

  | server | 协议 | 会话 | content-type | instructions |
  |---|---|---|---|---|
  | `mcp.deepwiki.com/mcp` | 2025-06-18 | 无（stateless） | `text/event-stream` | 有 |
  | `gitmcp.io/docs` | 2025-03-26 | 返回 `mcp-session-id` | `text/event-stream` | 无 |

  两台都用 SSE 帧回**单个** JSON-RPC 响应；`content-type` 没有 charset
  （这正是 requests 回退 ISO-8859-1 → `splitlines()` 吃掉 0x85 那个 bug 的前提）；
  `notifications/initialized` 返回 **HTTP 202 + 0 字节**。
- **deepwiki 的 schema 里真的有 `anyOf`**（`repoName` 是 `string | string[]`），
  `outputSchema` 里还有厂商键 `x-fastmcp-wrap-result`，工具对象上有 `_meta`。
  收窄之后只剩白名单里的 7 个键，`anyOf` 取第一个非 null 分支并保住 description。
- 中文查询实测通过：向 deepwiki 问「这个库的流式响应怎么用？请用中文回答」，
  返回一大段中文且没有被撕碎。回归用例里刻意放了 `態`（E6 85 8B）和 `✅`（E2 9C 85）。
- 挂掉的 server 实测降级成 0 个工具：同一轮里 deepwiki + deadserver + mermaid 一起勾上，
  对话正常完成，只用了 deepwiki 的工具。

### 阶段 7（管理后台）

- **`soffice --version` 在这个镜像里其实拿得到版本**（`LibreOffice 7.4.7.2 40(Build:2)`），
  规格说它返回 usage 会显示「取得不可」——这一版不是。规格那条描述对**自写的包装脚本**成立。
- `assimp version` 首行是一整行 `-------` 分隔线，第 6 行才是 `Version 5.2`。
  按规格「从首行抽版本号」会得到 unknown。这里做了一个最小让步：
  跳过完全没有字母数字的行（纯分隔线），但仍然只看第一条**有内容**的行——
  所以 assimp 依然显示「取得不可」，符合规格对这类工具的预期。
- **htmx 2.x 默认不 swap 4xx 响应**（`responseHandling` 默认是
  `[{204,swap:false},{[23]..,swap:true},{[45]..,swap:false,error:true}]`）。
  「坏 spec 被拒」返回 422，界面上**什么都不会显示**——校验信息必须给人看见，
  所以在 `static/admin.js` 里把 4xx 也设成 swap。这个坑不看默认配置是发现不了的。
- htmx 从本地 `static/htmx.min.js` 加载，不引 CDN（离线也要能用）。
- Jinja 的 `{% include %}` 不会自动改名变量：在 `{% for v in views %}` 里 include 一个用
  `tool` 的片段，要写 `{% with tool = v.tool %}`，否则 `UndefinedError: 'tool' is undefined`。

### 阶段 5（其余 6 个 CLI 工具）

镜像里三个大件在 **arm64** 上全部可用，没有「未上架」项（QGIS 3.22.16 / draw.io 24.7.17 /
n8n 2.35.4）。但其中两个的默认调用方式是错的，只有实测才暴露：

- **`qgis_process` 这个入口在 bookworm 上开箱即坏。** Debian 的
  `/usr/bin/qgis_process` 是 shell 包装脚本，它 source `/etc/default/qgis` 并把里面的
  `QGIS_OPTS='--noversioncheck'` 传下去；`qgis_process` 不认识这个参数，于是把它当子命令，
  **所有**调用都报 `Command --noversioncheck not known!`（不只是 `--version`）。
  从环境变量覆盖无效（脚本是 source 进来的）。必须直接调 `/usr/bin/qgis_process.bin`——
  这样 328 个算法和 `native:buffer` 都正常。
- **draw.io 绝对不能传 `--disable-gpu`。** 它的 CLI 只从位置参数里过滤掉 `--no-sandbox`
  这一个开关，别的 Chromium 开关会被当成输入文件名，于是导出报一句完全误导人的
  `Error: input file/directory not found`（输入文件明明在）。只留 `--no-sandbox` 就全好。
- **`n8n --version` 会骗人。** 它在 Node 版本检查之前就返回，跑在 Node 18 上照样打印
  `2.35.4`。要用 `n8n --help` 才会暴露 `Your Node.js version 18.20.4 is currently not
  supported`。同理 `npm install -g` 也必须先把 `/opt/node22/bin` 放进 PATH，
  否则 npm 跑在 Node 18 上、把 n8n 装进 `/usr/lib/node_modules`、还因为 engines 检查
  退化装成 1.97.1——而**构建退出码仍然是 0**。
- **assimp 读不了 OpenSCAD 导出的 3MF**（`Validation failed: A node of the scene-graph is
  nullptr`），但读得了 assimp 自己写的。所以 model3d 的链路是
  OpenSCAD → 二进制 STL → assimp → 3MF；几何分析则完全自己解析 STL/3MF，不依赖 assimp。
- **OpenSCAD 没有 GL 上下文时不是段错误，是静默写出一个 0 字节的 PNG。** 比崩掉更难查。
  一律套 `xvfb-run -a`。
- **`libreoffice-impress` 一开始没装**，导致 `soffice` 连 `.pptx` 都读不进来
  （`Error: source file could not be loaded`），slides 的 preview 整条断掉。
  规格把 impress 从 libreoffice **工具**里摘掉是为了防止模型挑差的路径，不是说不装这个包。
  已加进 Dockerfile 的 base 段，但**不出现在 libreoffice 的子命令白名单里**。
- **HTML → docx 必须显式 `--infilter="HTML (StarWriter)"`**，否则 LibreOffice 报
  `Error: no export filter`，完全不提示是输入侧的问题。
- **CSV → xlsx 必须显式指定 UTF-8（字符集代码 76）**，否则中日文全变成 `é˜¶æ®µ` 这样的乱码，
  而且**转换本身是成功的、不报任何错**。过滤器串：
  `Text - txt - csv (StarCalc):44,34,76,1`。
- **QGIS 的 memory 图层不会被 .qgz 保存。** 这个工具每次调用都重启 QGIS，
  所以每次 `feature add` 都在一个新的空图层上加一个点，render 时数据范围为零 → **白图**，
  正是规格警告的最常见失败。改成把要素落成磁盘上的 GeoJSON 再挂进工程。
- **QGIS 3.22 的标签 placement 枚举：0=AroundPoint，1=OverPoint。** 写 1 的话标签正好压在
  点上，点就看不见了。
- **`-w/-H` 对 mmdc 只是页面尺寸**，决定输出像素的是 `-s`（前面阶段 3 已记）。

主动偏离：

| # | 偏离 | 理由 |
|---|---|---|
| D7 | draw.io harness 的文件名是**位置参数**，不是规格描述的全局选项 `--project <file>` | 规格自己就警告「`--project` 不能传给 `project new`」。改成位置参数直接消掉了这个坑 |
| D8 | qgis 工具**没有 `layout` 子命令** | 规格自己说手搭 layout 的 auto-extent 面积为零会得到白图，`render` 已经把「自动框定范围」做掉了。留一个会诱导模型踩坑的入口没有意义 |
| D9 | libreoffice 工具的 `writer` 走 Markdown/HTML → LibreOffice 转换，不引入 python-docx/openpyxl | 规格的依赖清单里没有这两个库；用 LibreOffice 自己转，既符合「依赖越少越好」，也确实是「真的在跑那个软件」 |
| D10 | slides 的封面/章节页由 `type:` 显式决定 | 规格警告「首页判定不能只看有没有 body」。与其改进启发式，不如根本不猜 |

### 追加功能：文件管理与全局搜索（规格外，使用者要求）

规格里没有这一块，是使用者提的需求：后台要一个简易文件管理 + 类似 Everything 的全局搜索，
而且**新增的文件 agent 要能即时访问**。

设计：

- 三个存储区，权限不同：`library`（/data/library，可读可写可删）、
  `attachments`（/data/attachments，可读可删）、`workspaces`（/workspaces，只读）。
- 搜索是对**整条路径**做大小写不敏感的子串匹配；空格分隔的多个词是 AND；
  支持 `*` `?` 通配、`ext:pdf`、`in:library`、`files:`。
- 「即时」靠的是：索引带 5 秒 TTL，但**任何写操作立刻让它失效**
  （`invalidate_index()`），而 agent 每次调用都读最新索引。实测上传完马上就能搜到。
- agent 侧是一个 `kind=builtin` 的内建 toolset（slug `files`），启动时自动建行，
  不需要管理员上架。五个函数：`files_search` / `files_list` / `files_read` /
  `files_stage` / `files_deliver`。
- **`files_stage` 是关键**：文件必须先拷进某个工具的**本会话沙箱**，那个工具才能打开它。
  它会拒绝没在本会话启用的工具——沙箱按 (工具, 会话) 双重隔离这条约束不能被绕过。

写的时候踩到的：

- **`lstrip("/")` 会把绝对路径悄悄当成相对路径。** `/etc/passwd` 变成
  `<library>/etc/passwd`——没有逃逸风险，但调用方（尤其是模型）会以为自己读到的是真的
  `/etc/passwd`。改成直接拒绝并说清楚「这里的路径是相对存储区的」。
- 无头浏览器/容器字体里没有 emoji，`📁`/`📄` 是豆腐块。文件类型标记改成不依赖字体的
  文本徽章（`DIR` / 扩展名）。
- 登录失败原本只是一行小红字，容易看不见。改成醒目的错误框 + 输入框标红 + 一次抖动。

### 追加功能：工具策略、主/副模型、结果审查（规格外，使用者要求）

**工具策略**：`autonomous`（自主选择，默认开）+ 点名的工具列表，两者组合出四档，
`enabled_tool_slugs` 之外新增 `autonomous` / `critic_enabled` 两列（conversation 和 message
都冻结一份）。

| 自主选择 | 点名 | 结果 | 指令口气 |
|---|---|---|---|
| 开 | 无 | 全部工具可用，模型自己挑 | 「你自己挑，优先产出真文件」 |
| 开 | a, b | 全部可用，a/b 排最前 | 「用户特意指了这些，先用它们」 |
| 关 | a | **只有 a** | 「锁定在 a：不许用记忆里的东西替代，失败就自己改了重来，做不到就直说」 |
| 关 | a, b, c | 只有这几个 | 「不许凭记忆答，用不了就直说」 |
| 关 | 无 | 一个工具都没有 | 「做不到就直说，别装作产出了文件」 |

「指定得越少，执念越深」是**按点名数量分档写不同强度的指令**，不是同一段话加感叹号。
测试里用关键词强度粗略量化了一下：锁定档 6、限定档 1、五个以上 0，确实单调递减。
实测：锁定 mermaid 之后问「日本的都道府县是怎么划分的」，它没有用文字答，
而是画了图交付（14 次工具调用）；关自主又不点名时，输入只有 881 token（连工具定义都没进
prompt），它老老实实反问需求。

**critic 不是循环里的阶段**（使用者明确要求）。它是一个内建工具 `critic_review`：
模型自己在收尾前调，后台用**副模型**跑一个 sub-agent 去审，结论作为 tool_result 回来，
要不要照着改由模型决定。审查员只看「用户要什么 + 实际产出了什么（含图片）」，
**看不到主模型的推理**——这是它和 `_show` 那层 preview 的关键区别：`_show` 是同一个模型
在同一条思路里自我确认，容易自圆其说。

实测审查确实抓得住东西：给它一张「要求 5 个城市、实际只画了 3 个、还没标题」的图，
判 revise 并具体点出缺哪几个；把图补齐之后判 pass。

**主/副模型**：`conversation.secondary_model`，默认 `claude-sonnet-5`
（要有视觉能力，因为审查要看图，但不必是最贵的）。副模型负责 sub-agent、critic、
会话标题生成；主模型只管对话本身。前台顶栏「模型」面板里两个下拉分别选。

实现上踩到的：

- **SQLite 不能给已有表加没有默认值的 NOT NULL 列**。alembic autogenerate 出来的
  `sa.Column('autonomous', sa.Boolean(), nullable=False)` 直接报错，必须补
  `server_default=sa.true()`。
- **critic 不能算进工具策略**。一开始把它并进 `available` 之后，「锁定一个工具」这一档
  因为多了个 critic 变成了「限定两个」，执念一下就散了。现在 critic 走独立开关，
  策略只算「干活的工具」。
- **sub-agent 里不执行工具的 callback**。callback 是往主对话里建附件消息的，
  子 agent 不该有这个权力——否则它会在用户看不到上下文的情况下往聊天里塞文件。
- `provider` 现在挂在 ChatContext 上，因为 critic / subagent 这两个工具需要再发请求。
  这让「工具能反过来调模型」成为可能，是 sub-agent 这个概念的前提。

### 阶段 8（computer use 桥）

- **权限实测已授予**：在这台机器上跑 Swift 的 `AXIsProcessTrusted()` 和
  `CGPreflightScreenCaptureAccess()` 都返回 true，而且能真的读到 41 个窗口标题和
  Terminal / Chrome / メモ 的辅助功能树（窗口标题、子元素数、窗口原点）。
  权限挂在 **Terminal.app** 上，而 Claude Code 的进程链正好是
  `bash ← claude ← zsh ← login ← Terminal.app`，所以从这里起的桥能继承权限。
- **这台 Mac 的界面是日文**：TextEdit 显示为「テキストエディット」、系统设置是
  「システム設定」。规格里「本地化的应用名 `open -a` 解析不了」这条在这里是活的，
  所有 App 一律用 bundle id 寻址。实测模型自己也发现了这一点并主动说「我用 bundle id」。
- **8799 端口被占**：`~/anygpt-mod/tools/computer-use-b…` 那个桥已经在跑（是使用者另一个
  项目的）。没有动它，Agent OS 的桥改用 **8800**，`.env` 里的
  `COMPUTER_USE_BRIDGE_URL` 相应改成 `http://host.docker.internal:8800`。
- **桥必须绑 0.0.0.0，不能绑 127.0.0.1**。`host.docker.internal` 走的是宿主网关 IP，
  只绑环回地址的话容器根本连不上。代价是同网段的人拿到 token 就能操作这台 Mac，
  所以启动时会打一行警告，可以用 `COMPUTER_USE_BRIDGE_HOST` 收紧到 Docker 网关那一个地址。
- **MCP stdio 传输就是按行分隔的 JSON-RPC**，不需要 Content-Length 头。执行程序
  （Swift）直接实现 `initialize` / `tools/list` / `tools/call` 三个方法就够了。
- 元素定位按规格的顺序：`identifier` → `role:title` → 树上的 `[ref]` 路径 → 坐标。
  **`_NS:` 开头的 identifier 一律丢掉**——AppKit 复用它，满窗口都是同一个。
- 点击优先走 `AXPress`（不动鼠标、不受遮挡影响），拿不到才退回坐标点击。
- 快照缓存放在**模块级** TTLCache（15 分钟，按 (会话, App)）。规格提醒「不能放进程内存」
  是针对多 worker 的部署；这里后端是单进程 uvicorn，模块级就是共享的。多开 worker 时要换。
