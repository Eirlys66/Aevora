# Aevora Windows 登录程序

这是网页「登录 ChatGPT」的本机授权接收端。首次在模型配置点击登录，网页会下载一个带十分钟一次性连接信息的 `.exe`；打开后进入 OpenAI 官网，完成后账号自动接回 Aevora。无需 Python 或 SSH。程序当前仅提供 Windows x64 构建，安卓桥接尚未实现。

第一次运行将不含连接信息的程序本体保存到 `%LOCALAPPDATA%\Aevora\Login\AevoraLogin.exe`，并在当前用户 `HKCU\Software\Classes\aevora-chatgpt` 注册唤起入口，不要求管理员权限、不加开机启动。之后网页可直接唤起登录；浏览器忘记程序状态或程序被清理时，等待区域仍能重新下载。

本机仅保存机器标识及尚未完成交接的应用注册 ID（用于失败后继续授权），不保存账号 access／refresh／ID token。账号凭据在内存完成官方授权和验证，再以 P-256 ECDH＋SHA-256 派生密钥、AES-256-GCM 加密回传。一次性接收能力只对应本次登录，不能读取账号、模型配置或调用普通 API；Aevora 的访问令牌不会写入程序、启动 URI 或下载文件。

使用系统默认浏览器接收 `http://127.0.0.1:<临时端口>/auth/callback`。校验 state、nonce、PKCE、RS256 签名、issuer、audience、subject 与有效期；更新已有账号时还要符合该账号绑定。固定官方授权／令牌／JWKS 地址，不跟随凭据请求重定向。Windows 兼容环境代理与静态系统代理；PAC 或企业代理、浏览器选择、系统提示须在真实 Windows 设备验证。

## 构建与验证

构建者需要 Go 1.23 或更新版本；普通使用者不需要安装 Go。

```sh
bash tools/chatgpt-login/build.sh
cd tools/chatgpt-login
go test -race ./...
go vet ./...
```

没有第三方 Go 模块，`CGO_ENABLED=0` 交叉编译为 Windows GUI 程序。产物为 `dist/aevora-login-windows-amd64.exe`，不入 Git；发布新实例须先构建，缺少产物时登录 API 明确返回暂不可用。最终下载仅由已登录的 Aevora 页面获取，并在程序末尾附当前登录 ticket；安装到本机时移除附加数据。

自动测试覆盖回调与完整合成授权／交接、签名检查、PKCE、原始程序拆分及加密协议。Linux 上通过协议测试与 Windows 交叉编译，不等于 Windows 系统注册表、默认浏览器及真实 OpenAI 账号已验收。程序目前未做 Windows 代码签名，首次运行可能出现系统信誉提示；不要求使用者关闭系统防护。

如需移除，仅删除上述当前用户注册表键和 `%LOCALAPPDATA%\Aevora\Login` 目录；`%APPDATA%`、其他软件及服务器账号不属于本程序清理范围。源代码沿用仓库 MIT 许可。
