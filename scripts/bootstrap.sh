#!/usr/bin/env bash
# 部署到一台新机器之后跑这个：把随仓库分发的所有 CLI 工具 spec 上架，
# 并把只需要「重新下载/重新编译」的东西补齐。
#
#   ./scripts/bootstrap.sh            # 全部
#   ./scripts/bootstrap.sh --tools    # 只上架工具
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

c_ok=$'\033[32m'; c_warn=$'\033[33m'; c_fail=$'\033[31m'; c_dim=$'\033[2m'; c_off=$'\033[0m'
[[ -t 1 ]] || { c_ok=; c_warn=; c_fail=; c_dim=; c_off=; }
say()  { printf '%s\n' "$*"; }
ok()   { printf '  %sok  %s %s\n' "$c_ok" "$c_off" "$1"; }
warn() { printf '  %swarn%s %s\n' "$c_warn" "$c_off" "$1"; }
bad()  { printf '  %sFAIL%s %s\n' "$c_fail" "$c_off" "$1"; }

only_tools=false
[[ "${1:-}" == "--tools" ]] && only_tools=true

# ─────────────────────── 1. 重新下载的东西
if [[ "$only_tools" == false ]]; then
  say $'\n── 补齐不随仓库分发的文件 ──'
  if [[ -f app/static/htmx.min.js ]]; then
    ok "htmx 已就位"
  else
    if curl -fsSL -o app/static/htmx.min.js https://unpkg.com/htmx.org@2.0.4/dist/htmx.min.js; then
      ok "下载了 htmx 2.0.4（管理后台要用；本地放一份，离线也能开）"
    else
      bad "htmx 下载失败——管理后台的按钮会不动。手动下到 app/static/htmx.min.js"
    fi
  fi

  if [[ "$(uname -s)" == "Darwin" ]]; then
    if [[ -x bridge/agentos-computer ]]; then
      ok "computer use 执行程序已编译"
    elif command -v swiftc >/dev/null 2>&1; then
      if swiftc -O bridge/executor.swift -o bridge/agentos-computer 2>/dev/null; then
        ok "编译了 computer use 执行程序"
      else
        warn "Swift 编译失败——computer use 用不了，其余不受影响"
      fi
    else
      warn "没有 swiftc，跳过 computer use（其余不受影响）"
    fi
  else
    warn "宿主不是 macOS，computer use 不可用（规格里就是这么定的）"
  fi

  if [[ ! -f .env ]]; then
    cp .env.example .env
    warn ".env 是从 .env.example 复制的——去填 ANTHROPIC_API_KEY 和 ADMIN_PASSWORD"
  else
    ok ".env 已存在"
  fi
fi

# ─────────────────────── 2. 上架工具
say $'\n── 上架随仓库分发的 CLI 工具 spec ──'
if ! docker compose ps --status running --format '{{.Service}}' 2>/dev/null | grep -qx backend; then
  bad "backend 容器没在跑。先 docker compose up -d"
  exit 1
fi

registered=0; failed=0
for spec in app/tools/cli/specs/*.json; do
  [[ -e "$spec" ]] || continue
  slug=$(basename "$spec" .json)
  out=$(docker compose exec -T backend python scripts/register_tool.py --file "$spec" 2>&1)
  if grep -q "生成了" <<<"$out"; then
    count=$(grep -cE '^  - ' <<<"$out")
    if grep -q "找不到" <<<"$out"; then
      warn "${slug}：上架了（$count 个函数），但 binary 不在镜像里 → 标记为未上架"
      docker compose exec -T backend python scripts/register_tool.py --slug "$slug" --disable >/dev/null 2>&1
    else
      ok "${slug}：$count 个函数"
    fi
    registered=$((registered + 1))
  else
    bad "$slug 上架失败：$(head -2 <<<"$out" | tr '\n' ' ')"
    failed=$((failed + 1))
  fi
done

say $'\n── 内建工具（自动注册，不用上架）──'
docker compose exec -T backend python scripts/register_tool.py --list 2>/dev/null \
  | grep -E 'builtin|computer' | sed 's/^/  /'

say ""
say "${registered} 个 spec 上架，${failed} 个失败。"
say "${c_dim}下一步：./scripts/selfcheck.sh${c_off}"
[[ "$failed" -eq 0 ]]
