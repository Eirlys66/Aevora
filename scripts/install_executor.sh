#!/usr/bin/env bash
# 显式主机安装入口：默认 --check；--apply 会安装受限 socket／root-owned
# 封装和固定 runner 身份，移除旧 sudoers，并协调已有执行目录的父级权限。
# 不触碰会话文件内容；不在日常开发时运行 --apply。
# --uninstall 停止 socket 并移除安装入口，保留用户数据和用户账号。
#
# 所有绝对路径都可由环境变量覆盖，默认值就是生产值。目的是让同一份脚本能在
# 独立命名空间（-test 实例）完整跑一遍 --apply，而不是把首次执行留到发布窗口：
#   AEVORA_EXEC_ROOT / AEVORA_EXEC_WRAPPER / AEVORA_EXEC_LIB / AEVORA_CONF_DIR
#   AEVORA_UNIT_DIR / AEVORA_UNIT_STEM / AEVORA_SUDOERS / AEVORA_MEDIA_ROOT
# 覆盖了任一默认值时，脚本会把差异写进 unit 的 Environment=，broker 才能读到。

set -euo pipefail

RUNNER_USER="aevora-runner"
EXEC_ROOT="${AEVORA_EXEC_ROOT:-/srv/aevora-env}"
WRAPPER="${AEVORA_EXEC_WRAPPER:-/usr/local/bin/aevora-exec}"
LIB_DIR="${AEVORA_EXEC_LIB:-/usr/local/lib/aevora}"
CONF_DIR="${AEVORA_CONF_DIR:-/etc/aevora}"
UNIT_DIR="${AEVORA_UNIT_DIR:-/etc/systemd/system}"
UNIT_STEM="${AEVORA_UNIT_STEM:-aevora-exec}"
MEDIA_ROOT="${AEVORA_MEDIA_ROOT:-/opt/Aevora/data/daily/media}"
FS_BOOTSTRAP="$LIB_DIR/fs_exec.py"
RO_CONF="$CONF_DIR/exec-ro-mounts.conf"
INSPECT_CONF="$CONF_DIR/inspect.conf"
SUDOERS="${AEVORA_SUDOERS:-/etc/sudoers.d/aevora-exec}"
API_USER="ubuntu"
MODE="${1:---check}"

say() { printf '%s\n' "$*"; }
die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

[[ $EUID -eq 0 ]] || die "需要 root 执行"

check() {
  local problems=0
  id "$RUNNER_USER" >/dev/null 2>&1 && say "用户 $RUNNER_USER: 已存在" \
    || { say "用户 $RUNNER_USER: 缺失"; problems=$((problems + 1)); }
  if [[ -d "$EXEC_ROOT" ]]; then
    say "目录 $EXEC_ROOT: $(stat -c '%U:%G %a' "$EXEC_ROOT")"
  else
    say "目录 $EXEC_ROOT: 缺失"; problems=$((problems + 1))
  fi
  [[ -x "$WRAPPER" ]] && say "封装 $WRAPPER: $(stat -c '%U:%G %a' "$WRAPPER")" \
    || { say "封装 $WRAPPER: 缺失"; problems=$((problems + 1)); }
  [[ -f "$UNIT_DIR/$UNIT_STEM.socket" ]] && say "受限执行 socket: 已安装（$UNIT_STEM.socket）" \
    || { say "受限执行 socket: 未安装"; problems=$((problems + 1)); }
  [[ -f "$FS_BOOTSTRAP" ]] && say "文件操作实现 $FS_BOOTSTRAP: 已安装" \
    || { say "文件操作实现 $FS_BOOTSTRAP: 缺失"; problems=$((problems + 1)); }
  if [[ -f "$RO_CONF" ]]; then
    local entries
    entries=$(grep -cvE '^[[:space:]]*(#|$)' "$RO_CONF" || true)
    say "只读白名单 $RO_CONF: $(stat -c '%U:%G %a' "$RO_CONF")，$entries 条有效项"
    [[ $(stat -c '%u' "$RO_CONF") -eq 0 ]] || { say "只读白名单不是 root 拥有，拒绝加载"; problems=$((problems + 1)); }
  else
    say "只读白名单 $RO_CONF: 缺失（执行器会拒绝启动）"; problems=$((problems + 1))
  fi
  if [[ -f "$INSPECT_CONF" ]]; then
    say "只读查询白名单 $INSPECT_CONF: $(stat -c '%U:%G %a' "$INSPECT_CONF")，$(grep -cE '^service ' "$INSPECT_CONF" || true) 个服务 / $(grep -cE '^log ' "$INSPECT_CONF" || true) 个日志源"
    [[ $(stat -c '%u' "$INSPECT_CONF") -eq 0 ]] || { say "只读查询白名单不是 root 拥有，broker 会忽略"; problems=$((problems + 1)); }
  else
    say "只读查询白名单 $INSPECT_CONF: 缺失（inspect_host_status 将全部拒绝）"
  fi
  [[ ! -f "$SUDOERS" ]] || say "旧 sudoers 仍存在；发布新执行通道时应移除"
  id -nG "$API_USER" 2>/dev/null | tr ' ' '\n' | grep -qx "$RUNNER_USER" \
    && say "组关系: $API_USER 已在 $RUNNER_USER 组" \
    || say "组关系: $API_USER 不在 $RUNNER_USER 组（执行器文件工具不可用）"
  say "检查完成，缺失/异常项：$problems"
  return 0
}

