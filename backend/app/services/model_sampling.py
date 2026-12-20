"""Optional sampling for API models; absence preserves provider defaults."""
import math

from ..errors import InvalidRequest

TEMPERATURE_REJECTED = '模型接口拒绝当前温度，请在模型配置中留空以跟随平台，或填写接口支持的温度'


class TemperatureRejected(RuntimeError):
    """Safe local message, never the provider response body."""
    def __init__(self):
        super().__init__(TEMPERATURE_REJECTED)


def validate(value):
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise InvalidRequest('温度必须是 0 到 2 之间的数字，或留空跟随平台')
    if not math.isfinite(value) or not 0 <= value <= 2:
        raise InvalidRequest('温度必须在 0 到 2 之间')
    return float(value)


def request_options(profile, *, background=False):
    # Reused chat connections must not carry conversational sampling into
    # unrelated background tasks. Dedicated background roles use their own value.
    if background and profile.get('_role') in {'assistant_primary', 'assistant_secondary'}:
        return {}
    temperature = validate(profile.get('temperature'))
    if temperature is None:
        return {}
    if profile.get('provider') == 'chatgpt_subscription':
        raise InvalidRequest('当前订阅连接未接入温度设置，请保持跟随平台')
    return {'temperature': temperature}
