"""Independent, disabled-by-default shared-profile worker; no periodic model consolidation."""
import json
import logging
import threading
import time

from ..errors import InvalidRequest, ServiceUnavailable
from . import daily_user_profile_jobs as jobs
from . import daily_user_profile_policy as policy
from . import daily_user_profile_store as store
from . import daily_model_io, memory_prompts, model_reasoning, daily_usage

log = logging.getLogger(__name__)


def request_messages(job):
    payload = job['payload']
    prompt = payload['frozen']['prompt']
    if job['kind'] == 'message':
        current = next((label for label, value in payload['labeled'].items() if value['id'] == job['source_id']), '')
        frozen = payload['frozen']
        active_state = frozen['live_state'] if 'live_state' in frozen else policy.live_state(frozen['document'])
        prompt += '\n本次触发：' + current + '\n此刻活动：' + store.dumps(active_state)
        material = payload['transcript']
    else:
        prompt += ('\n本次只整理固定最近7天窗口，不输出memories，只输出profile_updates。'
                   '先通读整批，只留本人明确定下、正在推进或明确持续且仍值得跟进的事项。允许整批为空。'
                   '已经完成且没有后续的事情、稳定身份关系、旧事件回忆、工具使用规则一律不新增。'
                   '随口想法直接跳过。不要擅自修改别的系统或定时任务。')
        material = list(payload['evidence'].values())
    return [{'role':'system', 'content':prompt},
            {'role':'user', 'content':json.dumps(material, ensure_ascii=False)}]


def run_once(settings, *, request_model=None):
    try:
        job = jobs.claim(settings)
    except InvalidRequest:
        return False
    if job is None:
        return False
    if pid := job.get("activity_owner"):
        from . import daily_persona_activity
        with daily_persona_activity.activity(settings, pid, "profile") as allowed:
            return _process_job(settings, job, request_model) if allowed else False
    return _process_job(settings, job, request_model)


def _process_job(settings, job, request_model):
    try:
        if job['result_json']:
            result = json.loads(job['result_json'])
        else:
            profile = model_reasoning.for_background(job['profile'])
            messages = request_messages(job)
            memory_prompts.check_capacity(profile, messages, reserve_tokens=4096)
            started = time.monotonic()
            try:
                response = (request_model or daily_model_io._request_model)({**profile, '_output_tokens':4096}, messages)
            except Exception:
                jobs.record_call(settings, job, usage={}, status='transport_error',
                                 duration_ms=round((time.monotonic()-started)*1000))
                raise
            usage = daily_usage.normalize(response.get('usage'))
            raw_usage = response.get('usage') or {}
            completion = raw_usage.get('completion_tokens', raw_usage.get('output_tokens')) if isinstance(raw_usage, dict) else None
            usage['completion_tokens'] = completion if isinstance(completion, int) and not isinstance(completion, bool) and completion >= 0 else None
            jobs.record_call(settings, job, usage=usage, status='received',
                             duration_ms=round((time.monotonic()-started)*1000))
            if response.get('tool_calls'):
                raise InvalidRequest('近况维护模型返回了非预期工具调用')
            from .daily_distillation import _json_object
            parsed = _json_object(str(response.get('content') or ''))
            result = {'parsed': parsed, 'usage':usage}
            if not jobs.save_result(settings, job, result):
                return False
        return jobs.apply_result(settings, job, result)
    except Exception as exc:
        # Provider bodies, credentials and model prose never become page errors.
        error = str(exc) if isinstance(exc, (InvalidRequest, ServiceUnavailable)) else '近况维护未完成（' + type(exc).__name__ + '），来源和旧资料已保留'
        jobs.fail(settings, job, error[:800])
        return False


class UserProfileLoop:
    def __init__(self, settings, *, interval=2.0):
        self.settings, self.interval = settings, interval
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name='aevora-user-profile', daemon=True)

    def start(self):
        self._thread.start()

    def stop(self, timeout=5.0):
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(timeout=timeout)

    def _run(self):
        while not self._stop.is_set():
            try:
                run_once(self.settings)
            except Exception:
                log.exception('用户近况维护轮次失败；不影响聊天及其他后台任务')
            self._stop.wait(self.interval)
