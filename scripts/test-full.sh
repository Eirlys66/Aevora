#!/bin/bash
# 后端全量测试分片入口：A／B 两片必须来自同一批次（同一个完整提交号）。
#
#   bash scripts/test-full.sh a        # 前半
#   bash scripts/test-full.sh b        # 后半
#   bash scripts/test-full.sh verify   # 校验两片同版本、无重叠、并集等于该提交的全量文件
#
# 证据按提交号分目录落盘，写入前先查、写完不覆盖：
#   $LOG_DIR/<40 位提交号>/HEAD               批次提交号
#   $LOG_DIR/<40 位提交号>/part-a.head        本片开跑时的提交号
#   $LOG_DIR/<40 位提交号>/part-a.worktree    本片开跑时的工作区状态（必须为空）
#   $LOG_DIR/<40 位提交号>/part-a.head-end    本片跑完后的提交号（必须与开跑一致）
#   $LOG_DIR/<40 位提交号>/part-a.worktree-end 跑完后的工作区状态（必须为空）
#   $LOG_DIR/<40 位提交号>/part-a.drift       0／1：跑完后版本或工作区是否变过
#   $LOG_DIR/<40 位提交号>/part-a.files       本片文件清单
#   $LOG_DIR/<40 位提交号>/part-a.log         原始输出
#   $LOG_DIR/<40 位提交号>/part-a.exit        本片最终退出码
#   …… b 片同构；另记 .started／.finished（UTC 时间）
#
# 开跑前与跑完后各判一次版本与工作区：开跑前干净只说明"当时"干净，测试途中改过
# 源码或切过版本时，这份通过记录就不再对应一个确定版本，本片判为无效（退出码 72）。
#
# 拒绝继续，且不写任何证据：
#   64 参数错误   65 取不到 40 位提交号   66 批次不存在   67 提交号不在本仓库
#   70 工作区有未提交修改   71 批次已固定为别的提交号（不同版本不能混批次）
#   73 该片证据已存在（不覆盖）
# 本片跑完才发现不可信（证据照留、判无效）：
#   72 跑完后提交号变了或工作区不干净
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$SCRIPT_DIR/.." && pwd)"
BACKEND="$REPO/backend"
LOG_ROOT="${AEVORA_TEST_LOG_DIR:-/opt/Aevora-test-run/testlog}"
PYTHON="${AEVORA_TEST_PYTHON:-$BACKEND/.venv/bin/python}"

part="${1:-}"
case "$part" in
  a | b | verify) ;;
  *)
    printf '用法：%s a|b|verify\n' "${BASH_SOURCE[0]}" >&2
    exit 64
    ;;
esac

sha="$(git -C "$REPO" rev-parse HEAD 2>/dev/null)"
if ! [[ "$sha" =~ ^[0-9a-f]{40}$ ]]; then
  echo "取不到 40 位提交号（得到「$sha」）：证据必须对得上确定版本，拒绝继续" >&2
  exit 65
fi

# 分片和 verify 共用提交中的递归清单。是否执行历史节点仍由 pytest 的 suite_policy 决定。
if ! manifest="$(git -C "$REPO" -c core.quotePath=false ls-tree -r --name-only "$sha" -- backend/tests |
    sed -n 's#^backend/##p' | grep -E '^tests/(.*/)?test_[^/]*\.py$' | sort)"; then
  echo "无法生成 $sha 的后端测试文件清单，拒绝继续" >&2
  exit 68
fi

# 默认一批 = 一个提交号；AEVORA_TEST_BATCH 只改标签，真伪仍由 HEAD 比对判定。
batch="${AEVORA_TEST_BATCH:-$sha}"
dir="$LOG_ROOT/$batch"

count_passed() {
  local log="$1"
  grep -Eo '[0-9]+ passed' "$log" 2>/dev/null | tail -1 | grep -Eo '[0-9]+' || true
}
count_skipped() {
  local log="$1"
  grep -Eo '[0-9]+ skipped' "$log" 2>/dev/null | tail -1 | grep -Eo '[0-9]+' || true
}

