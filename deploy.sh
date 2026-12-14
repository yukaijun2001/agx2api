#!/usr/bin/env bash
# agx2api 一键部署脚本
#
# 功能：
#   1. 首次运行：自动 clone 仓库到部署目录
#   2. 已存在仓库：自动 fetch + 快进到 origin/main（--force 可强制重置）
#   3. docker compose build + up -d
#   4. 等待 /healthz，输出 URL、Admin Token、API Key 和账号导入命令
#
# 用法：
#   ./deploy.sh                         # 在仓库内运行：拉最新代码并部署
#   ./deploy.sh --no-pull               # 用当前工作区代码部署（不拉取）
#   ./deploy.sh --dir /opt/agx2api      # 指定部署目录
#   ./deploy.sh --port 10007            # 指定宿主机端口
#   ./deploy.sh --force                 # 丢弃本地修改，强制对齐 origin/main
#   ./deploy.sh --no-cache              # Docker 无缓存构建
#   ./deploy.sh --down                  # 停止并移除容器
#
# 可用环境变量：
#   REPO_URL      默认 https://github.com/yukaijun2001/agx2api.git
#   BRANCH        默认 main
#   APP_DIR       部署目录
#   AGX_HOST_PORT 宿主机端口，默认 10007
#   AGX_ADMIN_TOKEN / AGX_PUBLIC_BASE_URL / AGX_ACCOUNT_CONCURRENCY 透传给容器

set -euo pipefail

REPO_URL="${REPO_URL:-https://github.com/yukaijun2001/agx2api.git}"
BRANCH="${BRANCH:-main}"
APP_DIR="${APP_DIR:-}"
HOST_PORT="${AGX_HOST_PORT:-10007}"
PORT_SET=0
DO_PULL=1
FORCE=0
NO_CACHE=0
NO_WAIT=0
DO_DOWN=0

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"

# ---------- 输出 ----------
if [ -t 1 ]; then
  C_RESET=$'\033[0m'; C_INFO=$'\033[1;36m'; C_OK=$'\033[1;32m'; C_WARN=$'\033[1;33m'; C_ERR=$'\033[1;31m'
else
  C_RESET=""; C_INFO=""; C_OK=""; C_WARN=""; C_ERR=""
fi
log()  { printf '%s[deploy]%s %s\n' "$C_INFO" "$C_RESET" "$*"; }
ok()   { printf '%s[deploy]%s %s\n' "$C_OK" "$C_RESET" "$*"; }
warn() { printf '%s[deploy]%s %s\n' "$C_WARN" "$C_RESET" "$*"; }
die()  { printf '%s[deploy]%s %s\n' "$C_ERR" "$C_RESET" "$*" >&2; exit 1; }

usage() {
  sed -n '2,24p' "$0" | sed 's/^# \{0,1\}//'
}

while [ $# -gt 0 ]; do
  case "$1" in
    --dir) APP_DIR="${2:-}"; shift 2 ;;
    --repo) REPO_URL="${2:-}"; shift 2 ;;
    --branch) BRANCH="${2:-}"; shift 2 ;;
    --port) HOST_PORT="${2:-}"; PORT_SET=1; shift 2 ;;
    --no-pull) DO_PULL=0; shift ;;
    --force) FORCE=1; shift ;;
    --no-cache) NO_CACHE=1; shift ;;
    --no-wait) NO_WAIT=1; shift ;;
    --down) DO_DOWN=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) die "未知参数: $1（使用 --help 查看用法）" ;;
  esac
done

[ -n "$REPO_URL" ] || die "REPO_URL 不能为空"
[ -n "$BRANCH" ] || die "BRANCH 不能为空"
[[ "$HOST_PORT" =~ ^[0-9]+$ ]] && [ "$HOST_PORT" -ge 1 ] && [ "$HOST_PORT" -le 65535 ] \
  || die "端口无效: $HOST_PORT"

# ---------- 依赖检查 ----------
need_cmd() { command -v "$1" >/dev/null 2>&1 || die "缺少命令: $1"; }
need_cmd git
need_cmd docker
need_cmd curl

if docker compose version >/dev/null 2>&1; then
  COMPOSE=(docker compose)
elif command -v docker-compose >/dev/null 2>&1; then
  COMPOSE=(docker-compose)
else
  die "未找到 Docker Compose v2（docker compose）或 docker-compose"
fi

docker info >/dev/null 2>&1 || die "Docker 守护进程未运行，请先启动 Docker"

# ---------- 确定部署目录 ----------
if [ -z "$APP_DIR" ]; then
  if [ -f "$SCRIPT_DIR/docker-compose.yml" ] && [ -f "$SCRIPT_DIR/Dockerfile" ]; then
    APP_DIR="$SCRIPT_DIR"
  elif [ -f "$PWD/docker-compose.yml" ] && [ -f "$PWD/Dockerfile" ]; then
    APP_DIR="$PWD"
  else
    APP_DIR="$PWD/agx2api"
  fi
