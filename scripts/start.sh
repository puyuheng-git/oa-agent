#!/usr/bin/env bash
# 启动 OA LangGraph Agent。用法：
#   scripts/start.sh
#   HOST=0.0.0.0 PORT=9000 scripts/start.sh --build
#   OA_AGENT_ROLE=api PORT=8765 scripts/start.sh
#   OA_AGENT_ROLE=worker PORT=8766 scripts/start.sh
#   OA_AGENT_ROLE=wecom PORT=8767 scripts/start.sh
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
HOST="${HOST:-127.0.0.1}"
PORT="${PORT:-8765}"
export OA_AGENT_DATA_DIR="${OA_AGENT_DATA_DIR:-$ROOT/data}"
export OA_AGENT_ROLE="${OA_AGENT_ROLE:-all}"
BUILD=0
for arg in "$@"; do
  case "$arg" in
    --build) BUILD=1 ;;
    --role=*) OA_AGENT_ROLE="${arg#--role=}"; export OA_AGENT_ROLE ;;
    *) echo "未知参数：$arg" >&2; exit 2 ;;
  esac
done

case "$OA_AGENT_ROLE" in
  all|api|worker|wecom) ;;
  *) echo "无效 OA_AGENT_ROLE=$OA_AGENT_ROLE（允许 all|api|worker|wecom）" >&2; exit 2 ;;
esac

command -v uv >/dev/null || { echo "未找到 uv：请先安装 https://docs.astral.sh/uv/" >&2; exit 1; }
(cd "$ROOT/backend" && uv sync)

if [[ $BUILD == 1 || ! -f "$ROOT/frontend/dist/admin/index.html" ]]; then
  command -v npm >/dev/null || { echo "未找到 npm：请安装 Node.js 18+，或拷贝已构建的 frontend/dist" >&2; exit 1; }
  (cd "$ROOT/frontend" && npm ci && npm run build)
fi

cd "$ROOT/backend"
if [[ -f "$OA_AGENT_DATA_DIR/bootstrap.json" ]]; then
  echo "执行数据库迁移……"
  uv run alembic upgrade head
else
  echo "尚未安装：启动后访问 http://$HOST:$PORT/setup/ ，安装令牌在 $OA_AGENT_DATA_DIR/setup.token"
fi
echo "启动 Agent：http://$HOST:$PORT/  角色：$OA_AGENT_ROLE  数据目录：$OA_AGENT_DATA_DIR"
if [[ "$OA_AGENT_ROLE" != "all" ]]; then
  echo "多实例提示：需 Redis；且 OA_AGENT_CHECKPOINT_BACKEND=postgres + OA_AGENT_CHECKPOINT_URL"
fi
exec uv run uvicorn oa_agent.main:app --host "$HOST" --port "$PORT" --workers 1 --proxy-headers
