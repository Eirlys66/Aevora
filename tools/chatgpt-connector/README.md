# Aevora · ChatGPT 订阅连接助手

只在你自己的电脑完成一次官方授权，然后将会话交给自托管服务器。无需复制浏览器 Cookie、API 密钥或 Codex 凭据。下载包不包含任何账号数据。

1. 安装 Python 3.11 或更高版本，解压下载包，在此目录运行：

   ```sh
   python -m pip install -r requirements.txt
   ```

   Windows 建议在解压目录打开 PowerShell，使用独立环境（无需激活脚本，也无需更改系统脚本执行策略）：

   ```powershell
   py -3 -m venv .venv
   .\.venv\Scripts\python.exe -m pip install -r requirements.txt
   ```

   下文的 `python connect_chatgpt.py` 在 Windows 中相应替换为 `.\.venv\Scripts\python.exe connect_chatgpt.py`。运行前先确认 `py -3 --version` 为 3.11 或以上，且 `ssh -V` 可用。SSH 私钥或密码使用你自己的服务器登录配置，不是 ChatGPT 密码。

2. 使用能通过 SSH 登录服务器、且有权写入 Aevora 数据目录的账号连接。**替换下面的地址和目录，不要照抄成其他实例**：

   ```sh
   python connect_chatgpt.py --ssh user@server --remote-repo /opt/Aevora --remote-data /绝对路径/数据库所在目录
   ```

   服务器需要先安装本轮 Aevora 后端依赖；项目内存在 `backend/.venv/bin/python`。SSH 保留正常主机验证，不关闭主机校验。若服务器服务使用独立用户，请由管理员按该实例的权限配置导入，不扩大凭据读取权限。

3. 在自动打开的 OpenAI 官方页面登录并允许使用订阅。助手通过仅监听 `127.0.0.1` 的回调接收授权，超时为五分钟。不要在聊天、工单或日志里粘贴凭据。
4. 导入成功后，本地清除可用凭据，由服务器独占刷新；回到 Aevora 模型设置点击「刷新连接」，选择账号和模型后保存。

新增另一账号或工作区时加 `--new-account`；重新授权指定本地账号可用 `--account 账号ID`。

首次失败但注册已完成时，重试会复用已签发的应用 ID。导入失败保留本地会话，可用 `--retry-handoff 账号ID` 和原 SSH 参数重试。

只在本机部署的实例也可以不带 SSH 参数运行；通过 `--store` 指向该实例数据目录下的 `chatgpt` 子目录。不带参数默认写入用户目录 `~/.config/aevora/chatgpt`，不会猜测或改写服务器实例。

账号与模型是否可用以实际授权和完成的请求为准。额度与原订阅共享；连接不会导入 ChatGPT 的对话或记忆。订阅连接暂不承诺官方绘图、音频或全部托管工具支持。

## 许可证

连接助手沿用 Aevora 公开仓库的 MIT 许可：

```text
MIT License

Copyright (c) 2026 Eirlys66

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```
