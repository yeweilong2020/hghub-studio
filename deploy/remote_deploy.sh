#!/usr/bin/env bash
# 在飞牛 NAS 上执行：解包 -> 建目录 -> 构建并启动容器
# 用法：bash remote_deploy.sh /vol1/1000/docker/hghub-studio
set -euo pipefail

DIR="${1:?需要传入部署目录，例如 /vol1/1000/docker/hghub-studio}"
BUNDLE="${2:-bundle.tgz}"

cd "$DIR"

if [ -f "$BUNDLE" ]; then
  echo "[1/5] 解包 $BUNDLE"
  tar xzf "$BUNDLE"
  rm -f "$BUNDLE"
else
  echo "[1/5] 未找到 $BUNDLE，假定文件已就位"
fi

echo "[2/5] 初始化配置"
[ -f .env ] || cp .env.example .env
mkdir -p data media
chmod +x deploy.sh deploy/remote_deploy.sh 2>/dev/null || true

echo "[3/5] 检测 docker"
if docker info >/dev/null 2>&1; then
  DOCKER="docker"
elif sudo -n docker info >/dev/null 2>&1; then
  DOCKER="sudo -n docker"
else
  echo "错误：当前用户无权访问 docker，且 sudo 需要密码。"
  echo "请改用 root 登录，或用有 docker 权限的账号执行。" >&2
  exit 1
fi

if $DOCKER compose version >/dev/null 2>&1; then
  COMPOSE="$DOCKER compose"
elif command -v docker-compose >/dev/null 2>&1; then
  COMPOSE="docker-compose"
else
  echo "错误：未找到 docker compose。请在飞牛「Docker」应用里确认已安装 compose 插件。" >&2
  exit 1
fi
echo "  使用：$COMPOSE"

echo "[4/5] 构建镜像（首次约 3-8 分钟，取决于 NAS 性能和网络）"
$COMPOSE up -d --build

echo "[5/5] 状态"
sleep 3
$COMPOSE ps
echo
$COMPOSE logs --tail=30 studio 2>/dev/null || $COMPOSE logs --tail=30 || true
echo
PORT="$(grep -E '^WEB_PORT=' .env 2>/dev/null | cut -d= -f2)"
PORT="${PORT:-8080}"
echo "健康检查："
if $DOCKER exec hghub-studio curl -fsS http://127.0.0.1:8080/healthz >/dev/null 2>&1; then
  echo "  OK 容器内 /healthz 正常"
else
  echo "  WARN 容器内健康检查未通过，请查看上面的日志"
fi
echo
echo "部署完成：http://<NAS局域网IP>:${PORT}"
echo "目录：$DIR"