uninstall() {
  say "== 卸载执行器主机变更（保留 $EXEC_ROOT 数据） =="
  systemctl disable --now "$UNIT_STEM.socket" || true
  rm -f "$UNIT_DIR/$UNIT_STEM.socket" "$UNIT_DIR/$UNIT_STEM@.service"
  systemctl daemon-reload
  rm -f "$SUDOERS"
  rm -f "$WRAPPER"
  rm -f "$FS_BOOTSTRAP"
  rm -rf "$LIB_DIR/__pycache__"
  # 演练/隔离实例与正式实例共用 aevora-runner 组：卸载演练实例不能顺手把
  # ubuntu 从组里摘掉，那会改到正式执行器依赖的权限。只有默认命名空间才动。
  if [[ "$UNIT_STEM" == aevora-exec && "$EXEC_ROOT" == /srv/aevora-env ]]; then
    gpasswd -d "$API_USER" "$RUNNER_USER" >/dev/null 2>&1 || true
    say "已移除 sudoers、封装与文件操作实现；白名单 $RO_CONF / $INSPECT_CONF 与用户/目录保留"
  else
    say "非默认命名空间：保留共享用户 $RUNNER_USER 与 $API_USER 的组关系"
    say "已移除本站安装的 sudoers、封装、文件操作实现与两个 unit；白名单与目录保留"
  fi
  say "如需彻底清理：userdel $RUNNER_USER && rm -rf $EXEC_ROOT"
}

