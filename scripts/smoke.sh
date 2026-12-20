#!/usr/bin/env bash
# 端到端冒烟：临时目录 + 临时端口，跑完即关。
# 不写 /opt/Aevora/data，不留常驻进程。
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT/backend"

PORT="${AEVORA_SMOKE_PORT:-18099}"
BASE="http://127.0.0.1:${PORT}/api"
TMP="$(mktemp -d /tmp/aevora-smoke.XXXXXX)"

export AEVORA_ROOT="$TMP"
export AEVORA_DB_PATH="$TMP/data/aevora.db"
export AEVORA_PROJECTS_DIR="$TMP/projects"
export AEVORA_ARTIFACTS_DIR="$TMP/artifacts"
export AEVORA_FRONTEND_DIST="$TMP/no-frontend"
export AEVORA_API_PORT="$PORT"
export AEVORA_OWNER_TIMEZONE="Asia/Shanghai"
# 把上传上限压到 1 KiB：这样冒烟里能真的撞一次 413，
# 而不必生成 25 MiB 的测试文件。
export AEVORA_MAX_UPLOAD_BYTES=1024

.venv/bin/python -c "
from app.config import get_settings
from app.db import init_db
s = get_settings(); s.ensure_dirs(); init_db(s.db_path)
print('DB:', s.db_path)
"

.venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port "$PORT" --log-level warning \
  >"$TMP/uvicorn.log" 2>&1 &
API_PID=$!
cleanup() {
  kill "$API_PID" 2>/dev/null || true
  wait "$API_PID" 2>/dev/null || true
  rm -rf "$TMP"
  echo "已清理临时目录与进程"
}
trap cleanup EXIT

for _ in $(seq 1 60); do
  if curl -fsS "$BASE/health" >/dev/null 2>&1; then break; fi
  sleep 0.25
done

json() { .venv/bin/python -c "import json,sys;d=json.load(sys.stdin);print(d$1)"; }

echo "── 1. health ──"
curl -fsS "$BASE/health" | json '["status"]'

echo "── 2. meta 边界 ──"
curl -fsS "$BASE/meta" | json '["release"]'

echo "── 3. 创建项目 ──"
PRJ="$(curl -fsS -X POST "$BASE/projects" -H 'Content-Type: application/json' \
  -d '{"name":"smoke","goal":"端到端冒烟"}')"
PRJ_ID="$(echo "$PRJ" | json '["id"]')"
echo "project=$PRJ_ID root=$(echo "$PRJ" | json '["work_root"]')"

echo "── 4. 创建任务（初始 discussion）──"
TASK="$(curl -fsS -X POST "$BASE/projects/$PRJ_ID/tasks" -H 'Content-Type: application/json' \
  -d '{"title":"冒烟任务","goal":"验证链路","done_criteria":"有作业"}')"
TASK_ID="$(echo "$TASK" | json '["id"]')"
echo "task=$TASK_ID phase=$(echo "$TASK" | json '["phase"]')"

echo "── 5. 讨论阶段发消息 ──"
curl -fsS -X POST "$BASE/tasks/$TASK_ID/messages" -H 'Content-Type: application/json' \
  -d '{"content":"先在讨论阶段说一句","role":"user"}' >/dev/null
echo "phase=$(curl -fsS "$BASE/tasks/$TASK_ID" | json '["phase"]')  (期望 discussion，且无作业)"

echo "── 6. 提交提案 ──"
PROP="$(curl -fsS -X POST "$BASE/tasks/$TASK_ID/proposals" -H 'Content-Type: application/json' \
  -d '{"goal":"在项目目录内创建 README","scope":"只写 README.md","capabilities":["read_project_files","write_project_files"],"done_criteria":"README 存在","risk_notes":"无"}')"
PROP_ID="$(echo "$PROP" | json '["id"]')"
echo "proposal v$(echo "$PROP" | json '["version"]') digest $(echo "$PROP" | json '["digest"]')" | cut -c1-100

echo "── 7. 勾选默认同意（每日确认前置）──"
CONSENT="$(curl -fsS -X POST "$BASE/proposals/$PROP_ID/default-consent")"
AUTH_ID="$(echo "$CONSENT" | json '["authorization"]["id"]')"
echo "covered=$(echo "$CONSENT" | json '["covered_capabilities"]') excluded=$(echo "$CONSENT" | json '["excluded_high_risk"]')"

