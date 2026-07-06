#!/usr/bin/env zsh
set -euo pipefail

ROOT_DIR="${OWQ_ROOT_DIR:-$(cd "$(dirname "$0")/.." && pwd)}"
cd "$ROOT_DIR"

RUNTIME_SECRET_FILE="${OWQ_SECRET_FILE:-}"
ENV_FILE="${OWQ_ENV_FILE:-deploy/public.env}"
if [[ -f "$ENV_FILE" ]]; then
  set -a
  source "$ENV_FILE"
  set +a
fi
if [[ -n "$RUNTIME_SECRET_FILE" ]]; then
  export OWQ_SECRET_FILE="$RUNTIME_SECRET_FILE"
fi

PYTHON="${PYTHON:-.venv/bin/python}"
DATA_SOURCE="${OWQ_MARKET_SOURCE:-tushare}"
REPORT_SOURCE="${OWQ_REPORT_SOURCE:-$DATA_SOURCE}"
DATA_ADJUST="${OWQ_MARKET_DATA_ADJUST:-none}"
APP_ADJUST="${OWQ_MARKET_APP_ADJUST:-none}"
REPORT_ADJUST="${OWQ_REPORT_ADJUST:-hfq}"
REPORT_MIN_CODES="${OWQ_REPORT_MIN_REPRESENTATIVE_CODES:-${OWQ_MARKET_MIN_REAL_CODES:-300}}"
UNIVERSE_MODE="${OWQ_MARKET_UNIVERSE_MODE:-representative}"
DATA_UNIVERSE_STATUS="${OWQ_MARKET_DATA_UNIVERSE_STATUS:-L}"
REPORT_UNIVERSE_STATUS="${OWQ_REPORT_UNIVERSE_STATUS:-all}"
MARKET_LIMIT="${OWQ_MARKET_LIMIT:-500}"
REPORT_MARKET_LIMIT="${OWQ_REPORT_MARKET_LIMIT:-$(( REPORT_MIN_CODES + 100 ))}"
PREDICTIONS_CSV="${OWQ_PREDICTIONS_CSV:-reports/predictions.csv}"
SYNC_DATA_FIRST="${OWQ_SYNC_DATA_FIRST:-0}"
SYNC_STOCKS="${OWQ_SYNC_STOCKS:-1}"
SYNC_REPORTS="${OWQ_SYNC_REPORTS:-1}"
SYNC_REPORT_DATA="${OWQ_SYNC_REPORT_DATA:-0}"
SYNC_PRUNE_AUDIT="${OWQ_SYNC_PRUNE_AUDIT:-1}"
SYNC_PRUNE_EMAIL_LOGIN="${OWQ_SYNC_PRUNE_EMAIL_LOGIN:-1}"
STRICT_READY="${OWQ_SYNC_STRICT_READY:-0}"
ALERT_WEBHOOK_URL="${OWQ_ALERT_WEBHOOK_URL:-}"
ALERT_ON_SUCCESS="${OWQ_ALERT_ON_SUCCESS:-0}"
ALERT_TIMEOUT="${OWQ_ALERT_TIMEOUT:-10}"

mkdir -p data data/backups data/logs
SECRET_FILE="${OWQ_SECRET_FILE:-data/app.secret}"
if [[ ! -s "$SECRET_FILE" ]]; then
  umask 077
  openssl rand -hex 32 > "$SECRET_FILE"
fi
chmod 600 "$SECRET_FILE"

export OWQ_ENV="${OWQ_ENV:-production}"
export OWQ_PUBLIC_BASE_URL="${OWQ_PUBLIC_BASE_URL:-https://quant.ourworlds.app}"
export OWQ_COOKIE_SECURE="${OWQ_COOKIE_SECURE:-1}"
export OWQ_SECRET="${OWQ_SECRET:-$(cat "$SECRET_FILE")}"
export OWQ_APP_DB="${OWQ_APP_DB:-data/app.sqlite}"
export OWQ_APP_BACKUP_DIR="${OWQ_APP_BACKUP_DIR:-data/backups}"
export OWQ_DB_PATH="${OWQ_DB_PATH:-data/market.duckdb}"
if [[ "$DATA_SOURCE" == "tushare" ]]; then
  export OWQ_SLEEP="${OWQ_SLEEP:-1.3}"
fi

if [[ "$SYNC_REPORTS" == "1" && "$REPORT_ADJUST" == "none" ]]; then
  print -u2 -- "拒绝执行:OWQ_REPORT_ADJUST=none 会用不复权价生成研究报告。请改用 hfq 或设置 OWQ_SYNC_REPORTS=0。"
  exit 2
fi

record_sync_status() {
  local sync_state="$1"
  local exit_code="${2:-0}"
  "$PYTHON" -m src.app.server \
    --record-market-sync-status "$sync_state" \
    --market-sync-exit-code "$exit_code" \
    --market-sync-message "deploy/sync-market-public.sh" >/dev/null 2>&1
}

