# 按改动选择快速回归

在 backend 目录使用 requirements-dev.txt 中的 pytest，可单独运行任一清单。

```bash
.venv/bin/python -m pytest -q -p no:cacheprovider @tests/quick/chat.txt @tests/quick/memory.txt @tests/quick/workspace.txt
```

- chat 覆盖流式消息、模型收发、审批恢复与轮次。
- memory 覆盖导入、用户近况、召回排序与夜间整理。
- workspace 覆盖旧接口退役、上传限制、人格工作室基础、修理区 Codex 对话、认证与提交。

从项目根目录运行 `bash scripts/smoke.sh` 可另测 API 与 Worker 进程重启恢复。发布前仍需完整回归，涉及历史升级器时另跑对应历史专项。

## 后端测试目录结构

- `backend/tests/` 顶层：现役核心功能测试、公共夹具（`conftest.py`、`suite_policy.py`）与本快速清单。
- `backend/tests/migrations/`：数据库版本升级测试（`test_upgrade_v*.py`）；其中 `v107`–`v132` 由 `suite_policy.py` 标记为历史专项，默认不执行，可加 `--historical-only` 或 `--include-historical` 运行。
- `backend/tests/studio/`：人格工作室、额度熔断与作品馆相关测试（`test_studio_*.py`）。
- `backend/tests/regressions/`：按审计轮次、日期、阶段或专项问题保留的回归测试。
