#!/bin/bash
# 前端发布前验收：单元测试、类型检查、隔离构建、浏览器验收。
#
#   bash scripts/frontend-accept.sh
#
# 与后端分片同一套证据口径：按完整提交号落盘，拒绝脏工作区、拒绝覆盖已有证据。
#   $LOG_DIR/frontend/<40 位提交号>/HEAD            提交号
#   $LOG_DIR/frontend/<40 位提交号>/worktree        开跑时工作区状态（零字节 = 干净）
#   $LOG_DIR/frontend/<40 位提交号>/HEAD-end        跑完后的提交号（必须与 HEAD 一致）
#   $LOG_DIR/frontend/<40 位提交号>/worktree-end    跑完后工作区状态（必须为零字节）
#   $LOG_DIR/frontend/<40 位提交号>/drift           0／1：跑完后版本或工作区是否变过
#   $LOG_DIR/frontend/<40 位提交号>/started／finished   UTC 时间
#   $LOG_DIR/frontend/<40 位提交号>/<stage>.log     原始输出
#   $LOG_DIR/frontend/<40 位提交号>/<stage>.exit    真实退出码
#   $LOG_DIR/frontend/<40 位提交号>/SUMMARY         各阶段退出码汇总
#   $LOG_DIR/frontend/<40 位提交号>/ABORTED         仅在准备阶段中途失败时出现（写哪一阶段、退出码）
#   $LOG_DIR/frontend/<40 位提交号>/screens/<stage>/  浏览器截图与各阶段 result.json
# 隔离构建产物落在 $LOG_DIR/dist/<40 位提交号>/，不碰 frontend/dist。
#
# 运行目录在开头**独占创建**（`mkdir`，不是 `mkdir -p`）：只要该提交下已存在任何
# 记录就拒绝——包括上次在单元测试阶段就失败、SUMMARY 还没写出来的那次。判据是
# 目录本身在不在，不是"有没有 SUMMARY"。
#
# 65 取不到提交号   68 环境缺失   70 工作区有未提交修改   73 该提交已有运行记录
# 72 跑完后版本或工作区变了（证据照留，判为无效）
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$SCRIPT_DIR/.." && pwd)"
FE="$REPO/frontend"
LOG_ROOT="${AEVORA_TEST_LOG_DIR:-/opt/Aevora-test-run/testlog}"

sha="$(git -C "$REPO" rev-parse HEAD 2>/dev/null)"
if ! [[ "$sha" =~ ^[0-9a-f]{40}$ ]]; then
  echo "取不到 40 位提交号（得到「$sha」）：验收证据必须对得上确定版本，拒绝继续" >&2
  exit 65
fi

dir="$LOG_ROOT/frontend/$sha"
dist="$LOG_ROOT/dist/$sha"

dirty="$(git -C "$REPO" status --porcelain)"
if [[ -n "$dirty" ]]; then
  printf '%s\n' "$dirty" >&2
  echo "工作区有未提交修改：验收证据必须对应一个确定的提交号，拒绝继续" >&2
  exit 70
fi

# 环境先查：缺 node_modules 就在动证据目录之前退出，免得留下一个"已存在"的空目录
# 把后面装好依赖后的重跑也堵死。
[[ -d "$FE/node_modules" ]] || { echo "缺 frontend/node_modules：先 npm --prefix frontend ci" >&2; exit 68; }

# 运行目录独占创建：已有任何记录就拒，哪怕上次只跑到单元测试、SUMMARY 都没生成。
# 先 `-e` 只为给出准确文案；真正的判据是 `mkdir` 本身必须成功（不覆盖未知目录）。
if [[ -e "$dir" ]]; then
  echo "提交 $sha 的前端验收运行目录已存在（$dir）：任何既有记录都不覆盖，含上次中途失败的那次" >&2
  echo "要重跑请先另存旧证据并移走该目录，或换一个提交号" >&2
  exit 73
fi
mkdir -p "$LOG_ROOT/frontend" 2>/dev/null || true
if ! mkdir "$dir" 2>/dev/null; then
  if [[ -e "$dir" ]]; then
    echo "提交 $sha 的前端验收运行目录已存在（$dir）：不覆盖" >&2
    exit 73
  fi
  echo "建不了本次运行目录：$dir" >&2
  exit 68
fi

printf '%s\n' "$sha" > "$dir/HEAD"
: > "$dir/worktree"
date -u +%Y-%m-%dT%H:%M:%SZ > "$dir/started"

export AEVORA_QA_DIST="$dist"
export AEVORA_DIST="$dist"
export CI=1
cd "$FE" || exit 68

run_stage() {
  local name="$1"
  shift
  AEVORA_QA_OUT="$dir/screens/$name" "$@" > "$dir/$name.log" 2>&1
  local code=$?
  printf '%s\n' "$code" > "$dir/$name.exit"
  return "$code"
}

