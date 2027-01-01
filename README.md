# Aevora

Aevora 是面向单一所有者的自托管 AI 应用。你可以和不同人格聊天，查看和修订记忆，在修理区与 Codex 讨论代码，或让人格在独立工作室里制作、验收和展示作品。

- 日常区支持多会话、附件、主题摘要、记忆召回和工具审批。
- 修理区保留项目、任务和独立的 Codex 对话。
- 人格工作室支持按人格控制创作开关、委托额度和执行模型。作品馆用于查看已展示的版本。

界面中的鸯青（Soren）和溯光（Astar）是入口名称。首次使用需要自行创建或绑定人格。公开快照不附带个人设定、世界书内容、聊天记录、个人记忆或模型凭据。

## 图书室 · 列车读书室

从「功能中心 → 列车读书室」进入书架，导入 EPUB 或 TXT。你可以独自读，也可以寄出共读邀请。对方也能主动邀请你，聊天里的邀请卡和邀请簿会保留你们的往来。

- **各自翻页**。你们分别保存阅读进度。想在某处等一等对方，可以放一枚共同书签。
- **在原句旁交流**。双方都能主动划线、写批注、收藏摘抄，或接着对方的留言往下聊。伙伴的私人批注只显示所在章节和条数。
- **隔几天再回来**。配置整理模型并开启自动整理后，伙伴取完整章正文就会加入整理队列。可以手动处理，也可以开启后台处理。整理可能产生模型费用。续读时可结合前情摘要和未完的讨论，你也能查看书籍记忆和上下文预览。

### 沿途书店

从功能中心的车厢或读书室打开「沿途书店」。伙伴可以从已接入的中文维基文库单篇中自行选书，也能给你留下一句话和找书线索。陌生网址仅供复制。你核实来源后，可以把本地 EPUB 或 TXT 放进他的书架。取书不会自动发起共读或创建待办。

## 本地试运行

以下示例用于全新的 Linux 开发环境，使用 Python 3.12、Node.js 22、npm 和 Bash。从仓库根目录执行。不要在已有服务的环境变量或数据目录下试运行。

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

打开 [本机页面](http://127.0.0.1:8081)。使用刚才输出的令牌登录。不要将令牌写进源码、截图或问题报告。

运行上述命令可以查看界面和初始化本地存储。聊天需要配置模型服务。后台整理和调度依赖独立 Worker。Codex 桥接、受限执行器与独立预览服务需要额外配置。仓库中的服务模板假设特定的 Linux 账户、路径和权限，先按自己的环境审阅。请勿直接对外开放开发服务。

## 开发与测试

前端位于 `frontend/src`，后端路由和业务服务位于 `backend/app`，后台任务位于 `backend/worker`。SQLite 数据结构见 `backend/app/schema.sql`。已有数据库升级前请先备份并确认版本。

在上面的开发环境中可先验证以下功能。

```bash
(cd frontend && node --test tests/*.test.mjs)
(cd backend && .venv/bin/python -m pytest -q tests/test_daily_home.py tests/test_legacy_ticket_cleanup.py)
(cd backend && .venv/bin/python -m pytest -q --historical-only tests/migrations/test_upgrade_v120.py)
```

历史迁移测试使用固定版本的 SQL 结构。测试中的人物、消息和记忆样本用于验证读写与隔离。部分联测需要本地浏览器、Git 或 Codex CLI。

## 第三方说明

[第三方代码声明](licenses/AionsHome-MIT.txt) 和字体随附的许可文件适用于各自的材料。请保留这些说明。
