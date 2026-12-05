#!/usr/bin/env bash
# 一条命令跑完 spec/11-acceptance.md 里可自动化的检查。
# 按「最容易坏」的顺序排；每条 FAIL 直接给出修复命令。
# 最后一行输出：N ok, N warnings, N failures
#
#   ./scripts/selfcheck.sh              # 全部
#   ./scripts/selfcheck.sh A0 A2        # 只跑指定阶段
set -uo pipefail

BASE_URL="${AGENTOS_URL:-http://localhost:8080}"
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

OK=0; WARN=0; FAIL=0
WANT=("$@")

c_ok=$'\033[32m'; c_warn=$'\033[33m'; c_fail=$'\033[31m'; c_dim=$'\033[2m'; c_off=$'\033[0m'
[[ -t 1 ]] || { c_ok=; c_warn=; c_fail=; c_dim=; c_off=; }

want_stage() {
  [[ ${#WANT[@]} -eq 0 ]] && return 0
  local s
  for s in "${WANT[@]}"; do [[ "$s" == "$1" ]] && return 0; done
  return 1
}
stage()  { CURRENT_STAGE="$1"; want_stage "$1" && printf '\n%s── %s · %s%s\n' "$c_dim" "$1" "$2" "$c_off"; }
skip_stage() { ! want_stage "$CURRENT_STAGE"; }
ok()   { OK=$((OK+1));     printf '  %sok  %s %s\n' "$c_ok" "$c_off" "$1"; }
warn() { WARN=$((WARN+1)); printf '  %swarn%s %s\n' "$c_warn" "$c_off" "$1"; [[ $# -gt 1 ]] && printf '       %s→ %s%s\n' "$c_dim" "$2" "$c_off"; }
fail() { FAIL=$((FAIL+1)); printf '  %sFAIL%s %s\n' "$c_fail" "$c_off" "$1"; [[ $# -gt 1 ]] && printf '       %s修复: %s%s\n' "$c_dim" "$2" "$c_off"; }

in_container() { docker compose exec -T backend "$@"; }

# ─────────────────────────── A0 骨架 ───────────────────────────
stage A0 "骨架：容器、数据库、健康检查"
if ! skip_stage; then
  if ! docker compose ps --status running --format '{{.Service}}' 2>/dev/null | grep -qx backend; then
    fail "backend 容器没在跑" "docker compose up -d"
  else
    ok "backend 容器在跑"
  fi

  code=$(curl -sS -o /tmp/aos_health.json -w '%{http_code}' "$BASE_URL/api/health" 2>/dev/null)
  if [[ "$code" == "200" ]]; then
    ok "GET /api/health 返回 200"
  else
    fail "GET /api/health 返回 $code" "docker compose logs backend | tail -40"
  fi

  if grep -q '"ok":true' /tmp/aos_health.json 2>/dev/null; then
    ok "数据库连接正常"
  else
    fail "健康检查里数据库不通" "docker compose exec backend alembic upgrade head"
  fi

  missing=$(in_container python - <<'PY' 2>/dev/null
import sqlite3, os, re
url = os.environ.get("DATABASE_URL", "sqlite:////data/agentos.db")
path = re.sub(r"^sqlite:/+", "/", url)
want = {"conversation","message","attachment","tool","computer_skill","computer_skill_run","alembic_version"}
have = {r[0] for r in sqlite3.connect(path).execute("select name from sqlite_master where type='table'")}
print(",".join(sorted(want - have)))
PY
)
  if [[ -z "${missing//[[:space:]]/}" ]]; then
    ok "02-data-model.md 的全部表都在"
  else
    fail "缺表: $missing" "docker compose exec backend alembic upgrade head"
  fi

  if curl -sS "$BASE_URL/" 2>/dev/null | grep -q 'id="composer"'; then
    ok "GET / 是聊天界面"
  else
    fail "GET / 不是聊天界面" "docker compose logs backend | tail -40"
  fi

  code=$(curl -sS -o /dev/null -w '%{http_code}' "$BASE_URL/admin/tools" 2>/dev/null)
  if [[ "$code" == "303" || "$code" == "302" ]]; then
    ok "/admin/tools 未登录时跳登录页"
  else
    fail "/admin/tools 未登录竟返回 $code" "检查 app/security.py 的 require_admin_page"
  fi

  if [[ -f .env ]] && grep -q '^ADMIN_PASSWORD=.\+' .env; then
    pw=$(grep '^ADMIN_PASSWORD=' .env | cut -d= -f2-)
    jar=$(mktemp)
    curl -sS -c "$jar" -o /dev/null -X POST "$BASE_URL/admin/login" -d "password=$pw&next=/admin/tools" 2>/dev/null
    code=$(curl -sS -b "$jar" -o /dev/null -w '%{http_code}' "$BASE_URL/admin/tools" 2>/dev/null)
    rm -f "$jar"
    [[ "$code" == "200" ]] && ok "用 ADMIN_PASSWORD 能登进 /admin/tools" \
                           || fail "登录后 /admin/tools 返回 $code" "检查 .env 的 ADMIN_PASSWORD"
  else
    warn ".env 里没有 ADMIN_PASSWORD，跳过登录检查" "在 .env 里设置 ADMIN_PASSWORD 后重启容器"
  fi
fi

# ─────────────────────────── A1 聊天与循环 ───────────────────────────
stage A1 "聊天与 agent 循环"
if ! skip_stage; then
  conv=$(curl -sS -X POST "$BASE_URL/api/conversations" -H 'content-type: application/json' \
           -d '{}' 2>/dev/null | sed -n 's/.*"uuid":"\([^"]*\)".*/\1/p')
  if [[ -n "$conv" ]]; then
    ok "POST /api/conversations 建出会话"
  else
    fail "建不出会话" "docker compose logs backend | tail -40"
  fi

  body=$(printf '{"conversation_uuid":"%s","text":"用一句话自我介绍","enabled_tools":[]}' "$conv")
  out=$(curl -sS -N -X POST "$BASE_URL/api/chat" -H 'content-type: application/json' \
          -d "$body" --max-time 300 2>/dev/null)

  if grep -q '^event: conversation' <<<"$out"; then
    ok "/api/chat 返回 SSE 事件流"
  else
    fail "/api/chat 没有返回 SSE" "docker compose logs backend | tail -40"
  fi

  has_key=false
  if [[ -f .env ]] && grep -q '^ANTHROPIC_API_KEY=..*' .env; then has_key=true; fi

  if grep -q '^event: text' <<<"$out"; then
    ok "看到流式文本增量"
  elif [[ "$has_key" == false ]]; then
    warn "没有流式输出：ANTHROPIC_API_KEY 未设置" "在 .env 填 key 后 docker compose restart backend"
  else
    fail "有 key 却没有流式输出" "docker compose logs backend | tail -40"
  fi

  if grep -q '^event: error' <<<"$out"; then
    errline=$(grep -m1 '"type": "error"' <<<"$out")
    if grep -q 'ANTHROPIC_API_KEY' <<<"$errline"; then
      ok "无 key 时给出可读错误（不是 500、不是白屏）"
    else
      fail "对话返回了错误帧" "${errline:0:200}"
    fi
  elif [[ "$has_key" == true ]]; then
    ok "对话没有错误帧"
  fi

  blocks=$(in_container python /app/scripts/dbq.py user-blocks "$conv" 2>/dev/null)
  if grep -q '"type": *"text"' <<<"$blocks"; then
    ok "message.blocks 存的是原始 content blocks"
  else
    fail "message.blocks 不对: ${blocks:0:120}" "检查 app/chat/routes.py 落库 user message 的地方"
  fi

  n=$(curl -sS "$BASE_URL/api/conversations/$conv" 2>/dev/null | grep -o '"role":' | wc -l | tr -d ' ')
  if [[ "${n:-0}" -ge 2 ]]; then
    ok "刷新后历史还在（$n 条消息）"
  else
    fail "历史读不回来（$n 条）" "curl $BASE_URL/api/conversations/$conv"
  fi

  curl -sS -X DELETE "$BASE_URL/api/conversations/$conv" -o /dev/null 2>/dev/null
fi

# ────────────────────── A2 CLI 适配层 + ffprobe ──────────────────────
stage A2 "CLI 适配层、沙箱、ffprobe"
if ! skip_stage; then
  out=$(in_container python scripts/register_tool.py --file app/tools/cli/specs/ffprobe.json 2>&1)
  n=$(grep -c '^  - cli_ffprobe_' <<<"$out")
  if [[ "$n" == "4" ]]; then
    ok "register_tool.py 上架 ffprobe，生成 4 个函数"
  else
    fail "ffprobe 生成了 $n 个函数（应该是 4 个）" "in container: python scripts/register_tool.py --file app/tools/cli/specs/ffprobe.json"
  fi

  if in_container python scripts/register_tool.py --list 2>/dev/null | grep -q '^ffprobe'; then
    ok "工具表里有 ffprobe"
  else
    fail "工具表里没有 ffprobe" "python scripts/register_tool.py --file app/tools/cli/specs/ffprobe.json"
  fi

  esc=$(in_container python scripts/escape_test.py 2>&1)
  esc_tail=$(tail -1 <<<"$esc")
  if grep -q '^[0-9]* ok, 0 failures$' <<<"$esc_tail"; then
    ok "沙箱逃逸/环境隔离/失败模式全部通过（${esc_tail}）"
  else
    fail "沙箱测试有失败：$esc_tail" "docker compose exec backend python scripts/escape_test.py"
  fi

  if grep -q '没有 ANTHROPIC_API_KEY' <<<"$esc"; then
    ok "子进程环境里没有 ANTHROPIC_API_KEY"
  else
    fail "没跑到凭据隔离检查" "docker compose exec backend python scripts/escape_test.py"
  fi

  bad=$(in_container python - <<'PYBAD' 2>&1
from app.tools.cli.spec import SpecError, parse_spec
try:
    parse_spec({"slug": "x", "name": "x", "binary": "x", "timeout_seconds": 9999})
    print("NO ERROR")
except SpecError as exc:
    print(f"SPECERROR {exc}")
PYBAD
)
  if grep -q 'SPECERROR' <<<"$bad"; then
    ok "坏 spec 在解析时就被挡下（$(cut -c1-60 <<<"${bad#SPECERROR }")…）"
  else
    fail "坏 spec 没被挡下" "检查 app/tools/cli/spec.py 的 _clamp"
  fi
fi

# ─────────────────────── A3 mermaid 全链路 ───────────────────────
stage A3 "mermaid：write → run → show → deliver"
if ! skip_stage; then
  out=$(in_container python scripts/register_tool.py --file app/tools/cli/specs/mermaid.json 2>&1)
  n=$(grep -c '^  - cli_mermaid_' <<<"$out")
  if [[ "$n" == "6" ]]; then
    ok "mermaid 上架，生成 6 个函数（含 write/show）"
  else
    fail "mermaid 生成了 $n 个函数（应该是 6 个）" "python scripts/register_tool.py --file app/tools/cli/specs/mermaid.json"
  fi

  pipe=$(in_container python scripts/pipeline_test.py 2>&1)
  pipe_tail=$(tail -1 <<<"$pipe")
  if grep -q '^[0-9]* ok, 0 failures$' <<<"$pipe_tail"; then
    ok "管道测试全过（${pipe_tail}）：渲染/回灌/缩图/交付黑名单/mimetype"
  else
    fail "管道测试有失败：${pipe_tail}" "docker compose exec backend python scripts/pipeline_test.py"
  fi
  for probe in '中文标签不是方块' 'Parse error on line' '_deliver 拒绝黑名单里的 .mmd' '_show 的 tool_result 里带 image block'; do
    if grep -q "$probe" <<<"$pipe"; then :; else fail "管道测试里缺少检查项：$probe"; fi
  done

  has_key=false
  if [[ -f .env ]] && grep -q '^ANTHROPIC_API_KEY=..*' .env; then has_key=true; fi
  if [[ "$has_key" == true ]]; then
    drive=$(in_container python scripts/drive_chat.py --tools mermaid \
      '用 Mermaid 画一张流程图：用户下单 → 库存检查 → 有库存则发货、无库存则补货 → 通知用户。渲染成 PNG 交给我。' 2>&1)
    for fn in write run show deliver; do
      if grep -q "cli_mermaid_$fn" <<<"$drive"; then
        ok "模型自己调了 cli_mermaid_$fn"
      else
        fail "模型没有调 cli_mermaid_$fn" "docker compose exec backend python scripts/drive_chat.py --tools mermaid '……'"
      fi
    done
  else
    warn "跳过端到端一轮（ANTHROPIC_API_KEY 未设置）" "填 key 后重跑：./scripts/selfcheck.sh A3"
  fi
fi

# ─────────────────────── A4 附件进出 ───────────────────────
stage A4 "附件：入站路由与出站交付"
if ! skip_stage; then
  att=$(in_container python scripts/attachment_test.py 2>&1)
  att_tail=$(tail -1 <<<"$att")
  if grep -q '^[0-9]* ok, 0 failures$' <<<"$att_tail"; then
    ok "附件测试全过（${att_tail}）：上传上限/三种路由/_import/下载 mimetype"
  else
    fail "附件测试有失败：${att_tail}" "docker compose exec backend python scripts/attachment_test.py"
  fi
  for probe in '超过 50MB 的文件被拒' '走沙箱通道而不是进 prompt' '_run 读出了时长/编码/分辨率' '下载的 Content-Type'; do
    if grep -q "$probe" <<<"$att"; then :; else fail "附件测试里缺少检查项：$probe"; fi
  done
fi

# ─────────────────────── A5 其余 CLI 工具 ───────────────────────
stage A5 "工具目录：9 个工具"
if ! skip_stage; then
  listing=$(in_container python scripts/register_tool.py --list 2>&1)
  for slug in ffprobe mermaid model3d drawio qgis slides libreoffice n8n objectstore; do
    if grep -qE "^$slug " <<<"$listing"; then
      ok "$slug 已上架"
    else
      fail "$slug 没上架" "python scripts/register_tool.py --file app/tools/cli/specs/$slug.json"
    fi
  done

  # 每个工具的 binary 是否真的在镜像里（objectstore 例外：它就是「未上架」的样本）
  probe=$(in_container python - <<'PYP' 2>&1
from sqlalchemy import select
from app.admin.versions import probe
from app.db import SessionLocal
from app.models import Tool
db = SessionLocal()
for tool in db.scalars(select(Tool).where(Tool.kind == "cli").order_by(Tool.slug)):
    spec = tool.spec or {}
    result = probe(spec.get("binary", ""), spec.get("version_args"))
    print(f"{tool.slug}\t{result.status}")
PYP
)
  missing=$(grep -E "missing$" <<<"$probe" | cut -f1 | tr '\n' ' ')
  if [[ "${missing// /}" == "objectstore" ]]; then
    ok "除 objectstore（凭据未配置，故意未上架）外，所有 binary 都装在镜像里"
  elif [[ -z "${missing// /}" ]]; then
    ok "所有 CLI 工具的 binary 都装在镜像里"
  else
    fail "这些工具的 binary 找不到：$missing" "检查 docker/Dockerfile 是否装了它们"
  fi

  # 跨工具通道：只能取同一会话的文件
  cross=$(in_container bash -c '
    A=selfcheck-conv-aaaa; B=selfcheck-conv-bbbb
    mkdir -p /workspaces/drawio/$A /workspaces/slides/$A /workspaces/drawio/$B
    python -c "from PIL import Image; Image.new(\"RGB\",(40,30),\"blue\").save(\"/workspaces/drawio/$A/ok.png\")"
    python -c "from PIL import Image; Image.new(\"RGB\",(40,30),\"red\").save(\"/workspaces/drawio/$B/secret.png\")"
    cd /workspaces/slides/$A
    /app/cli_tools/slides --json take drawio ok.png >/dev/null 2>&1 && echo SAME_OK || echo SAME_FAIL
    /app/cli_tools/slides --json take drawio ../$B/secret.png >/dev/null 2>&1 && echo OTHER_OK || echo OTHER_BLOCKED
    rm -rf /workspaces/drawio/$A /workspaces/slides/$A /workspaces/drawio/$B
  ' 2>&1)
  if grep -q SAME_OK <<<"$cross"; then
    ok "slides 能用 take 从 drawio 沙箱取同一会话的图"
  else
    fail "同一会话的 take 失败" "docker compose exec backend /app/cli_tools/slides --json take drawio x.png"
  fi
  if grep -q OTHER_BLOCKED <<<"$cross"; then
    ok "取别的会话的文件被拒"
  else
    fail "取别的会话的文件竟然成功了" "检查 cli_tools/deck_common.py 的 take()"
  fi

  # model3d 的把关：散件必须被拒
  gate=$(in_container bash -c '
    d=$(mktemp -d); cd $d
    printf "cube([20,20,5]);\ntranslate([40,0,0]) cube([20,20,5]);\n" > split.scad
    OPENSCADPATH=/app/cli_tools/scad_lib /app/cli_tools/model3d render split.scad split.3mf 2>&1
    printf "translate([0,0,12]) cube([10,10,5]);\n" > float.scad
    OPENSCADPATH=/app/cli_tools/scad_lib /app/cli_tools/model3d render float.scad float.3mf 2>&1
    rm -rf $d' 2>&1)
  if grep -q "separate solids" <<<"$gate"; then
    ok "model3d 拒绝互不相连的散件，并说明怎么改"
  else
    fail "model3d 没拦住散件模型" "docker compose exec backend /app/cli_tools/model3d render split.scad x.3mf"
  fi
  if grep -q "print bed" <<<"$gate"; then
    ok "model3d 拒绝没坐在 Z=0 上的模型"
  else
    fail "model3d 没拦住悬空模型"
  fi

  # n8n 的校验
  n8n_check=$(in_container bash -c '
    d=$(mktemp -d); cd $d
    printf "name: Bad\nnodes:\n  - name: C\n    type: n8n-nodes-base.code\n    typeVersion: 2\n    position: [0, 0]\n    parameters: {}\nconnections: {}\n" > bad.yaml
    /app/cli_tools/n8n-run check bad.yaml 2>&1; rm -rf $d' 2>&1)
  if grep -q "no trigger node" <<<"$n8n_check"; then
    ok "n8n check 能指出缺 trigger"
  else
    fail "n8n check 没指出缺 trigger" "docker compose exec backend /app/cli_tools/n8n-run check bad.yaml"
  fi

  # slides 未知 key 必须报错
  slides_check=$(in_container bash -c '
    d=$(mktemp -d); cd $d
    printf "slides:\n  - headline: x\n    bullets: [a]\n" > bad.yaml
    /app/cli_tools/slides --json build bad.yaml bad.pptx 2>&1; rm -rf $d' 2>&1)
  if grep -q "unknown keys: bullets" <<<"$slides_check"; then
    ok "slides 对未知 key 报错（不静默忽略）"
  else
    fail "slides 静默忽略了未知 key" "这会让整页内容凭空消失"
  fi

  # qgis：render 出来的不能是白图
  qgis_check=$(in_container bash -c '
    d=$(mktemp -d); cd $d
    Q="/app/cli_tools/qgis-map --json"
    $Q project new m.qgz >/dev/null 2>&1
    $Q feature add m.qgz --layer pts --wkt "POINT(139.69 35.68)" --attr name=Tokyo >/dev/null 2>&1
    $Q feature add m.qgz --layer pts --wkt "POINT(135.50 34.69)" --attr name=Osaka >/dev/null 2>&1
    $Q render m.qgz out.png --label name >/dev/null 2>&1
    python - <<PYQ
from PIL import Image
try:
    im = Image.open("out.png").convert("L")
    colors = im.getcolors(maxcolors=1000000) or []
    ink = sum(n for n, v in colors if v < 200)
    print("INK", ink)
except Exception as exc:
    print("ERR", exc)
PYQ
    rm -rf $d' 2>&1)
  ink=$(grep -oE "INK [0-9]+" <<<"$qgis_check" | awk "{print \$2}")
  if [[ "${ink:-0}" -gt 200 ]]; then
    ok "qgis render 出来的不是白图（${ink} 个深色像素）"
  else
    fail "qgis render 出来接近白图" "${qgis_check:0:200}"
  fi
fi

# ─────────────────────── A6 MCP 客户端 ───────────────────────
stage A6 "MCP 客户端（Streamable HTTP + SSE）"
if ! skip_stage; then
  mcp=$(in_container python scripts/mcp_test.py 2>&1)
  mcp_tail=$(tail -1 <<<"$mcp")
  if grep -q '^[0-9]* ok, 0 failures$' <<<"$mcp_tail"; then
    ok "MCP 测试全过（${mcp_tail}）"
  else
    fail "MCP 测试有失败：${mcp_tail}" "docker compose exec backend python scripts/mcp_test.py"
  fi
  for probe in '含 0x85 字节的一行 data: 没有被切碎' 'link-local 的元数据地址 被拒' '中文查询返回成功' '截断之后仍然可区分'; do
    if grep -q "$probe" <<<"$mcp"; then :; else fail "MCP 测试里缺少检查项：$probe"; fi
  done

  probe_out=$(in_container python scripts/probe_mcp.py https://mcp.deepwiki.com/mcp --show-schema 2>&1)
  if grep -q '握手' <<<"$probe_out" && grep -q 'mcp_.*_ask_question' <<<"$probe_out"; then
    ok "probe_mcp.py 打印握手信息与函数名映射"
  else
    fail "probe_mcp.py 输出不对" "docker compose exec backend python scripts/probe_mcp.py https://mcp.deepwiki.com/mcp --show-schema"
  fi
  if grep -q 'anyOf' <<<"$probe_out" && grep -q '收窄后' <<<"$probe_out"; then
    ok "--show-schema 打印了收窄前后的对照（实测 deepwiki 的 repoName 就是 anyOf）"
  else
    fail "--show-schema 没打印 schema 对照"
  fi

  # 挂掉的 server 必须降级成 0 个工具，而不是抛异常
  degraded=$(in_container python - <<'PYD' 2>&1
from app.db import SessionLocal
from app.models import Tool
from app.tools.mcp.toolset import build_mcp_toolset
db = SessionLocal()
tool = Tool(slug="tmp_dead", kind="mcp", name="dead",
            spec={"url": "https://mcp-nope-xyz123.example.com/mcp"})
from app.models import utcnow
tool.updated_at = utcnow()
ts = build_mcp_toolset(tool)
print(f"FUNCTIONS={len(ts.functions)}")
PYD
)
  if grep -q 'FUNCTIONS=0' <<<"$degraded"; then
    ok "连不上的 MCP server 降级成 0 个工具（不抛异常、不影响别的工具）"
  else
    fail "挂掉的 server 没有正确降级" "${degraded:0:200}"
  fi
fi

# ─────────────────────── A7 管理后台 ───────────────────────
stage A7 "管理后台四个画面"
if ! skip_stage; then
  if [[ -f .env ]] && grep -q '^ADMIN_PASSWORD=..*' .env; then
    pw=$(grep '^ADMIN_PASSWORD=' .env | cut -d= -f2-)
    jar=$(mktemp)
    curl -sS -c "$jar" -o /dev/null -X POST "$BASE_URL/admin/login" -d "password=$pw&next=/admin/tools" 2>/dev/null

    for page in tools software actions skills; do
      code=$(curl -sS -b "$jar" -o /tmp/aos_admin.html -w '%{http_code}' "$BASE_URL/admin/$page" 2>/dev/null)
      if [[ "$code" == "200" ]]; then
        ok "/admin/$page 返回 200"
      else
        fail "/admin/$page 返回 $code" "docker compose logs backend | tail -30"
      fi
    done

    # 软件管理：拿到版本的显示版本号，拿不到的显示「取得不可」而不是 help 文本
    sw=$(curl -sS -b "$jar" "$BASE_URL/admin/software" 2>/dev/null)
    if grep -qE '<strong>[0-9]+\.[0-9]+' <<<"$sw"; then
      ok "软件管理显示出了真实版本号"
    else
      fail "软件管理没有显示任何版本号" "curl -b cookie $BASE_URL/admin/software"
    fi
    # 版本列（<strong> 里的那个）不能是 help 文本；
    # 「探测输出」列显示 usage 片段是给管理员排障用的，那是应该的。
    if grep -qE '<strong>[^<]*(usage:|error:|unknown option)' <<<"$sw"; then
      fail "软件管理把 usage 文本当版本号显示了" "检查 app/admin/versions.py 的 NOT_A_VERSION_MARKERS"
    else
      ok "没有把 help 文本当版本号糊弄人（版本列只放真版本号）"
    fi
    if grep -q '取得不可' <<<"$sw"; then
      ok "拿不到版本的（自写包装脚本）显示「取得不可」"
    else
      warn "没有任何工具显示「取得不可」" "包装脚本对 --version 返回 usage 文本，本来应该显示取得不可"
    fi

    # 工具管理：坏 spec 必须被拒，并显示具体哪个字段错
    tool_uuid=$(in_container python - <<'PYT' 2>/dev/null
from sqlalchemy import select
from app.db import SessionLocal
from app.models import Tool
db = SessionLocal()
row = db.scalar(select(Tool).where(Tool.kind == "cli"))
print(row.uuid if row else "")
PYT
)
    tool_uuid=$(tr -d '\r\n' <<<"$tool_uuid")
    if [[ -n "$tool_uuid" ]]; then
      body=$(curl -sS -b "$jar" -o /tmp/aos_spec.html -w '%{http_code}' \
        -X POST "$BASE_URL/api/admin/tools/$tool_uuid/spec" \
        --data-urlencode 'spec={"slug":"x","name":"x","binary":"x","allowed_subcommand":["a"]}' 2>/dev/null)
      if [[ "$body" == "422" ]] && grep -q 'allowed_subcommand' /tmp/aos_spec.html; then
        ok "保存坏 spec 被拒（422）且指出了具体字段"
      else
        fail "坏 spec 没被正确拒绝（HTTP ${body}）" "看 /tmp/aos_spec.html"
      fi

      code=$(curl -sS -o /dev/null -w '%{http_code}' -X POST \
        "$BASE_URL/api/admin/tools/$tool_uuid/toggle" 2>/dev/null)
      if [[ "$code" == "401" ]]; then
        ok "管理 API 未登录返回 401"
      else
        fail "管理 API 未登录竟返回 $code" "检查 require_admin_api"
      fi
    else
      warn "没有 CLI 工具，跳过 spec 校验检查" "先上架一个：python scripts/register_tool.py --file ..."
    fi

    # 行动历史：要能看到一次完整的工具链（含参数、结果、产出文件）
    detail_url=$(curl -sS -b "$jar" "$BASE_URL/admin/actions/local" 2>/dev/null \
      | grep -oE '/admin/actions/local/[a-f0-9-]{36}' | head -20 | while read -r u; do
          n=$(curl -sS -b "$jar" "$BASE_URL$u" 2>/dev/null | grep -cE '<code>(run|write|show|deliver)</code>')
          echo "$n $u"
        done | sort -rn | head -1 | cut -d' ' -f2)
    if [[ -n "$detail_url" ]]; then
      d=$(curl -sS -b "$jar" "$BASE_URL$detail_url" 2>/dev/null)
      chain=$(grep -oE '<code>(run|write|show|deliver|ls|import)</code>' <<<"$d" | sed 's/<[^>]*>//g' | tr '\n' ' ')
      if [[ -n "${chain// /}" ]]; then
        ok "行动历史看到完整工具链：${chain}"
      else
        fail "行动历史里没有工具调用" "$BASE_URL$detail_url"
      fi
      if grep -q 'download>' <<<"$d"; then
        ok "行动历史里带出了产出文件（挂在紧邻的下一条消息上）"
      else
        warn "这个会话没有产出文件" "跑一次 drive_chat.py --tools mermaid 再看"
      fi
      if grep -qE 'badge-(ok|fail)' <<<"$d"; then
        ok "行动历史区分了成功/失败"
      else
        fail "行动历史没有成功/失败标记"
      fi
    else
      warn "还没有带工具调用的会话，跳过行动历史检查" "python scripts/drive_chat.py --tools mermaid '……'"
    fi
    rm -f "$jar"
  else
    warn "没有 ADMIN_PASSWORD，跳过管理后台检查" "在 .env 里设置 ADMIN_PASSWORD 后 docker compose up -d"
  fi
fi

# ─────────────────────── A11 文件管理与全局搜索 ───────────────────────
stage A11 "文件管理与全局搜索"
if ! skip_stage; then
  ft=$(in_container python scripts/files_test.py 2>&1)
  ft_tail=$(tail -1 <<<"$ft")
  if grep -q '^[0-9]* ok, 0 failures$' <<<"$ft_tail"; then
    ok "文件管理测试全过（${ft_tail}）：路径安全/权限/搜索语法/agent 取用"
  else
    fail "文件管理测试有失败：${ft_tail}" "docker compose exec backend python scripts/files_test.py"
  fi
  for probe in '上传后立刻能搜到' 'files_stage 把文件拷进工具沙箱' '跟随软链后落在库外要被拒'; do
    if grep -q "$probe" <<<"$ft"; then :; else fail "文件管理测试里缺少检查项：$probe"; fi
  done

  if [[ -f .env ]] && grep -q '^ADMIN_PASSWORD=..*' .env; then
    pw=$(grep '^ADMIN_PASSWORD=' .env | cut -d= -f2-)
    jar=$(mktemp)
    curl -sS -c "$jar" -o /dev/null -X POST "$BASE_URL/admin/login" \
      -d "password=$pw&next=/admin/files" 2>/dev/null

    code=$(curl -sS -b "$jar" -o /tmp/aos_files.html -w '%{http_code}' \
      "$BASE_URL/admin/files" 2>/dev/null)
    if [[ "$code" == "200" ]] && grep -q '全局搜索' /tmp/aos_files.html; then
      ok "/admin/files 页面可用"
    else
      fail "/admin/files 返回 $code" "docker compose logs backend | tail -30"
    fi

    # 上传 → 立刻能通过搜索接口找到
    tmpfile=$(mktemp -t aos_selfcheck_XXXX).txt
    echo "selfcheck marker" > "$tmpfile"
    marker=$(basename "$tmpfile")
    curl -sS -b "$jar" -o /dev/null -X POST "$BASE_URL/api/admin/files/upload" \
      -F "root=library" -F "path=" -F "files=@$tmpfile" 2>/dev/null
    hits=$(curl -sS -b "$jar" "$BASE_URL/api/admin/files/search?q=$marker" 2>/dev/null)
    if grep -q "$marker" <<<"$hits"; then
      ok "上传后立刻能被全局搜索找到（agent 即时可见）"
    else
      fail "上传的文件搜不到" "检查 app/files/service.py 的 invalidate_index"
    fi
    curl -sS -b "$jar" -o /dev/null -X POST "$BASE_URL/api/admin/files/delete" \
      -d "root=library&path=$marker" 2>/dev/null
    rm -f "$tmpfile"

    # 只读区不能上传
    code=$(curl -sS -b "$jar" -o /dev/null -w '%{http_code}' \
      -X POST "$BASE_URL/api/admin/files/upload" \
      -F "root=workspaces" -F "path=" -F "files=@$0" 2>/dev/null)
    if [[ "$code" == "422" ]]; then
      ok "往只读区上传被拒（422）"
    else
      fail "往只读区上传竟返回 $code" "检查 app/files/service.py 的 save_upload"
    fi

    code=$(curl -sS -o /dev/null -w '%{http_code}' "$BASE_URL/api/admin/files/search?q=x" 2>/dev/null)
    if [[ "$code" == "401" ]]; then
      ok "文件搜索接口未登录返回 401"
    else
      fail "文件搜索接口未登录竟返回 $code"
    fi
    rm -f "$jar"
  else
    warn "没有 ADMIN_PASSWORD，跳过文件管理的 HTTP 检查"
  fi

  # files 工具应该自动注册好
  if in_container python scripts/register_tool.py --list 2>/dev/null | grep -qE '^files '; then
    ok "内建 files 工具已自动注册（不需要管理员上架）"
  else
    fail "files 工具没注册" "重启 backend，启动时会自动建这一行"
  fi
fi

# ────────────── A12 工具策略与结果审查（主/副模型） ──────────────
stage A12 "工具策略（自主选择/执念）与结果审查"
if ! skip_stage; then
  pt=$(in_container python scripts/policy_test.py 2>&1)
  pt_tail=$(tail -1 <<<"$pt")
  if grep -q '^[0-9]* ok, 0 failures$' <<<"$pt_tail"; then
    ok "策略与审查测试全过（${pt_tail}）"
  else
    fail "策略与审查测试有失败：${pt_tail}" "docker compose exec backend python scripts/policy_test.py"
  fi
  for probe in '执念随点名数量递减' '审查抓出了不满足要求的产物' 'sub-agent 跑通并只回结论'; do
    if grep -q "$probe" <<<"$pt"; then :; else fail "策略测试里缺少检查项：$probe"; fi
  done

  # critic 不在工具选择器里（它有独立开关），但 subagent 在
  tools_json=$(curl -sS "$BASE_URL/api/tools" 2>/dev/null)
  if grep -q '"slug":"critic"' <<<"$tools_json"; then
    fail "critic 不该出现在工具选择器里" "它在界面上是独立开关"
  else
    ok "critic 不在工具选择器里（独立开关）"
  fi
  if grep -q '"slug":"subagent"' <<<"$tools_json"; then
    ok "subagent 作为普通工具出现在选择器里"
  else
    fail "subagent 没在工具列表里" "重启 backend 会自动注册"
  fi

  # 三个内建工具都自动注册好了
  listing=$(in_container python scripts/register_tool.py --list 2>&1)
  for slug in files critic subagent; do
    if grep -qE "^$slug .*builtin" <<<"$listing"; then
      ok "内建工具 $slug 已自动注册"
    else
      fail "$slug 没注册成 builtin" "重启 backend"
    fi
  done

  # 关掉自主选择又不点名工具 → 模型拿不到任何工具定义
  body='{"text":"画一张流程图给我。","enabled_tools":[],"autonomous":false,"critic_enabled":false}'
  out=$(curl -sS -N -X POST "$BASE_URL/api/chat" -H 'content-type: application/json' \
          -d "$body" --max-time 300 2>/dev/null)
  if grep -q '^event: tool_start' <<<"$out"; then
    fail "无工具档竟然调用了工具" "检查 app/chat/policy.py 的 resolve_policy"
  else
    ok "无工具档一次工具都没调"
  fi

  # 锁定一个工具时，它必须真的去用那个工具
  body='{"text":"日本有几个都道府县？","enabled_tools":["mermaid"],"autonomous":false,"critic_enabled":false}'
  out=$(curl -sS -N -X POST "$BASE_URL/api/chat" -H 'content-type: application/json' \
          -d "$body" --max-time 600 2>/dev/null)
  if grep -q 'cli_mermaid' <<<"$out"; then
    ok "锁定单个工具时，纯知识问题也走那个工具（执念生效）"
  else
    warn "锁定档这一轮没调工具" "模型可能判断确实做不到；看它有没有明说做不到"
  fi
fi

# ─────────────────── A8 computer use（macOS 宿主） ───────────────────
stage A8 "computer use 桥"
if ! skip_stage; then
  bridge_url=$(grep '^COMPUTER_USE_BRIDGE_URL=' .env 2>/dev/null | cut -d= -f2-)
  bridge_token=$(grep '^COMPUTER_USE_BRIDGE_TOKEN=' .env 2>/dev/null | cut -d= -f2-)
  if [[ -z "$bridge_url" || -z "$bridge_token" ]]; then
    warn "computer use 没配置，跳过（这是可选的）" \
         "在 .env 设 COMPUTER_USE_BRIDGE_URL / _TOKEN，并在宿主终端里跑 ./bridge/bridge.py"
  else
    host_url="${bridge_url/host.docker.internal/localhost}"
    code=$(curl -sS -o /tmp/aos_bridge.json -w '%{http_code}' \
      -H "X-Bridge-Token: $bridge_token" "$host_url/health" 2>/dev/null)
    if [[ "$code" == "200" ]]; then
      ok "宿主上的桥活着（$host_url/health）"
    else
      warn "桥没在跑（HTTP ${code:-连不上}）" \
           "在宿主终端里：COMPUTER_USE_BRIDGE_TOKEN=… COMPUTER_USE_BRIDGE_PORT=8800 ./bridge/bridge.py"
    fi

    if [[ "$code" == "200" ]]; then
      naked=$(curl -sS -o /dev/null -w '%{http_code}' "$host_url/health" 2>/dev/null)
      [[ "$naked" == "401" ]] && ok "不带 token 访问桥返回 401" \
                              || fail "不带 token 竟返回 $naked" "检查 bridge.py 的 _authorised"

      # 容器 → 宿主这条路
      inside=$(in_container python - <<'PYB' 2>&1
from app.config import get_settings
from app.tools.computer.bridge import BridgeClient
client = BridgeClient(get_settings())
text, is_error = client.call("doctor", {})
print("ISERROR", is_error)
print(text)
PYB
)
      if grep -q "ISERROR False" <<<"$inside"; then
        ok "容器里经 host.docker.internal 调到了宿主"
      else
        fail "容器连不上桥" "${inside:0:300}"
      fi
      if grep -q "accessibility: granted" <<<"$inside"; then
        ok "辅助功能权限已授予"
      else
        fail "辅助功能权限没给" "系统设置 → 隐私与安全性 → 辅助功能，勾上启动桥的那个终端，然后重启桥"
      fi
      if grep -q "screen recording: granted" <<<"$inside"; then
        ok "屏幕录制权限已授予"
      else
        fail "屏幕录制权限没给" "系统设置 → 隐私与安全性 → 屏幕录制，勾上终端后重启桥"
      fi

      apps=$(in_container python - <<'PYB' 2>&1
from app.config import get_settings
from app.tools.computer.bridge import BridgeClient
text, _ = BridgeClient(get_settings()).call("list_apps", {})
print(text)
PYB
)
      if grep -q "com.apple." <<<"$apps"; then
        ok "能列出运行中的 App 及其 bundle id"
      else
        fail "列不出 App" "${apps:0:200}"
      fi
    fi

    # 桥不可用时必须给可读提示，不是超时堆栈
    down=$(in_container python - <<'PYB' 2>&1
from dataclasses import replace
from app.config import get_settings
from app.tools.computer.bridge import BridgeClient
settings = replace(get_settings(), computer_use_bridge_url="http://host.docker.internal:9")
text, is_error = BridgeClient(settings).call("doctor", {})
print("ISERROR", is_error)
print(text)
PYB
)
    if grep -q "ISERROR True" <<<"$down" && grep -q "bridge is not running" <<<"$down"; then
      ok "桥没起时返回可读提示（不是超时堆栈）"
    else
      fail "桥不可用时的提示不对" "${down:0:300}"
    fi

    if in_container python scripts/register_tool.py --list 2>/dev/null | grep -qE '^computer +computer'; then
      ok "computer 工具已注册（kind=computer）"
    else
      warn "computer 工具没注册" "配好 COMPUTER_USE_BRIDGE_URL/_TOKEN 后重启 backend"
    fi
  fi
fi

# 后续阶段的检查随实现逐步追加：A9 技能学习与回放 / A10 演示手册 …

printf '\n%d ok, %d warnings, %d failures\n' "$OK" "$WARN" "$FAIL"
[[ "$FAIL" -eq 0 ]]
