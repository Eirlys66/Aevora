"""Only fixed diagnostic text crosses the bridge; never expose raw CLI errors."""
import json

MESSAGES = {
    'auth':'专用账号登录已失效或未登录，请在服务器重新连接 Codex 账号。',
    'quota':'账号额度或请求频率受限，请检查额度后再继续。',
    'network':'Codex 上游连接中断，请检查网络后再继续。',
    'model':'所选模型不可用或无访问权限，请选择其他模型后再继续。',
    'context':'会话上下文已满，请创建新的工作区任务后继续。',
    'sandbox':'测试目录隔离环境未能启动，请检查桥接服务配置。',
    'protocol':'Codex 协议或会话状态不兼容，请检查 CLI 版本。',
    'timeout':'等待 Codex 超时，已停止本轮。',
    'process':'Codex 进程已退出，请检查桥接服务。',
    'unknown':'Codex 本轮未完成，请检查桥接服务日志。',
}

class RpcError(RuntimeError):
    def __init__(self, payload):
        self.category=classify(payload)
        super().__init__(MESSAGES[self.category])

def classify(payload):
    text=json.dumps(payload,ensure_ascii=False).lower()[:32000]
    for category, words in (
        ('auth',('unauthorized','authentication','invalid_api_key','401')),
        ('quota',('usagelimitexceeded','ratelimitexceeded','sessionbudgetexceeded','insufficient_quota','429')),
        ('model',('model_not_found','unsupported model','model is not supported','model access','403')),
        ('context',('contextwindowexceeded',)),
        ('sandbox',('sandboxerror','bwrap:')),
        ('protocol',('invalid params','method not found','-32601','-32602','activeturnnotsteerable')),
        ('network',('httpconnectionfailed','responsestream','connection reset','connection refused','dns','502','503')),
    ):
        if any(word in text for word in words): return category
    return 'unknown'

def diagnostic(exc, stderr=''):
    if isinstance(exc,RpcError): code=exc.category
    elif isinstance(exc,TimeoutError): code='timeout'
    elif isinstance(exc,(BrokenPipeError,EOFError)): code=classify(stderr) if stderr else 'process'
    else: code=classify(stderr)
    return code,MESSAGES[code]