apply() {
  say "== 1. 用户 $RUNNER_USER =="
  if id "$RUNNER_USER" >/dev/null 2>&1; then
    say "已存在，跳过"
  else
    useradd --system --create-home --home-dir "$EXEC_ROOT" \
      --shell /usr/sbin/nologin "$RUNNER_USER"
    say "已创建"
  fi

  say "== 2. 目录 $EXEC_ROOT =="
  install -d -o "$API_USER" -g "$RUNNER_USER" -m 2750 "$EXEC_ROOT"
  chmod 2750 "$EXEC_ROOT"
  # Only directory metadata is reconciled; no content is removed or rewritten.
  while IFS= read -r -d '' persona; do
    chown "$API_USER:$RUNNER_USER" "$persona"
    chmod 2750 "$persona"
    while IFS= read -r -d '' session; do
      chown "$API_USER:$RUNNER_USER" "$session"
      chmod 2770 "$session"
    done < <(find "$persona" -mindepth 1 -maxdepth 1 -type d -print0)
  done < <(find "$EXEC_ROOT" -mindepth 1 -maxdepth 1 -type d -print0)
  say "owner=$(stat -c '%U:%G' "$EXEC_ROOT") mode=$(stat -c '%a' "$EXEC_ROOT")"

  say "== 3. 封装 $WRAPPER =="
  [[ -f "$(dirname "$0")/aevora-exec" ]] || die "同目录下找不到 aevora-exec"
  install -o root -g root -m 0755 "$(dirname "$0")/aevora-exec" "$WRAPPER"
  say "已安装"

  say "== 4. 受限执行 socket（API 保持 NoNewPrivileges） =="
  install -d -o root -g root -m 0755 "$LIB_DIR"
  install -o root -g root -m 0644 "$(dirname "$0")/aevora-exec-broker.py" "$LIB_DIR/exec_broker.py"
  install -o root -g root -m 0644 "$(dirname "$0")/aevora-stdio-exec.py" "$LIB_DIR/stdio_exec.py"
  install -o root -g root -m 0644 "$(dirname "$0")/aevora-fs-exec.py" "$FS_BOOTSTRAP"
  # 白名单只在缺失时安装：现场可能已按项目裁剪过，不能每次 apply 覆盖回去。
  install -d -o root -g root -m 0755 "$CONF_DIR"
  for pair in "exec-ro-mounts.conf:$RO_CONF" "inspect.conf:$INSPECT_CONF"; do
    template="${pair%%:*}"; target="${pair#*:}"
    if [[ -f "$target" ]]; then
      say "已存在 ${target}，保留现场版本（模板：$(dirname "$0")/../deploy/${template}）"
    else
      install -o root -g root -m 0644 "$(dirname "$0")/../deploy/${template}" "$target"
      say "已安装 ${target}"
    fi
  done
  # unit 模板里的路径与单元名前缀按当前命名空间改写；默认值下改写结果与模板一致。
  esc() { printf '%s' "$1" | sed 's/[&|\\]/\\\\&/g'; }
  install -o root -g root -m 0644 "$(dirname "$0")/../deploy/aevora-exec.socket" "$UNIT_DIR/$UNIT_STEM.socket"
  install -o root -g root -m 0644 "$(dirname "$0")/../deploy/aevora-exec@.service" "$UNIT_DIR/$UNIT_STEM@.service"
  for unit in "$UNIT_DIR/$UNIT_STEM.socket" "$UNIT_DIR/$UNIT_STEM@.service"; do
    sed -i -e "s|/usr/local/lib/aevora|$(esc "$LIB_DIR")|g" \
           -e "s|/etc/aevora|$(esc "$CONF_DIR")|g" \
           -e "s|aevora-exec|$(esc "$UNIT_STEM")|g" "$unit"
  done
  # 非默认命名空间下 broker 的默认路径都指向生产，必须在 unit 里显式覆盖。
  if [[ "$EXEC_ROOT" != /srv/aevora-env || "$WRAPPER" != /usr/local/bin/aevora-exec \
        || "$LIB_DIR" != /usr/local/lib/aevora || "$CONF_DIR" != /etc/aevora \
        || "$MEDIA_ROOT" != /opt/Aevora/data/daily/media ]]; then
    {
      printf '\n# 演练/隔离实例：broker 与 wrapper 的默认路径指向生产，这里显式覆盖。\n'
      printf '[Service]\n'
      printf 'Environment=AEVORA_EXEC_ROOT=%s\n' "$EXEC_ROOT"
      printf 'Environment=AEVORA_EXEC_WRAPPER=%s\n' "$WRAPPER"
      printf 'Environment=AEVORA_EXEC_STDIO=%s\n' "$LIB_DIR/stdio_exec.py"
      printf 'Environment=AEVORA_EXEC_FS=%s\n' "$FS_BOOTSTRAP"
      printf 'Environment=AEVORA_RO_CONF=%s\n' "$RO_CONF"
      printf 'Environment=AEVORA_INSPECT_CONF=%s\n' "$INSPECT_CONF"
      printf 'Environment=AEVORA_MEDIA_ROOT=%s\n' "$MEDIA_ROOT"
      printf 'Environment=AEVORA_EXEC_USER=%s\n' "$RUNNER_USER"
    } >> "$UNIT_DIR/$UNIT_STEM@.service"
    say "已写入非默认命名空间的环境覆盖"
  fi
  rm -f "$SUDOERS"
  systemctl daemon-reload
  systemctl enable --now "$UNIT_STEM.socket"

  say "== 5. 组关系 =="
  if id -nG "$API_USER" | tr ' ' '\n' | grep -qx "$RUNNER_USER"; then
    say "$API_USER 已在组内，跳过"
  else
    usermod -aG "$RUNNER_USER" "$API_USER"
    say "已加入；需要重启 aevora-api 才生效"
  fi

  say ""
  say "完成。发布时按部署文档对齐 schema、API 单元及组权限后再启用执行器。"
  say "API/Worker 保持 NoNewPrivileges=true；不再通过 sudo 调用执行器。"
}

case "$MODE" in
  --check) check ;;
  --uninstall) uninstall ;;
  --apply|"") apply ;;
  *) die "未知参数：$MODE" ;;
esac
