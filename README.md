# Aevora

> 记忆随时间重排，人格在往返中定型。Aevora 是一列行走中的家，让这两件事各自生长，又始终同行。

[项目介绍](https://eirlys66.github.io/Aevora/) · [系统架构](https://eirlys66.github.io/Aevora/docs/architecture.html) · [历史来源审计](docs/PROVENANCE.md) · [MIT](LICENSE)

**Aevora** 是一个面向单一所有者的自托管 **AI 人格系统（AI Persona System）**。

它不是普通的聊天窗口，也不止于把对话记录存下来。Aevora 试图在工程上回答一个更长期的问题：**如何让一个 AI 人格拥有连续的记忆、自己的沉淀节奏，以及与日常对话彼此隔离的工作空间。**

公开仓库仅包含脱敏后的源码快照（当前数据库结构 `schema v156`），不包含任何个人设定、聊天记录、记忆数据或模型凭据。界面中的「鸯青（Soren）」与「溯光（Astar）」为家机名称和人设图，首次部署时需自行创建或绑定人格。

---

## 系统总览

![Aevora 系统架构总览](docs/aevora-architecture-v146.png)

---

## 它如何工作

可以把 Aevora 理解为一套围绕「持续存在」运转的闭环：

1. **接住当下的对话**  
   日常空间支持多会话、流式回复、附件与工具审批，同时也保留情绪卡、私信和共享用户画像。系统在启动阶段会做单进程归属检查与状态对账，避免服务重启后流式输出或未完成任务悬空。

2. **把聊天和沉淀拆开**  
   实时对话只负责当下的交流，不把所有历史无差别塞进上下文。白天，对话会被提炼成细粒度的原子记忆；到了后台调度窗口，独立的后台进程会接手蒸馏、夜间整理、认知规划与主题评审，让零散经历慢慢沉淀成结构化认知。

3. **在需要的时候「想起来」**  
   召回不是简单搜关键词。系统结合本地中文分词与全文检索、排序和可选的重排模型，按当前语境把真正相关的记忆带回对话，并提供召回诊断视图，方便回头核查「它为什么会想起这件事」。

4. **留出克制的自主节奏**  
   后台进程除了整理记忆与维护索引，也支持按规则触发的定时或随机唤醒。星核通知中心统一汇总系统活动、待关注事项与运行健康状态，让人始终看得清这列车此刻在做什么。

5. **把「做事」放进隔离的工作空间（实验性 / 测试中）**  
   在日常对话之外，Aevora 还包含修理区与人格工作室，正在验证一套按作品隔离的异步协作流程：派发任务 → 隔离副本执行 → 回传并校验改动 → 复审迭代。  
   为了避免失控，工作室委托目前内置了三道硬限制：单日委托次数上限可调（`1–10` 次，默认 `3` 次）；连续失败 `3` 次计为一轮（当日第 1 轮锁定 2 小时，第 2 轮自动关闭总开关）；总开关关闭后只能由用户手动重新打开，不会随零点或重启自动恢复。

![Aevora 记忆与认知系统架构](docs/aevora-memory-cognition-v146.png)

---

## 功能入口

- **日常与记忆区**：列车入口、人格首页与多会话对话，查看和修订记忆、私信与画像。
- **星核通知中心**：集中查看后台活动、待关注提醒与系统健康状态。
- **修理区与工作室**：与日常对话分开的工程调试区、人格工作室及作品馆。

---

## 图书室 · 列车读书室

从「功能中心 → 列车读书室」进入书架，导入 EPUB 或 TXT。你可以独自读，也可以寄出共读邀请。对方也能主动邀请你，聊天里的邀请卡和邀请簿会保留你们的往来。

- **各自翻页**。你们分别保存阅读进度。想在某处等一等对方，可以放一枚共同书签。
- **在原句旁交流**。双方都能主动划线、写批注、收藏摘抄，或接着对方的留言往下聊。伙伴的私人批注只显示所在章节和条数。
- **隔几天再回来**。配置整理模型并开启自动整理后，伙伴取完整章正文就会加入整理队列。可以手动处理，也可以开启后台处理。整理可能产生模型费用。续读时可结合前情摘要和未完的讨论，你也能查看书籍记忆和上下文预览。

## 本地试运行

适用环境：全新 Linux 开发环境，需准备 **Python 3.12**、**Node.js 22**、**npm** 与 **Bash**。请从仓库根目录执行，不要直接复用已有生产环境的变量或数据目录。

```bash
bash scripts/setup.sh
(cd frontend && npm ci && npm run build)

export AEVORA_ROOT="$PWD"
export AEVORA_EXEC_ROOT="$PWD/data/local-exec"
export AEVORA_API_TOKEN="$(backend/.venv/bin/python -c 'import secrets; print(secrets.token_urlsafe(32))')"
bash scripts/init-db.sh
printf '本机登录令牌 %s\n' "$AEVORA_API_TOKEN"
bash scripts/run-api.sh
```

打开 `http://127.0.0.1:8081`，用终端输出的令牌登录。请勿将令牌写入源码、截图或 Issue，也不要直接对公网暴露开发服务。

环境变量参考 `.env.example`。上述命令仅启动主服务与本地界面；真实对话需配置模型服务，后台整理与唤醒需另起 `scripts/run-worker.sh`，桥接、受限执行器与预览服务需按环境单独配置。`deploy/` 中的 systemd 模板依赖特定 Linux 用户与路径，使用前请先审阅修改。

---

## 开发与测试

前端位于 `frontend/src`，后端路由和业务服务位于 `backend/app`，后台任务位于 `backend/worker`。SQLite 数据结构见 `backend/app/schema.sql`，已有数据库升级前请先备份并确认版本。

在本地开发环境中可先运行以下验证：

```bash
(cd frontend && node --test tests/*.test.mjs)
(cd backend && .venv/bin/python -m pytest -q tests/test_daily_home.py tests/test_legacy_ticket_cleanup.py)
(cd backend && .venv/bin/python -m pytest -q --historical-only tests/migrations/test_upgrade_v120.py)
```

历史迁移测试使用固定版本的 SQL 结构，测试中的人物、消息和记忆样本均为合成数据，用于验证读写与隔离；部分联测需要本地浏览器、Git 或 Codex CLI。

---

## 可选服务与维护

- [部署说明](deploy/README.md)：解释独立执行器、修理区桥接及其路径约束；仅体验日常聊天时可先跳过。
- [Python 连接助手](tools/chatgpt-connector/README.md) 与 [Windows 登录程序](tools/chatgpt-login/README.md)：分别提供两种连接方式。
- 从根目录执行 `bash scripts/smoke.sh` 可检查基础功能与进程恢复；日常开发可[按模块选择测试](backend/tests/quick/README.md)。
- 更多技术细节与历史来源见 [`docs/architecture.html`](https://eirlys66.github.io/Aevora/docs/architecture.html) 与 [`docs/PROVENANCE.md`](docs/PROVENANCE.md)。

---

## 许可与致谢

本项目采用 [MIT License](LICENSE)。第三方代码与字体许可说明见 [`licenses/AionsHome-MIT.txt`](licenses/AionsHome-MIT.txt) 及前端随附许可文件。