if [[ "$part" == verify ]]; then
  [[ -f "$dir/HEAD" ]] || { echo "批次目录不存在或缺 HEAD：$dir" >&2; exit 66; }
  git -C "$REPO" cat-file -e "$sha^{commit}" 2>/dev/null \
    || { echo "提交 $sha 不在本仓库，无法核对文件全量" >&2; exit 67; }

  bad=0
  recorded="$(cat "$dir/HEAD")"
  [[ "$recorded" == "$sha" ]] \
    || { echo "批次 HEAD（$recorded）与当前提交（$sha）不一致" >&2; bad=1; }

  for p in a b; do
    # 文件齐不齐要逐项查：`-s` 在文件不存在时也返回假，早先只查内容不看存在性，
    # 于是删掉工作区记录（或整批没记过）也能通过校验。
    missing=""
    for suffix in head worktree head-end worktree-end drift files log exit; do
      [[ -f "$dir/part-$p.$suffix" ]] || missing="$missing part-$p.$suffix"
    done
    if [[ -n "$missing" ]]; then
      echo "缺 part-$p 的证据文件：$missing" >&2
      echo "  工作区记录（.worktree／.worktree-end）缺失同样算缺——没有它就没法证明这一片对应确定版本" >&2
      bad=1
      continue
    fi
    if [[ "$(cat "$dir/part-$p.head")" != "$recorded" ]]; then
      echo "part-$p 记录的是 $(cat "$dir/part-$p.head")，与批次 $recorded 不一致：不同版本混进来了" >&2
      bad=1
    fi
    if [[ -s "$dir/part-$p.worktree" ]]; then
      echo "part-$p 记录的工作区不干净：" >&2
      sed 's/^/    /' "$dir/part-$p.worktree" >&2
      bad=1
    fi
    if [[ "$(cat "$dir/part-$p.head-end")" != "$recorded" ]]; then
      echo "part-$p 跑完后的提交号是 $(cat "$dir/part-$p.head-end")，不是 $recorded：测试途中换过版本" >&2
      bad=1
    fi
    if [[ -s "$dir/part-$p.worktree-end" ]]; then
      echo "part-$p 跑完后的工作区不干净：" >&2
      sed 's/^/    /' "$dir/part-$p.worktree-end" >&2
      bad=1
    fi
    if [[ "$(cat "$dir/part-$p.drift")" != 0 ]]; then
      echo "part-$p 被标记为跑后状态漂移（drift=$(cat "$dir/part-$p.drift")），结果不可信" >&2
      bad=1
    fi
    code="$(cat "$dir/part-$p.exit")"
    [[ "$code" == 0 ]] || { echo "part-$p 退出码是 $code，不是 0" >&2; bad=1; }
  done

  if [[ "$bad" == 0 ]]; then
    overlap="$(comm -12 <(sort "$dir/part-a.files") <(sort "$dir/part-b.files") | wc -l)"
    union_diff="$(comm -3 <(sort "$dir/part-a.files" "$dir/part-b.files") \
      <(printf '%s\n' "$manifest") | wc -l)"
    [[ "$overlap" == 0 ]] || { echo "A／B 有 $overlap 个文件重叠" >&2; bad=1; }
    [[ "$union_diff" == 0 ]] || { echo "并集与 $recorded 的全量文件有 $union_diff 行差异" >&2; bad=1; }
  fi

  if [[ "$bad" != 0 ]]; then
    echo "校验未通过：这批证据不能作为全量结果" >&2
    exit 1
  fi

  pa="$(count_passed "$dir/part-a.log")"
  pb="$(count_passed "$dir/part-b.log")"
  sa="$(count_skipped "$dir/part-a.log")"
  sb="$(count_skipped "$dir/part-b.log")"
  echo "批次 $recorded（两片跑前／跑后工作区均干净、提交号未变，退出码均 0）"
  echo "  片 A：${pa:-?} passed，${sa:-0} skipped，文件 $(wc -l < "$dir/part-a.files")"
  echo "  片 B：${pb:-?} passed，${sb:-0} skipped，文件 $(wc -l < "$dir/part-b.files")"
  echo "  重叠 0，并集与提交中 tests 下递归收集的 test_*.py 一致"
  echo "  合计：$(( ${pa:-0} + ${pb:-0} )) passed，$(( ${sa:-0} + ${sb:-0} )) skipped"
  exit 0