echo "── 8. 角色越权：公共消息接口只收 user ──"
CODE="$(curl -s -o /dev/null -w '%{http_code}' -X POST "$BASE/tasks/$TASK_ID/messages" \
  -H 'Content-Type: application/json' -d '{"content":"冒充助手绕过确认","role":"assistant"}')"
echo "role=assistant → HTTP $CODE  (期望 422：客户端不能伪造消息角色)"
CODE="$(curl -s -o /dev/null -w '%{http_code}' -X POST "$BASE/tasks/$TASK_ID/messages" \
  -H 'Content-Type: application/json' -d '{"content":"冒充系统","role":"system"}')"
echo "role=system    → HTTP $CODE  (期望 422)"

echo "── 9. 每日首次确认：不带凭据应被 409 拦下 ──"
CODE="$(curl -s -o /tmp/aevora-ack.json -w '%{http_code}' -X POST "$BASE/tasks/$TASK_ID/messages" \
  -H 'Content-Type: application/json' -d '{"content":"默认同意后半句话","role":"user"}')"
echo "HTTP=$CODE  code=$(json '["error"]["code"]' < /tmp/aevora-ack.json)"
MSG_COUNT="$(curl -fsS "$BASE/tasks/$TASK_ID/messages" | json '["messages"].__len__()')"
echo "消息条数=$MSG_COUNT  (期望仍为 1：被拦下的消息没有落库)"

echo "── 10. 带凭据发送（今日确认落点）──"
ACK_AUTH="$(curl -fsS -X POST "$BASE/tasks/$TASK_ID/messages" -H 'Content-Type: application/json' \
  -d "{\"content\":\"今日确认后发送\",\"role\":\"user\",\"daily_ack_authorization_id\":\"$AUTH_ID\"}" \
  | json '["daily_ack_auth"]')"
echo "daily_ack_auth=$ACK_AUTH  (期望等于 $AUTH_ID)"

echo "── 11. 全局每日一次：换任务当天不再弹 ──"
TASK2="$(curl -fsS -X POST "$BASE/projects/$PRJ_ID/tasks" -H 'Content-Type: application/json' \
  -d '{"title":"第二个任务","goal":"验证每日确认是全局的"}')"
TASK2_ID="$(echo "$TASK2" | json '["id"]')"
PROP2="$(curl -fsS -X POST "$BASE/tasks/$TASK2_ID/proposals" -H 'Content-Type: application/json' \
  -d '{"goal":"第二个任务的方案","capabilities":["read_project_files"]}')"
curl -fsS -X POST "$BASE/proposals/$(echo "$PROP2" | json '["id"]')/default-consent" >/dev/null
CODE="$(curl -s -o /dev/null -w '%{http_code}' -X POST "$BASE/tasks/$TASK2_ID/messages" \
  -H 'Content-Type: application/json' -d '{"content":"任务二今天第一条","role":"user"}')"
echo "任务二首发 → HTTP $CODE  (期望 201：同一天不再弹)"

echo "── 11b. 任务详情的 daily_ack 是全局状态 ──"
curl -fsS "$BASE/tasks/$TASK2_ID" | .venv/bin/python -c "
import json, sys
d = json.load(sys.stdin)['daily_ack']
print('scope=%s day=%s confirmed=%s' % (d['scope'], d['day'], d['confirmed']))
assert d['scope'] == 'global', d
assert d['confirmed'] is True, d
print('OK 任务二的详情里也能看到「今天已确认」')
"

echo "── 12. 确认提案（原子：授权 + 作业）──"
CONF="$(curl -fsS -X POST "$BASE/proposals/$PROP_ID/confirm")"
echo "job=$(echo "$CONF" | json '["job"]["id"]') status=$(echo "$CONF" | json '["job"]["status"]') auth=$(echo "$CONF" | json '["authorization"]["kind"]')"
echo "task phase=$(curl -fsS "$BASE/tasks/$TASK_ID" | json '["phase"]')"

echo "── 13. Worker 领取（应停在 not_implemented，不执行任何代码）──"
.venv/bin/python -m worker.main --once --log-level WARNING >/dev/null 2>&1
JOB_STATUS="$(curl -fsS "$BASE/tasks/$TASK_ID/jobs" | json '["jobs"][0]["status"]')"
echo "job status=$JOB_STATUS"
echo "项目目录内容：$(find "$AEVORA_PROJECTS_DIR/smoke" -type f | wc -l) 个文件  (期望 0：没有执行任何东西)"

