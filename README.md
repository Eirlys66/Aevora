# Aevora

[项目介绍](https://eirlys66.github.io/Aevora/) · [系统架构](https://eirlys66.github.io/Aevora/docs/architecture.html) · [历史来源审计](docs/PROVENANCE.md) · [MIT](LICENSE)

Aevora 是面向单一所有者的自托管 AI 应用。你可以和不同人格聊天，查看和修订记忆，在修理区与 Codex 讨论代码，或让人格在独立工作室里制作、验收和展示作品。

- 日常区支持多会话、附件、主题摘要、记忆召回和工具审批。
- 修理区保留项目、任务和独立的 Codex 对话。
- 人格工作室支持按人格控制创作开关、委托额度和执行模型。作品馆用于查看已展示的版本。

界面中的鸯青（Soren）和溯光（Astar）是入口名称。首次使用需要自行创建或绑定人格。公开快照不附带个人设定、世界书内容、聊天记录、个人记忆或模型凭据。

![Aevora 列车主题欢迎页插画](frontend/public/train-light/welcome-hero-1440.webp)

## 从聊天到作品

| 想做的事 | 从哪里开始 |
|---|---|
| 延续一段长对话 | 在日常区创建会话，查看记忆总览和整理批次。不同人格可共享单独维护的用户近况。 |
| 迁入旧记忆 | 按人格放置导入文件。导入主题保留文件来源与校验值，夜间整理跳过锁定的主题。 |
| 修复代码问题 | 在修理区选择项目、任务、模型和思考等级。回到原任务可以续聊或查看执行记录。 |
| 制作网页 | 人格可自行编辑或委托 Codex，预览并验收版本后在作品馆展示。所有者可以暂停创作，按人格设置委托上限。 |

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
(cd backend && .venv/bin/python -m pytest -q --historical-only tests/test_upgrade_v120.py)
```

历史迁移测试使用固定版本的 SQL 结构。测试中的人物、消息和记忆样本用于验证读写与隔离。部分联测需要本地浏览器、Git 或 Codex CLI。

## 可选服务与维护

- [部署说明](deploy/README.md)解释独立执行器、修理区桥接及其路径约束。仅体验日常聊天时可先跳过这些服务。
- [Python 连接助手](tools/chatgpt-connector/README.md)与 [Windows 登录程序](tools/chatgpt-login/README.md)分别提供两种连接方式。
- 从根目录执行 `bash scripts/smoke.sh` 检查基础功能与进程恢复。日常开发可以[按模块选择测试](backend/tests/quick/README.md)。

## 第三方说明

[第三方代码声明](licenses/AionsHome-MIT.txt) 和字体随附的许可文件适用于各自的材料。请保留这些说明。
