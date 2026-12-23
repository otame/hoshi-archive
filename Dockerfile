FROM node:26-bookworm-slim AS ui
WORKDIR /build
COPY frontend/package*.json ./
RUN npm ci --no-audit --no-fund
COPY frontend/ ./
RUN npm run build

# uv 只用来装依赖，最终镜像里不带。单独写成一个阶段，Dependabot 才会跟着升级它的版本。
FROM ghcr.io/astral-sh/uv:0.14.0 AS uv

# 在和最终镜像相同的基础镜像里，按 uv.lock 把运行时依赖装进 /app/.venv。
FROM python:3.14-slim-bookworm AS deps
# 用镜像自带的 Python，不让 uv 另外下载解释器；装的时候顺便编译字节码（运行时不写 .pyc）。
ENV UV_PYTHON_DOWNLOADS=never UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy
WORKDIR /app
# unrar2-cffi（解 RAR 字幕包）在 PyPI 上只有 x86_64 的 Linux 轮子，arm64 镜像要从源码编译它。
# 编译器只装在这个阶段，不进最终镜像。
ARG TARGETARCH
RUN if [ "$TARGETARCH" != "amd64" ]; then \
      apt-get update && apt-get install -y --no-install-recommends build-essential && rm -rf /var/lib/apt/lists/*; \
    fi
COPY --from=uv /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-cache

# 只有依赖文件的一层，发布时导出成 arm64 的应用内更新依赖包（见 release.yml），不进最终镜像。
FROM scratch AS vendor
COPY --from=deps /app/.venv/lib/python3.14/site-packages/ /

FROM python:3.14-slim-bookworm
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 ANIMEBD_STATE=/state ANIMEBD_MEDIA_DIR=/data \
    HOSHI_INSTALL_METHOD=docker
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY --from=deps /app/.venv .venv
# 之后的 python（启动命令、健康检查、docker exec）都是装了依赖的这个环境。
ENV PATH="/app/.venv/bin:$PATH"
# 应用内更新按 uv.lock 判断新版本的依赖和镜像自带的是否一致。
COPY uv.lock ./
COPY backend/ backend/
RUN if [ "$(head -c 15 backend/catalog/data/bangumi.sqlite3)" != "SQLite format 3" ]; then \
      echo "backend/catalog/data/bangumi.sqlite3 不是 SQLite 文件（多半是 Git LFS 指针）：请安装 git-lfs 后运行 git lfs pull" >&2; exit 1; fi
COPY --from=ui /build/dist/ frontend/dist/
COPY entrypoint.sh /usr/local/bin/hoshi-entrypoint
RUN chmod 755 /usr/local/bin/hoshi-entrypoint && chmod -R a+rX /app
EXPOSE 8787
HEALTHCHECK --interval=30s --timeout=8s --start-period=30s --retries=3 CMD ["python","-m","backend.healthcheck"]
ENTRYPOINT ["hoshi-entrypoint"]
# 引导器是 PID 1：转发停止信号，应用内更新时只换它的子进程。
CMD ["python","-m","backend.launcher"]
