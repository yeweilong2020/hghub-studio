#!/usr/bin/env bash
# 从本机把工程推到飞牛 NAS 并启动容器
#
# 用法：
#   ./deploy.sh --host 192.168.1.50 --user admin --dir /vol1/1000/docker/hghub-studio
#   ./deploy.sh --host 192.168.1.50 --user admin --key ~/.ssh/fnos_ed25519
#   SSH_PASSWORD=xxx ./deploy.sh --host 192.168.1.50 --user admin
#
# 环境变量：NAS_HOST NAS_USER NAS_PORT SSH_KEY SSH_PASSWORD REMOTE_DIR
set -euo pipefail

HOST="${NAS_HOST:-}"
USER_NAME="${NAS_USER:-}"
PORT="${NAS_PORT:-22}"
KEY="${SSH_KEY:-}"
REMOTE_DIR="${REMOTE_DIR:-/vol1/1000/docker/hghub-studio}"

while [ $# -gt 0 ]; do
  case "$1" in
    --host) HOST="$2"; shift 2 ;;
    --user) USER_NAME="$2"; shift 2 ;;
    --port) PORT="$2"; shift 2 ;;
    --dir)  REMOTE_DIR="$2"; shift 2 ;;
    --key)  KEY="$2"; shift 2 ;;
    -h|--help) sed -n '2,10p' "$0"; exit 0 ;;
    *) echo "未知参数：$1" >&2; exit 2 ;;
  esac
done

if [ -z "$HOST" ] || [ -z "$USER_NAME" ]; then
  echo "缺少参数：--host <NAS地址> --user <SSH用户名>" >&2
  exit 2
fi

SRC="$(cd "$(dirname "$0")" && pwd)"
BUNDLE="$(mktemp -t hghub-XXXXXX).tgz"
ASKPASS=""
cleanup() { rm -f "$BUNDLE" "${ASKPASS:-}"; }
trap cleanup EXIT

SSH_OPTS=(-o StrictHostKeyChecking=accept-new -o ConnectTimeout=10 -o ServerAliveInterval=15 -p "$PORT")
SCP_OPTS=(-o StrictHostKeyChecking=accept-new -o ConnectTimeout=10 -P "$PORT")
[ -n "$KEY" ] && { SSH_OPTS+=(-i "$KEY"); SCP_OPTS+=(-i "$KEY"); }

# 密码认证：优先 sshpass，没有则用 OpenSSH 的 SSH_ASKPASS_REQUIRE=force
if [ -n "${SSH_PASSWORD:-}" ]; then
  if command -v sshpass >/dev/null 2>&1; then
    SSH=(sshpass -p "$SSH_PASSWORD" ssh "${SSH_OPTS[@]}")
    SCP=(sshpass -p "$SSH_PASSWORD" scp "${SCP_OPTS[@]}")
  else
    ASKPASS="$(mktemp -t askpass-XXXXXX)"
    printf '#!/bin/sh\nprintf "%%s\\n" "$NAS_SSH_PASS"\n' > "$ASKPASS"
    chmod 700 "$ASKPASS"
    export NAS_SSH_PASS="$SSH_PASSWORD" SSH_ASKPASS="$ASKPASS" SSH_ASKPASS_REQUIRE=force DISPLAY="${DISPLAY:-:0}"
    SSH=(ssh "${SSH_OPTS[@]}")
    SCP=(scp "${SCP_OPTS[@]}")
    echo "使用密码认证（askpass 模式），仅本次会话有效"
  fi
else
  SSH=(ssh "${SSH_OPTS[@]}")
  SCP=(scp "${SCP_OPTS[@]}")
fi

echo "[0/4] 连通性检查 $USER_NAME@$HOST:$PORT"
"${SSH[@]}" "$USER_NAME@$HOST" "echo connected: \$(hostname) \$(uname -m)" || {
  echo "SSH 连接失败：确认 NAS 已开启 SSH（飞牛：设置 → 终端与 SSH）、端口、账号密码/密钥正确。" >&2
  exit 1
}

echo "[1/4] 打包本地工程"
tar czf "$BUNDLE" -C "$SRC" \
  --exclude=.venv --exclude=preview --exclude=__pycache__ \
  --exclude=data --exclude=media --exclude=.env \
  --exclude='*.pyc' --exclude=.git .
echo "  $(du -h "$BUNDLE" | cut -f1)"

echo "[2/4] 上传到 $REMOTE_DIR"
"${SSH[@]}" "$USER_NAME@$HOST" "mkdir -p '$REMOTE_DIR/deploy'"
"${SCP[@]}" "$BUNDLE" "$USER_NAME@$HOST:$REMOTE_DIR/bundle.tgz"
"${SCP[@]}" "$SRC/deploy/remote_deploy.sh" "$USER_NAME@$HOST:$REMOTE_DIR/deploy/remote_deploy.sh"

echo "[3/4] 构建并启动容器（首次 3-8 分钟）"
"${SSH[@]}" "$USER_NAME@$HOST" "bash '$REMOTE_DIR/deploy/remote_deploy.sh' '$REMOTE_DIR' bundle.tgz"

echo "[4/4] 完成。浏览器打开 http://$HOST:8080"