fi
APP_DIR="$(cd -- "$(dirname -- "$APP_DIR")" 2>/dev/null && pwd)/$(basename -- "$APP_DIR")" 2>/dev/null || APP_DIR="$APP_DIR"

# ---------- 获取 / 更新代码 ----------
if [ ! -d "$APP_DIR" ]; then
  [ "$DO_PULL" -eq 1 ] || die "目录不存在且指定了 --no-pull: $APP_DIR"
  log "首次部署，clone $REPO_URL ($BRANCH) -> $APP_DIR"
  mkdir -p "$(dirname -- "$APP_DIR")"
  git clone --branch "$BRANCH" "$REPO_URL" "$APP_DIR"
elif [ ! -d "$APP_DIR/.git" ]; then
  if [ "$DO_PULL" -eq 1 ] && [ -z "$(ls -A "$APP_DIR" 2>/dev/null || true)" ]; then
    log "目录为空，clone $REPO_URL ($BRANCH) -> $APP_DIR"
    git clone --branch "$BRANCH" "$REPO_URL" "$APP_DIR"
  elif [ "$DO_PULL" -eq 1 ]; then
    die "$APP_DIR 已存在但不是 git 仓库；请清空该目录，或使用 --no-pull 直接部署当前文件"
  fi
fi

cd "$APP_DIR"

if [ "$DO_DOWN" -eq 1 ]; then
  log "停止并移除容器..."
  "${COMPOSE[@]}" down --remove-orphans
  ok "已停止。数据卷保留，可手动 docker volume rm agx_agx-data"
  exit 0
fi

if [ "$DO_PULL" -eq 1 ]; then
  [ -d .git ] || die "当前目录不是 git 仓库，无法拉取最新代码: $APP_DIR"
  if ! git remote get-url origin >/dev/null 2>&1; then
    log "未配置 origin，添加 $REPO_URL"
    git remote add origin "$REPO_URL"
  fi

  log "拉取 origin/$BRANCH ..."
  git fetch --prune origin "$BRANCH"

  if [ -n "$(git status --porcelain --untracked-files=no)" ]; then
    if [ "$FORCE" -eq 1 ]; then
      warn "工作区有未提交修改，--force：重置到 origin/$BRANCH"
      git reset --hard "origin/$BRANCH"
    else
      printf '\n检测到未提交的本地修改：\n'
      git status --short
      die "为避免覆盖你的修改，已停止。使用 --force 丢弃本地修改，或 --no-pull 直接部署当前代码。"
    fi
  else
    if ! git checkout "$BRANCH" >/dev/null 2>&1; then
      git checkout -B "$BRANCH" "origin/$BRANCH"
    fi
    if ! git merge --ff-only "origin/$BRANCH" >/dev/null 2>&1; then
      if [ "$FORCE" -eq 1 ]; then
        warn "无法快进，--force：重置到 origin/$BRANCH"
        git reset --hard "origin/$BRANCH"
      else
        die "无法快进到 origin/$BRANCH（本地分支可能已分叉）；使用 --force 强制重置。"
      fi
    fi
  fi
  ok "代码版本: $(git rev-parse --short HEAD) $(git log -1 --pretty=%s)"
else
  warn "跳过 git 更新（使用当前工作区代码）"
fi

[ -f Dockerfile ] || die "缺少 Dockerfile: $APP_DIR"
[ -f docker-compose.yml ] || die "缺少 docker-compose.yml: $APP_DIR"

# ---------- .env ----------
if [ ! -f .env ]; then
  if [ -f .env.example ]; then
    cp .env.example .env
    log "已从 .env.example 创建 .env"
  else
    printf 'AGX_HOST_PORT=%s\n' "$HOST_PORT" > .env
  fi
fi

if [ "$PORT_SET" -eq 1 ]; then
  tmp_env="$(mktemp)"
  grep -v '^AGX_HOST_PORT=' .env > "$tmp_env" 2>/dev/null || true
  printf 'AGX_HOST_PORT=%s\n' "$HOST_PORT" >> "$tmp_env"
  mv "$tmp_env" .env
fi

# .env 中的端口作为最终生效值（未通过 --port 指定时）
ENV_PORT="$(grep -E '^AGX_HOST_PORT=' .env 2>/dev/null | tail -1 | cut -d= -f2- | tr -d '[:space:]' || true)"
if [ -n "$ENV_PORT" ]; then
  HOST_PORT="$ENV_PORT"
fi
export AGX_HOST_PORT="$HOST_PORT"
chmod 600 .env 2>/dev/null || true

