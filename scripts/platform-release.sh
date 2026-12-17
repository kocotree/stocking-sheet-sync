#!/usr/bin/env bash
# 仅更新已上线服务。初次切换由值班人员按迁移手册完成。
set -euo pipefail
umask 077
image=${1:?missing image}
[[ "$image" =~ ^ghcr\.io/kocotree/stocking-sheet-sync@sha256:[0-9a-f]{64}$ ]]
mode=${2:-verify}
case "$mode" in
    verify|deploy) ;;
    *) echo "需要 verify 或 deploy" >&2; exit 2 ;;
esac
unset STOCK_SYNC_IMAGE
exec 9>.release.lock
flock -n 9
cleanup() {
    rm -f .candidate/release.env .candidate/compose.platform.yaml .candidate/scripts/platform-release.sh
    rmdir .candidate/scripts .candidate 2>/dev/null || true
}
trap cleanup EXIT

live=(docker compose --env-file release.env -f compose.platform.yaml --profile live)
if [[ -z "$("${live[@]}" ps -q --status running stocking-sheet-sync)" ]]; then
    echo "没有正在运行的新平台实例，禁止通过 CD 首次切换或恢复停机服务" >&2
    exit 1
fi
candidate=(docker compose --project-directory "$PWD" --env-file .candidate/release.env
           -f .candidate/compose.platform.yaml --profile live)
printf 'STOCK_SYNC_IMAGE=%s\n' "$image" >.candidate/release.env
"${candidate[@]}" config -q
docker pull "$image"
"${candidate[@]}" run --rm --no-deps -T check - <<'PY'
import os
import sys
import time

# 发布日志可公开读取，不打印运行账号、连接串或外部响应。
sys.excepthook = lambda *_: print("应用预检失败，请在服务器检查运行配置及数据库权限", file=sys.stderr)
from stocking_sheet_sync.infrastructure.postgres import database
from stocking_sheet_sync.services.monitor import monitor_recipient
from stocking_sheet_sync.settings import load_config, load_sales_config, load_layout_config
from pathlib import Path
cfg = load_config()
if os.getenv("MIGRATION_DATABASE_URL") or os.getenv("REDIS_URL"):
    raise SystemExit("运行环境配置不符合平台要求")
path = Path(cfg.config_path)
load_layout_config(path, load_sales_config(path))
recipient = monitor_recipient(cfg)
with database(cfg) as db:
    if db.health(recipient, time.time()-900) != (True, False, False):
        raise SystemExit("消费锁、队列或通知有异常，请先检查现网")
    active, busy = db.conn.execute(
        "SELECT EXISTS(SELECT FROM ss_jobs WHERE expires_at IS NULL), "
        "EXISTS(SELECT FROM ss_leases WHERE name=%s AND expires_at>now())",
        (cfg.state_prefix + ":lock:scan",),
    ).fetchone()
    if active or busy:
        raise SystemExit("有未完成的搬运，待空闲后再发布")
PY
if [[ "$mode" == verify ]]; then
    echo "候选镜像与状态库检查通过，线上服务保持原样"
    exit 0
fi
mkdir -p .previous
cp release.env compose.platform.yaml .previous/
start() {
    "${live[@]}" up -d --pull never --no-build --wait --wait-timeout 120
}
if mv .candidate/compose.platform.yaml compose.platform.yaml &&
    mv .candidate/release.env release.env && start; then
    echo "应用和巡检已启动"
else
    echo "发布失败，恢复同一平台的上一版镜像与配置" >&2
    cp .previous/release.env .previous/compose.platform.yaml ./
    start || echo "上一版也未能恢复，请立即检查服务" >&2
    exit 1
fi