echo "── 14. 事件时间线 ──"
curl -fsS "$BASE/events?task_id=$TASK_ID&limit=100" | .venv/bin/python -c "
import json,sys
events = json.load(sys.stdin)['events']
print(f'共 {len(events)} 条，seq 单调：{[e[\"seq\"] for e in events]}')
print('类型：', ', '.join(sorted({e['type'] for e in events})))
"

echo "── 15. 全局每日确认记录只有一行 ──"
.venv/bin/python -c "
import sqlite3, os
conn = sqlite3.connect(os.environ['AEVORA_DB_PATH'])
print('daily_acks 行数 =', conn.execute('SELECT COUNT(*) FROM daily_acks').fetchone()[0], '(期望 1)')
print('scope 字段     =', conn.execute('SELECT authorization_id FROM daily_acks').fetchone()[0])
"

echo "── 16. 前端未构建时的兜底 ──"
CODE="$(curl -s -o /dev/null -w '%{http_code}' "http://127.0.0.1:$PORT/")"
echo "GET / → HTTP $CODE（503 表示前端未构建，提示信息已就绪）"

echo "── 17. 上传产物（task 级，服务端生成存储路径）──"
printf 'hello artifact %s\n' "$(date -Is)" > "$TMP/upload.txt"
UP="$(curl -fsS -X POST "$BASE/projects/$PRJ_ID/artifacts" \
  -F "file=@$TMP/upload.txt;type=text/plain" -F "task_id=$TASK_ID")"
ART_ID="$(echo "$UP" | json '["id"]')"
REL="$(echo "$UP" | json '["rel_path"]')"
echo "artifact=$ART_ID size=$(echo "$UP" | json '["size_bytes"]') content_type=$(echo "$UP" | json '["content_type"]')"
echo "rel_path=$REL"
echo "库里没有绝对路径：$(echo "$UP" | .venv/bin/python -c "import json,sys;d=json.load(sys.stdin);print('storage_path' not in d)")"
echo "落盘 sha256：$(sha256sum "$AEVORA_ARTIFACTS_DIR/smoke/$REL" | cut -d' ' -f1)"
echo "记录 sha256：$(echo "$UP" | json '["sha256"]')"

echo "── 18. 穿越文件名应被拒 ──"
CODE="$(curl -s -o "$TMP/bad.json" -w '%{http_code}' -X POST "$BASE/projects/$PRJ_ID/artifacts" \
  -F "file=@$TMP/upload.txt;filename=../evil.txt" -F "task_id=$TASK_ID")"
echo "filename=../evil.txt → HTTP $CODE code=$(json '["error"]["code"]' < "$TMP/bad.json")  (期望 422)"
test ! -e "$TMP/evil.txt" && echo "产物目录之外没有落盘文件"

echo "── 19. 列表与下载（强制附件）──"
echo "任务产物数=$(curl -fsS "$BASE/tasks/$TASK_ID/artifacts" | json '["artifacts"].__len__()')"
curl -fsS -D "$TMP/headers.txt" -o "$TMP/downloaded.txt" "$BASE/artifacts/$ART_ID/download"
echo "content-type: $(grep -i '^content-type' "$TMP/headers.txt" | tr -d '\r')"
echo "content-disposition: $(grep -i '^content-disposition' "$TMP/headers.txt" | tr -d '\r')"
cmp -s "$TMP/upload.txt" "$TMP/downloaded.txt" && echo "下载内容与原文件一致" || echo "下载内容不一致（失败）"

echo "── 20. 超限上传应被 413 拒 ──"
head -c 4096 /dev/urandom > "$TMP/big.bin"
CODE="$(curl -s -o "$TMP/big.json" -w '%{http_code}' -X POST "$BASE/projects/$PRJ_ID/artifacts" \
  -F "file=@$TMP/big.bin" -F "task_id=$TASK_ID")"
echo "4096 字节 / 上限 1024 → HTTP $CODE code=$(json '["error"]["code"]' < "$TMP/big.json")  (期望 413)"
echo "失败上传未留下临时文件：$(find "$AEVORA_ARTIFACTS_DIR" -name '*.part' | wc -l) 个 .part"
echo "产物记录数仍为：$(curl -fsS "$BASE/tasks/$TASK_ID/artifacts" | json '["artifacts"].__len__()')"

echo "── 冒烟结束 ──"
