# 按改动选择快速回归

在 backend 目录使用 requirements-dev.txt 中的 pytest，可单独运行任一清单。

```bash
.venv/bin/python -m pytest -q -p no:cacheprovider @tests/quick/chat.txt @tests/quick/memory.txt @tests/quick/workspace.txt
```

- chat 覆盖流式消息、模型收发、审批恢复与轮次。
- memory 覆盖导入、用户近况、召回排序与夜间整理。
- workspace 覆盖旧接口退役、上传限制、人格工作室基础、修理区 Codex 对话、认证与提交。

从项目根目录运行 `bash scripts/smoke.sh` 可另测 API 与 Worker 进程重启恢复。发布前仍需完整回归，涉及历史升级器时另跑对应历史专项。