# 中途失败也要让这堆冻结的证据自己说明白：留一个 ABORTED，写清哪个阶段、什么退出码。
# 目录已存在就拒绝重跑，所以这份说明是唯一入口，别让它只剩几个孤立日志。
abort() {
  printf '阶段 %s 失败（退出码 %s）：后续阶段未执行，本次运行已中止\n' "$1" "$2" > "$dir/ABORTED"
  date -u +%Y-%m-%dT%H:%M:%SZ > "$dir/finished"
}

# 准备阶段：后面的浏览器阶段依赖它们，失败即停。
for name in unit-api unit-markdown tsc; do
  case "$name" in
    unit-api) cmd=(npm run --silent test:api) ;;
    unit-markdown) cmd=(npm run --silent test:markdown) ;;
    tsc) cmd=(./node_modules/.bin/tsc --noEmit) ;;
  esac
  echo "--- $name"
  run_stage "$name" "${cmd[@]}"
  code=$?
  if (( code != 0 )); then
    abort "$name" "$code"
    echo "阶段 $name 失败（退出码 $code），日志 $dir/$name.log" >&2
    tail -20 "$dir/$name.log" >&2
    exit 1
  fi
  tail -2 "$dir/$name.log"
done

echo "--- build（隔离输出 $dist）"
rm -rf "$dist"
run_stage build npm run --silent build -- --outDir "$dist" --emptyOutDir
code=$?
if (( code != 0 )); then
  abort build "$code"
  echo "阶段 build 失败（退出码 $code），日志 $dir/build.log" >&2
  tail -20 "$dir/build.log" >&2
  exit 1
fi
echo "产物 $(du -sh "$dist" | cut -f1)  文件 $(find "$dist" -type f | wc -l)"

# 浏览器阶段互不依赖：全部跑完再汇总，避免一条挂掉掩盖其余结果。
BROWSER_STAGES=(
  browser-stream=stream
  browser-markdown=markdown
  browser-chat-layout=chat-layout
  browser-cache=cache
  browser-starcore=starcore
)
failed=0
for pair in "${BROWSER_STAGES[@]}"; do
  name="${pair%%=*}"
  target="${pair#*=}"
  echo "--- $name"
  run_stage "$name" npm run --silent "test:browser:$target"
  code=$?
  if (( code == 0 )); then
    echo "  通过（$(grep -c . "$dir/$name.log" 2>/dev/null || echo 0) 行输出）"
  else
    echo "  失败（退出码 $code），日志 $dir/$name.log" >&2
    tail -15 "$dir/$name.log" >&2
    failed=1
  fi
done

date -u +%Y-%m-%dT%H:%M:%SZ > "$dir/finished"

# 跑完之后再复核一次版本与工作区。开跑前那次只能证明"当时"干净；跑到一半改过源码
# 或切过版本，这份通过记录就不再对应确定版本，判为无效而不是悄悄算作通过。
end_sha="$(git -C "$REPO" rev-parse HEAD 2>/dev/null)"
end_dirty="$(git -C "$REPO" status --porcelain)"
printf '%s\n' "${end_sha:--}" > "$dir/HEAD-end"
if [[ -n "$end_dirty" ]]; then
  printf '%s\n' "$end_dirty" > "$dir/worktree-end"
else
  : > "$dir/worktree-end"
fi

drift=0
if [[ "$end_sha" != "$sha" ]]; then
  echo "跑完后提交号变了：开跑 $sha，结束 ${end_sha:-（取不到）}" >&2
  drift=1
fi
if [[ -n "$end_dirty" ]]; then
  printf '%s\n' "$end_dirty" >&2
  echo "跑完后工作区不再干净：验收途中文件被改动，结果对不上确定版本" >&2
  drift=1
fi
printf '%s\n' "$drift" > "$dir/drift"

{
  echo "提交 $sha"
  echo "跑完提交 ${end_sha:--}"
  echo "时间 $(cat "$dir/started") → $(cat "$dir/finished")"
  echo "隔离构建 $dist"
  if (( drift )); then
    echo "跑后复核：版本或工作区变了（drift=1），本次证据无效"
  else
    echo "跑后复核：提交号未变，工作区干净（drift=0）"
  fi
  for f in "$dir"/*.exit; do
    printf '%-22s exit=%s\n' "$(basename "$f" .exit)" "$(cat "$f")"
  done
} > "$dir/SUMMARY"
cat "$dir/SUMMARY"

if (( drift )); then
  echo "本次前端验收证据判为无效（exit 72）：恢复干净的 $sha 工作区后另开批次重跑" >&2
  exit 72
fi
exit "$failed"
