# 第 5 步 · 按改动选快套

在 backend 目录运行，按需只留相关的 @ 文件。pytest 8.3.4 已实测。聊天覆盖流式、模型收发、审批与轮次，记忆覆盖导入、近况、召回排名与夜间整理，工作区覆盖产物、Codex 对话、授权与提交。

```sh
.venv/bin/python -m pytest -q -p no:cacheprovider @tests/quick/chat.txt @tests/quick/memory.txt @tests/quick/workspace.txt
```

2026-12-16 三份合跑，312 项通过，40.51 秒，退出码 0。快套只做开发反馈，按实际变更补专项。公共夹具、进程恢复、迁移等跨模块行为不能靠快套验收。默认全量和历史专项入口保持原样，发布前仍需完整验证。