fi

dirty="$(git -C "$REPO" status --porcelain)"
if [[ -n "$dirty" ]]; then
  printf '%s\n' "$dirty" >&2
  echo "工作区有未提交修改：分片证据必须对应一个确定的提交号，拒绝继续" >&2
  exit 70
fi

if [[ -f "$dir/HEAD" ]]; then
  recorded="$(cat "$dir/HEAD")"
  if [[ "$recorded" != "$sha" ]]; then
    echo "批次 $batch 已固定为 $recorded，当前工作区是 $sha：不同版本不能混进同一批证据，拒绝继续" >&2
    exit 71
  fi
fi

if [[ -e "$dir/part-$part.log" || -e "$dir/part-$part.exit" || -e "$dir/part-$part.files" ]]; then
  echo "批次 $batch 的 $part 片证据已存在（$dir/part-$part.*）：不覆盖；要重跑请换提交号或先另存旧证据" >&2
  exit 73
fi

mkdir -p "$dir"
[[ -f "$dir/HEAD" ]] || printf '%s\n' "$sha" > "$dir/HEAD"

cd "$BACKEND" || exit 68
mapfile -t files <<< "$manifest"
total=${#files[@]}
half=$(( (total + 1) / 2 ))
if [[ "$part" == a ]]; then
  sel=("${files[@]:0:$half}")
else
  sel=("${files[@]:$half}")
fi

printf '%s\n' "$sha" > "$dir/part-$part.head"
# 空状态要写成零字节：一个换行会让 verify 的 -s 判定成"工作区不干净"。
if [[ -n "$dirty" ]]; then
  printf '%s\n' "$dirty" > "$dir/part-$part.worktree"
else
  : > "$dir/part-$part.worktree"
fi
printf '%s\n' "${sel[@]}" > "$dir/part-$part.files"
date -u +%Y-%m-%dT%H:%M:%SZ > "$dir/part-$part.started"

set -o noclobber
"$PYTHON" -m pytest "${sel[@]}" -q -p no:cacheprovider --tb=short \
  > "$dir/part-$part.log" 2>&1
code=$?
set +o noclobber

date -u +%Y-%m-%dT%H:%M:%SZ > "$dir/part-$part.finished"

# 跑完之后再复核一次版本与工作区。开跑前那次只能证明"当时"干净；测试过程中改过
# 源码、切过版本时，这份通过记录就不再对应确定版本，必须自己判死，不能等 verify。
end_sha="$(git -C "$REPO" rev-parse HEAD 2>/dev/null)"
end_dirty="$(git -C "$REPO" status --porcelain)"
printf '%s\n' "${end_sha:--}" > "$dir/part-$part.head-end"
if [[ -n "$end_dirty" ]]; then
  printf '%s\n' "$end_dirty" > "$dir/part-$part.worktree-end"
else
  : > "$dir/part-$part.worktree-end"
fi

drift=0
if [[ "$end_sha" != "$sha" ]]; then
  echo "跑完后提交号变了：开跑 $sha，结束 ${end_sha:-（取不到）}——这一片不能算 $sha 的结果" >&2
  drift=1
fi
if [[ -n "$end_dirty" ]]; then
  printf '%s\n' "$end_dirty" >&2
  echo "跑完后工作区不再干净：测试途中文件被改动，通过记录对不上确定版本" >&2
  drift=1
fi
printf '%s\n' "$drift" > "$dir/part-$part.drift"
if (( drift )); then
  code=72
  echo "本片证据判为无效（exit 72）：恢复干净的 $sha 工作区后另开批次重跑，不要复用这批" >&2
fi
printf '%s\n' "$code" > "$dir/part-$part.exit"

echo "批次 $sha  part=$part  文件 ${#sel[@]}/$total  exit=$code  证据 $dir"
tail -2 "$dir/part-$part.log"
exit "$code"
