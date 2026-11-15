# 旧版命令行测试方式（备用）

优先使用 [新版 Windows 登录步骤](../chatgpt-login/WINDOWS.md)：无需 Python 或 SSH。下文仅供已有命令行环境时排查旧助手；示例主机名与账号均为占位，请替换为自己的服务器连接信息。

# Windows：在隔离实例测试 ChatGPT 订阅连接

本说明使用测试代码 `/opt/aevora`、独立数据 `/opt/aevora/data` 和服务器回环端口 8086。正式 Aevora 仍使用原配置。本地入口端口为 18086，授权最终交给测试实例；无需复制 API 密钥或其他客户端凭据。

## 1. 准备电脑与服务器登录

电脑安装 Python 3.11 或更新版本，并保留 Python 启动器；Windows OpenSSH 客户端应可用。解压测试包，在解压目录打开 PowerShell，检查：

```powershell
py -3 --version
ssh -V
ssh USER@SERVER "test -x /opt/aevora/backend/.venv/bin/python && test -w /opt/aevora/data && echo Aevora-test-ready"
```

服务器地址需要从你自己的网络可达。若你平时使用不同的 SSH 主机别名或端口，应沿用自己的连接配置；下面示例以 `USER@SERVER` 作为占位。SSH 要求的是服务器登录信息，不是 ChatGPT 密码。先看到 `Aevora-test-ready`，再开始授权；如果连不上，停在这一步反馈连接错误即可。

## 2. 在电脑完成官方授权

仍在解压目录执行：

```powershell
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe connect_chatgpt.py --ssh USER@SERVER --remote-repo /opt/aevora --remote-data /opt/aevora/data
```

浏览器自动打开 OpenAI 官方登录页，在那里登录并允许 Aevora 使用订阅。回到 PowerShell，等待「已导入服务器」。助手成功交接后删除电脑端的可用凭据，后续由服务器续期。

如果页面或助手提示账号不具备资格、未授予订阅权限或服务地区受限，记录错误文案即可。这些情况不能靠换一个模型名绕过；登录成功本身也不等于订阅请求可用。不要发密码、授权链接、Cookie 或授权文件。

## 3. 打开测试网页

新开一个 PowerShell 窗口执行以下命令，并保持该窗口开着：

```powershell
ssh -o ExitOnForwardFailure=yes -N -L 127.0.0.1:18086:SERVER:8086 USER@SERVER
```

这是加密访问通道，连接成功后保持安静是正常的。在另一个 PowerShell 窗口执行下列命令，把测试页访问令牌放入你电脑的剪贴板；令牌不会打印到终端，也不用发给别人：

```powershell
$testAccess = ssh USER@SERVER "sed -n 's/^AEVORA_API_TOKEN=//p' /opt/aevora/api.env"
if ($LASTEXITCODE -ne 0 -or [string]::IsNullOrWhiteSpace($testAccess)) { throw "无法读取测试登录信息" }
Set-Clipboard -Value $testAccess.Trim().Trim([char]34).Trim([char]39)
Remove-Variable testAccess
```

浏览器打开 **http://127.0.0.1:18086/**，在登录框粘贴并继续。这是 Aevora 测试页的访问令牌，与 ChatGPT 登录无关。粘贴完成后可用 `Set-Clipboard -Value ""` 清空剪贴板。关闭加密通道窗口后，这个网页地址将无法继续连接。

## 4. 选择账号和模型

测试实例初始没有人格和聊天记录：

1. 欢迎页 → 日常区 → 任意人物卡 → 创建一个测试人格。
2. 进入聊天，左上角展开会话列表 → 底部「设置」→「高级设置」中的「模型与连接」。也可以从「功能中心」→「模型配置」进入。
3. 在「连接你的 ChatGPT」点击「刷新连接」，应出现刚授权的账号。
4. 在「主聊天模型」选择「ChatGPT 订阅」和账号，点击「读取订阅模型」，从实际返回的目录中选择模型。
5. 点击「测试订阅连接」。只有提示订阅请求已完成，才说明当前账号、模型及服务器请求链路可用；本操作会使用少量订阅额度。
6. 点击「保存模型配置」。读取目录、切换下拉选项或连接测试都不等于已保存。

原 API 配置保持独立；不要把 ChatGPT 密码或授权文件填入 API 密钥框。第二聊天模型和其他专用模型先保留原状，不需要为了本轮测试配置后台任务。

## 5. 第一轮聊天验收

返回聊天，先新建会话，依次发送：

- `只回复：Aevora 订阅测试成功。`
- `我刚才让你回复了什么？`

检查回复能完成保存、第二轮能接上前文、刷新后记录仍在。再观察一次正常生成过程，以及生成中点击停止后的显示。消息下方的召回入口在这个空测试实例中可能显示没有召回内容，这是正常情况；召回质量和已有记忆需另行准备数据验证。

订阅连接、两轮聊天确认后，再一起验工具续答、图片和较长上下文；它们不以两轮纯文字成功代替。无需开启命令执行或新的后台开关。

反馈时说明卡在哪一步、界面文案或请求 ID 即可。真实账号授权、实际 Windows SSH 交接和首个订阅请求由本轮实测确认，模拟测试不替代这些结论。
