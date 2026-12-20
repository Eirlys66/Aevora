"""Explicit, conservative adapters for existing chat transports.

No network probes or model calls. Unknown models retain provider defaults.
Display text is independent from opaque fields required for tool continuation.
"""
import re

from ..errors import InvalidRequest


def options(profile):
    model = str(profile.get('model') or '').lower()
    if re.search(r'deepseek-(?:v3\.[12]|chat)', model):
        return ['default', 'enabled', 'disabled']
    if re.search(r'deepseek-(?:v4|flash|pro)', model):
        return ['default', 'enabled', 'disabled', 'low', 'high', 'max']
    if re.match(r'(?:gpt-[56]|o[134](?:-|$))', model) and 'chat' not in model:
        return ['default', 'high'] if 'pro' in model else ['default', 'low', 'medium', 'high']
    if re.search(r'minimax-(?:m3\.1-flash|m4)(?:[.\-]|$)', model):
        return ['default', 'low', 'medium', 'high', 'xhigh', 'max']
    return ['default']


def validate(profile, value):
    value = value or 'default'
    if value not in options(profile):
        raise InvalidRequest('当前模型未接入所选思考设置，请选择“跟随平台”或刷新模型配置')
    return value


def for_background(profile):
    """Reuse a chat connection without inheriting its conversational effort."""
    if profile.get('_role') in {'assistant_primary','assistant_secondary'}:
        result = {**profile,'reasoning_effort':profile.get('background_reasoning_effort') or 'default'}
        result.pop('temperature', None)
        return result
    return profile


def request_options(profile, *, responses=False, background=False):
    if background:
        profile = for_background(profile)
    value = validate(profile, profile.get('reasoning_effort'))
    if value == 'default':
        return {}
    if value in {'enabled', 'disabled'}:
        return {'thinking': {'type': value}}
    if responses:
        return {'reasoning': {'effort': value}}
    return {'reasoning_effort': value}


def visible_text(message):
    value = message.get('reasoning_content')
    return value if isinstance(value, str) else ''