# ---------- 构建与启动 ----------
log "Docker Compose 构建并启动（宿主机端口 $HOST_PORT -> 容器 10007）..."
if [ "$NO_CACHE" -eq 1 ]; then
  "${COMPOSE[@]}" build --no-cache
  "${COMPOSE[@]}" up -d --remove-orphans
else
  "${COMPOSE[@]}" up -d --build --remove-orphans
fi

# ---------- 健康检查 ----------
if [ "$NO_WAIT" -eq 1 ]; then
  warn "跳过健康检查（--no-wait）"
else
  log "等待服务健康检查 http://127.0.0.1:$HOST_PORT/healthz ..."
  healthy=0
  for _ in $(seq 1 60); do
    if curl -fsS --max-time 2 "http://127.0.0.1:$HOST_PORT/healthz" >/dev/null 2>&1; then
      healthy=1
      break
    fi
    sleep 2
  done
  if [ "$healthy" -ne 1 ]; then
    printf '\n--- docker compose logs (tail 80) ---\n'
    "${COMPOSE[@]}" logs --tail=80 || true
    die "服务健康检查失败（端口 $HOST_PORT）"
  fi
fi

# ---------- 输出部署信息 ----------
BASE_URL="$(grep -E '^AGX_PUBLIC_BASE_URL=' .env 2>/dev/null | tail -1 | cut -d= -f2- | tr -d '[:space:]' || true)"
if [ -z "$BASE_URL" ]; then
  BASE_URL="http://127.0.0.1:$HOST_PORT"
fi

ADMIN_TOKEN="$("${COMPOSE[@]}" exec -T agx2api python3 -m server_gateway admin-token 2>/dev/null | tr -d '\r\n' || true)"
KEYS_JSON="$("${COMPOSE[@]}" exec -T agx2api python3 -m server_gateway key list 2>/dev/null || true)"
KEY_COUNT="$(printf '%s' "$KEYS_JSON" | grep -o '"id"[[:space:]]*:' | wc -l | tr -d '[:space:]')"
KEY_COUNT="${KEY_COUNT:-0}"

NEW_API_KEY=""
if [ "$KEY_COUNT" = "0" ]; then
  KEY_CREATE_JSON="$("${COMPOSE[@]}" exec -T agx2api python3 -m server_gateway key create --name default 2>/dev/null || true)"
  NEW_API_KEY="$(printf '%s' "$KEY_CREATE_JSON" | sed -n 's/.*"api_key"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' | head -1)"
fi

printf '\n'
printf '%s\n' "================================================================================"
ok "agx2api 部署完成"
printf '%s\n' "================================================================================"
printf '  URL              : %s\n' "$BASE_URL"
printf '  OpenAI Base URL  : %s/v1\n' "$BASE_URL"
printf '  Anthropic Base   : %s\n' "$BASE_URL"
printf '  Admin Token      : %s\n' "${ADMIN_TOKEN:-<读取失败，运行 docker compose exec agx2api python3 -m server_gateway admin-token>}"
if [ -n "$NEW_API_KEY" ]; then
  printf '  API Key          : %s   <-- 本次新生成，请立即保存\n' "$NEW_API_KEY"
elif [ "$KEY_COUNT" != "0" ]; then
  PREVIEWS="$(printf '%s' "$KEYS_JSON" | sed -n 's/.*"key_masked"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' | head -5 | tr '\n' ',' | sed 's/,$//; s/,/, /g')"
  printf '  API Key          : 已存在 %s 个（%s）\n' "$KEY_COUNT" "$PREVIEWS"
  printf '                     新建 Key: %s exec -T agx2api python3 -m server_gateway key create --name client-a\n' "${COMPOSE[*]}"
else
  printf '  API Key          : <创建失败，运行 docker compose exec agx2api python3 -m server_gateway key create --name default>\n'
fi
if "${COMPOSE[@]}" ps --status running --services 2>/dev/null | grep -qx 'cookie-keeper'; then
  printf '  Cookie 保活      : 已启动（每 %s 秒巡检）\n' "${KEEPER_INTERVAL_SECONDS:-900}"
else
  printf '  Cookie 保活      : 未启动（可运行 docker compose up -d cookie-keeper）\n'
fi
printf '\n'
printf '  导入 Gemini 网页端账号：\n'
printf '    docker cp cookie.txt agx2api:/tmp/cookie.txt\n'
printf '    %s exec -T agx2api python3 -m server_gateway account import --file /tmp/cookie.txt --label account-1\n' "${COMPOSE[*]}"
printf '\n'
printf '  查看状态：\n'
printf '    %s ps\n' "${COMPOSE[*]}"
printf '    curl http://127.0.0.1:%s/healthz\n' "$HOST_PORT"
printf '%s\n' "================================================================================"

"${COMPOSE[@]}" ps
