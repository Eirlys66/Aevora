#!/usr/bin/env bash
# 显式主机安装入口：默认 --check；--apply 会安装受限 socket／root-owned
# 封装和固定 runner 身份，移除旧 sudoers，并协调已有执行目录的父级权限。
# 不触碰会话文件内容；不在日常开发时运行 --apply。
# --uninstall 停止 socket 并移除安装入口，保留用户数据和用户账号。

set -euo pipefail

RUNNER_USER="aevora-runner"
EXEC_ROOT="/srv/aevora-env"
WRAPPER="/usr/local/bin/aevora-exec"
SUDOERS="/etc/sudoers.d/aevora-exec"
API_USER="aevora"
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
  [[ -f /etc/systemd/system/aevora-exec.socket ]] && say "受限执行 socket: 已安装" \
    || { say "受限执行 socket: 未安装"; problems=$((problems + 1)); }
  [[ ! -f "$SUDOERS" ]] || say "旧 sudoers 仍存在；发布新执行通道时应移除"
  id -nG "$API_USER" 2>/dev/null | tr ' ' '\n' | grep -qx "$RUNNER_USER" \
    && say "组关系: $API_USER 已在 $RUNNER_USER 组" \
    || say "组关系: $API_USER 不在 $RUNNER_USER 组（执行器文件工具不可用）"
  say "检查完成，缺失/异常项：$problems"
  return 0
}

uninstall() {
  say "== 卸载执行器主机变更（保留 $EXEC_ROOT 数据） =="
  systemctl disable --now aevora-exec.socket || true
  rm -f /etc/systemd/system/aevora-exec.socket /etc/systemd/system/aevora-exec@.service
  systemctl daemon-reload
  rm -f "$SUDOERS"
  rm -f "$WRAPPER"
  gpasswd -d "$API_USER" "$RUNNER_USER" >/dev/null 2>&1 || true
  say "已移除 sudoers 与封装；用户与目录保留（避免误删模型产物）"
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
  install -d -o root -g root -m 0755 /usr/local/lib/aevora
  install -o root -g root -m 0644 "$(dirname "$0")/aevora-exec-broker.py" /usr/local/lib/aevora/exec_broker.py
  install -o root -g root -m 0644 "$(dirname "$0")/aevora-stdio-exec.py" /usr/local/lib/aevora/stdio_exec.py
  install -o root -g root -m 0644 "$(dirname "$0")/../deploy/aevora-exec.socket" /etc/systemd/system/aevora-exec.socket
  install -o root -g root -m 0644 "$(dirname "$0")/../deploy/aevora-exec@.service" /etc/systemd/system/aevora-exec@.service
  rm -f "$SUDOERS"
  systemctl daemon-reload
  systemctl enable --now aevora-exec.socket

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