notify_alert() {
  # 尽力而为的运维告警。仅在配置了 OWQ_ALERT_WEBHOOK_URL 时发送,永远不会让告警本身
  # 影响同步结果(短超时 + 末尾 || true)。载荷只含同步状态/退出码/主机名/时间戳,
  # 绝不包含任何密钥、环境变量或数据内容。默认只在失败时触发;OWQ_ALERT_ON_SUCCESS=1
  # 时成功也发。
  local alert_state="$1"
  local alert_exit="${2:-0}"
  if [[ -z "$ALERT_WEBHOOK_URL" ]]; then
    return 0
  fi
  if ! command -v curl >/dev/null 2>&1; then
    return 0
  fi
  local host_name ts payload
  host_name="$(hostname 2>/dev/null || echo unknown)"
  ts="$(date -u +%Y-%m-%dT%H:%M:%SZ 2>/dev/null || echo '')"
  # 用 json.dumps 生成载荷,主机名等字段含引号/特殊字符也不会拼出非法 JSON。
  payload="$("$PYTHON" -c 'import json, sys; print(json.dumps({"service": "owq-market-sync", "state": sys.argv[1], "exit_code": int(sys.argv[2]), "host": sys.argv[3], "at": sys.argv[4]}))' "$alert_state" "$alert_exit" "$host_name" "$ts" 2>/dev/null)" || return 0
  # webhook URL 常含鉴权 token,不能出现在 curl argv(对 ps 可见);改经 stdin 的
  # --config 传入。curl 配置的双引号字符串里反斜杠/双引号需转义,交给 python 处理。
  OWQ_ALERT_URL_STDIN="$ALERT_WEBHOOK_URL" "$PYTHON" -c 'import os; u = os.environ["OWQ_ALERT_URL_STDIN"]; print("url = \"" + u.replace("\\", "\\\\").replace("\"", "\\\"") + "\"")' 2>/dev/null \
    | curl -fsS --config - --max-time "$ALERT_TIMEOUT" -H 'Content-Type: application/json' \
        -X POST -d "$payload" >/dev/null 2>&1 || true
}

SYNC_SUCCESS_RECORDED=0

on_exit() {
  local exit_code="$?"
  # 轮转体积过大的运维日志。放在 EXIT trap 里保证同步失败时也会轮转,
  # 尽力而为,轮转失败绝不改变同步退出码。
  if [[ -x deploy/rotate-logs.sh ]]; then
    deploy/rotate-logs.sh || true
  fi
  if [[ "$exit_code" == "0" ]]; then
    if [[ "$SYNC_SUCCESS_RECORDED" != "1" ]]; then
      record_sync_status succeeded "$exit_code" || true
    fi
    if [[ "$ALERT_ON_SUCCESS" == "1" ]]; then
      notify_alert succeeded "$exit_code"
    fi
  else
    record_sync_status failed "$exit_code" || true
    notify_alert failed "$exit_code"
  fi
}

record_sync_status started 0 || true
trap on_exit EXIT

if [[ "$SYNC_DATA_FIRST" == "1" ]]; then
  "$PYTHON" -m src.data.cli init
  if [[ "$SYNC_STOCKS" == "1" ]]; then
    "$PYTHON" -m src.data.cli stocks --source "$DATA_SOURCE"
  fi
  "$PYTHON" -m src.data.cli daily \
    --source "$DATA_SOURCE" \
    --adjust "$DATA_ADJUST" \
    --start "${OWQ_START:-20180101}" \
    --status "$DATA_UNIVERSE_STATUS" \
    --universe-mode "$UNIVERSE_MODE" \
    --limit "$MARKET_LIMIT"
  if [[ "$SYNC_REPORTS" == "1" && "$SYNC_REPORT_DATA" == "1" && ( "$REPORT_ADJUST" != "$DATA_ADJUST" || "$REPORT_UNIVERSE_STATUS" != "$DATA_UNIVERSE_STATUS" ) ]]; then
    "$PYTHON" -m src.data.cli daily \
      --source "$REPORT_SOURCE" \
      --adjust "$REPORT_ADJUST" \
      --start "${OWQ_REPORT_START:-${OWQ_START:-20180101}}" \
      --status "$REPORT_UNIVERSE_STATUS" \
      --universe-mode "$UNIVERSE_MODE" \
      --limit "$REPORT_MARKET_LIMIT"
  fi
fi

"$PYTHON" -m src.app.server --backup-app-db
"$PYTHON" -m src.app.server \
  --sync-market \
  --market-adjust "$APP_ADJUST" \
  --market-limit "$MARKET_LIMIT" \
  --replace-market \
  --sync-only

if [[ "$SYNC_REPORTS" == "1" ]]; then
  "$PYTHON" -m src.research.real_data_report \
    --start "${OWQ_REPORT_START:-20230101}" \
    --adjust "$REPORT_ADJUST" \
    --top "${OWQ_REPORT_TOP:-20}" \
    --min-representative-codes "$REPORT_MIN_CODES" \
    --strict-representative-codes \
    --app-db "$OWQ_APP_DB" \
    --out "${OWQ_REPORT_OUT:-reports/real-data-report.md}" \
    --predictions-csv "$PREDICTIONS_CSV"

  "$PYTHON" -m src.data.cli daily \
    --source "$DATA_SOURCE" \
    --adjust "$APP_ADJUST" \
    --start "${OWQ_APP_MARKET_START:-${OWQ_START:-20180101}}" \
    --codes-csv "$PREDICTIONS_CSV"

  "$PYTHON" -m src.app.server \
    --sync-market \
    --market-adjust "$APP_ADJUST" \
    --market-limit "$MARKET_LIMIT" \
    --market-include-codes-csv "$PREDICTIONS_CSV" \
    --replace-market \
    --sync-only
fi

"$PYTHON" -m src.app.server --sqlite-maintenance

if [[ "$SYNC_PRUNE_AUDIT" == "1" ]]; then
  "$PYTHON" -m src.app.server --prune-audit-log
fi

if [[ "$SYNC_PRUNE_EMAIL_LOGIN" == "1" ]]; then
  "$PYTHON" -m src.app.server --prune-email-login-sessions
fi

if record_sync_status succeeded 0; then
  SYNC_SUCCESS_RECORDED=1
fi

if [[ "$STRICT_READY" == "1" ]]; then
  "$PYTHON" -m src.app.server --doctor-strict
else
  "$PYTHON" -m src.app.server --doctor || true
fi
