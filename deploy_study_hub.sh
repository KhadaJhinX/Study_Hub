#!/bin/bash
# Study_Hub 一键部署脚本（服务器端执行）
# 用法：cd /root && bash deploy_study_hub.sh study_hub_v1xx.tgz
set -euo pipefail

TARBALL="${1:?用法: bash deploy_study_hub.sh <部署包.tgz>}"
DEPLOY_DIR="/root/Study_Hub"
KEEP_DB_BAK=3 # 数据库自动备份最多保留几个（另有 before-multiuser 长期保留）

echo "═══ 1. 停旧容器（保留 data 卷）═══"
if [ -d "$DEPLOY_DIR" ]; then
	cd "$DEPLOY_DIR"
	docker compose down 2>/dev/null || true
	cd /root
	BACKUP="Study_Hub.bak.$(date +%Y%m%d%H%M%S)"
	mv "$DEPLOY_DIR" "$BACKUP"
	# 旧目录的 data 卷数据带到新目录，口令/进度不丢
	mkdir -p "$DEPLOY_DIR"
	[ -d "$BACKUP/data" ] && cp -r "$BACKUP/data/." "$DEPLOY_DIR/data/" 2>/dev/null || true
	echo "旧目录已备份为 $BACKUP"
	# 目录级备份只留最近 1 个，避免在 /root 累积
	ls -dt /root/Study_Hub.bak.* 2>/dev/null | tail -n +2 | xargs -r rm -rf
else
	mkdir -p "$DEPLOY_DIR"
fi

echo "═══ 2. 解包新代码 ═══"
cd /root
tar xzf "$TARBALL" -C "$DEPLOY_DIR"
echo "解包完成：$(ls "$DEPLOY_DIR" | tr '\n' ' ')"

echo "═══ 3. 清理数据库自动备份（保留最近 ${KEEP_DB_BAK} 个）═══"
if [ -d "$DEPLOY_DIR/data" ]; then
	(
		cd "$DEPLOY_DIR/data"
		ls -t study_hub.db.bak-* 2>/dev/null |
			grep -v "before-multiuser" |
			tail -n +$((KEEP_DB_BAK + 1)) |
			xargs -r rm -f
		echo "  当前保留：$(ls study_hub.db.bak-* 2>/dev/null | tr '\n' ' ')"
	)
fi

echo "═══ 4. 选宿主端口（默认 8001，被占则顺延）═══"
PORT="${STUDY_HUB_HOST_PORT:-8001}"
while ss -tlnp 2>/dev/null | grep -q ":${PORT} " || netstat -tlnp 2>/dev/null | grep -q ":${PORT} "; do
	echo "端口 $PORT 已被占用，尝试 $((PORT + 1))"
	PORT=$((PORT + 1))
done
echo "宿主端口：$PORT"
cd "$DEPLOY_DIR"
STUDY_HUB_HOST_PORT="$PORT" docker compose up -d --build

echo "═══ 5. 健康检查 ═══"
sleep 3
docker compose ps
PUBLIC_IP="${STUDY_HUB_PUBLIC_IP:-156.233.232.47}"
if curl -fsS -m 5 "http://127.0.0.1:${PORT}/api/health" >/dev/null 2>&1; then
	echo "✓ 部署成功 → http://${PUBLIC_IP}:${PORT}"
else
	echo "✗ 健康检查未过，看日志："
	docker compose logs --tail=30
	exit 1
fi
