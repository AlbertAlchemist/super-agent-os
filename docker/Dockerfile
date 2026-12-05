# syntax=docker/dockerfile:1
#
# 两段构建（规格 10-packaging.md）：
#   base : 应用 + 轻量 CLI 工具（ffprobe / mermaid / OpenSCAD / LibreOffice）
#   full : 再加 QGIS / draw.io / n8n 这些大件（约 +3 GB），默认构建目标
#
# 基础镜像必须是 bookworm，不能是 slim/alpine：下面这堆 apt 包在 alpine 上是场灾难。

FROM python:3.12-bookworm AS base

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PUPPETEER_SKIP_DOWNLOAD=true

# 装 impress 只是为了把 .pptx 转成 PDF 做预览（soffice 没有 impress 连 pptx 都读不进来）。
# 它**不会**出现在 libreoffice 工具的子命令白名单里：同一件事有两条路时模型一定挑差的那条，
# 幻灯片一律走 slides 工具（见 spec/05-tool-catalog.md §7）。
RUN apt-get update && apt-get install -y --no-install-recommends \
      libreoffice-writer libreoffice-calc libreoffice-draw \
      libreoffice-impress \
      ffmpeg \
      nodejs npm chromium \
      fonts-liberation fonts-noto-cjk \
      assimp-utils \
      openscad \
      xvfb xauth \
      ca-certificates curl \
    && rm -rf /var/lib/apt/lists/*

# mermaid-cli。PUPPETEER_SKIP_DOWNLOAD 让它用系统的 chromium，不要再下一份。
RUN npm install -g --unsafe-perm @mermaid-js/mermaid-cli@11 \
    && npm cache clean --force

WORKDIR /app
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY . /app

ENV PATH="/app/cli_tools/bin:${PATH}"
EXPOSE 8080
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8080"]


FROM base AS full

# QGIS。注意 PyQGIS 是针对 Debian 自带的 python3 编译的，不是本镜像的 python 3.12，
# 所以 qgis 包装脚本必须用 /usr/bin/python3（见 spec/12-pitfalls.md 第 11 条）。
RUN apt-get update && apt-get install -y --no-install-recommends \
      qgis python3-qgis poppler-utils \
    && rm -rf /var/lib/apt/lists/*

# n8n 要 Node >= 22.22，比 Debian 自带的新。单独装一份到 /opt/node22，
# 不替换系统 Node（mermaid 那套还在用它）。装进容器自己的 overlay 层，
# 绝不能装进 bind mount（spec/12-pitfalls.md 第 13 条）。
RUN set -eux; \
    arch="$(dpkg --print-architecture)"; \
    case "$arch" in amd64) node_arch=x64 ;; arm64) node_arch=arm64 ;; *) echo "unsupported arch $arch" >&2; exit 1 ;; esac; \
    mkdir -p /opt/node22; \
    curl -fsSL "https://nodejs.org/dist/v22.22.0/node-v22.22.0-linux-${node_arch}.tar.xz" \
      | tar -xJ -C /opt/node22 --strip-components=1; \
    /opt/node22/bin/node --version
# PATH 必须把 /opt/node22/bin 放最前面再调 npm。npm 那个 shim 的 shebang 是
# `#!/usr/bin/env node`，直接写 /opt/node22/bin/npm 的话 node 仍然按 PATH 解析到
# 系统的 /usr/bin/node（v18），于是 npm 把 global prefix 算成 /usr、把 n8n 装进
# /usr/lib/node_modules 污染系统 Node 树，还会因为 engines 检查退化装成 n8n@1.97.1。
# 这里只在这一条 RUN 内改 PATH，不写进 ENV：mermaid 那套要继续用系统 Node 18。
RUN set -eux; \
    export PATH="/opt/node22/bin:$PATH"; \
    node --version; \
    [ "$(command -v node)" = /opt/node22/bin/node ]; \
    [ "$(npm config get prefix)" = /opt/node22 ]; \
    npm install -g --unsafe-perm n8n; \
    npm cache clean --force; \
    /opt/node22/bin/n8n --version

# draw.io（Electron 应用）。以 root 跑要 --no-sandbox，导出还要 xvfb，
# 这两件事由 cli_tools/bin/drawio 包装脚本顶掉。
RUN set -eux; \
    arch="$(dpkg --print-architecture)"; \
    ver=24.7.17; \
    curl -fsSL -o /tmp/drawio.deb \
      "https://github.com/jgraph/drawio-desktop/releases/download/v${ver}/drawio-${arch}-${ver}.deb"; \
    apt-get update; \
    apt-get install -y --no-install-recommends /tmp/drawio.deb; \
    rm -f /tmp/drawio.deb; \
    rm -rf /var/lib/apt/lists/*
