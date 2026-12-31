"""AionsHome incremental update validation, adapted for frozen Aevora evidence.

Source 5aa2b9b, MIT (licenses/AionsHome-MIT.txt). No database/model I/O.
"""
import copy
import math
import re
import time
import uuid
from .daily_user_profile_policy import (CATEGORIES, KINDS, STATUSES, PHASES,
    STATE_MAX_CHARS, MAX_ENTRIES, PROMPT_LIMIT, category, lifecycle, unfinished_task,
    subcategory, timestamp, personalize_text, render_context)
from . import token_count



_ENDED_STATUSES = ('done', 'cancelled', 'retired')


def _resolved_next_step(item, old, status):
    """Single source of truth for next_step resolution (clears stale next_step on completion)."""
    if status in _ENDED_STATUSES and 'next_step' not in item:
        return ''
    return item.get('next_step', old.get('next_step', ''))


def _check_active_continuity(old, item, content, status, merge_entries):
    """Structural continuity check for substantive active-to-active updates.

    Avoids fragile n-gram/keyword heuristics:
    - Omitted/inherited old next_step or retained old topic NEVER counts as continuity.
    - continues=True alone is insufficient for rewriting an active entry.
    - Explicit ref updates require a non-hollow continuity note (4-80 chars).
    - Implicit topic matches (no ref) may fall back to reason for backward compatibility.
    """
    if not old or old.get('status') in _ENDED_STATUSES or status in _ENDED_STATUSES or merge_entries:
        return
    content_changed = ('content' in item) and (content != old.get('content', ''))
    explicit_ns = item.get('next_step') if 'next_step' in item else None
    next_step_changed = isinstance(explicit_ns, str) and (explicit_ns != old.get('next_step', ''))
    if not content_changed and not next_step_changed:
        return
    note = item.get('continuity') if item.get('ref') else (item.get('continuity') or item.get('reason'))
    stripped = note.strip() if isinstance(note, str) else ''
    if 4 <= len(stripped) <= 80:
        hollow = {
            str(old.get('topic', '')).strip().casefold(),
            str(old.get('content', '')).strip().casefold(),
            str(old.get('next_step', '')).strip().casefold(),
            content.strip().casefold(),
            (explicit_ns or '').strip().casefold(),
        }
        hollow.discard('')
        if stripped.casefold() not in hollow:
            return
    raise ValueError('更新已有活跃事项需提供具体的continuity说明（4–80字，说明与原目标的承接关系，不能仅重复标题或正文）；若为新话题请省略ref新建')


def _profile_refs(document):
    return {f'P{n}': copy.deepcopy(e) for n, e in enumerate(document['entries'].values(), 1)}


def _entry(value):
    key, cat, content = value.get('key'), category(value.get('category')), value.get('content')
    if not isinstance(key, str) or not re.fullmatch(r'[a-zA-Z0-9_.-]{1,100}', key):
        raise ValueError('资料标识无效')
    if not isinstance(content, str) or not content.strip() or len(content.strip()) > 160:
        raise ValueError('每条近期事项请填写1–160字')
    return key, cat, content.strip()


def _check_budget(document):
    context, entries = render_context(document)
    if len(entries) > MAX_ENTRIES or token_count.with_margin(token_count.estimate_tokens("【共享用户近况】\n" + context, coefficients=(1.2, 0.6))) > PROMPT_LIMIT:
        raise ValueError('有效事项最多24条，含此刻活动的完整资料不得超过约2000 tokens；旧资料已保留')


def _normalize_analysis(parsed, sources):
    """Accept equivalent model formats without inventing facts or evidence."""
    if not isinstance(parsed, dict) or not any(
            k in parsed for k in ('updates', 'profile_updates', 'state', 'current_state')):
        raise ValueError('后置哨兵返回格式无效，需要updates或state')
    updates = parsed.get('updates', parsed.get('profile_updates'))
    if updates is None:
        updates = []
    if isinstance(updates, dict):
        updates = [updates]
    if not isinstance(updates, list):
        raise ValueError('画像updates需要是列表或单条对象')
    source_labels = {source_id: label for label, source_id in sources.items()}

    def item(value, *, state=False):
        if not isinstance(value, dict):
            return value
        value = {k: v for k, v in value.items() if v is not None}
        field, alias = ('text', 'content') if state else ('content', 'text')
        if not value.get(field) and alias in value:
            value[field] = value[alias]
        refs = value.get('sources')
        if isinstance(refs, str):
            refs = [refs.strip()]
        if isinstance(refs, list):
            value['sources'] = [source_labels.get(r.strip(), r.strip()) if isinstance(r, str) else r for r in refs]
        enums = {'phase': PHASES} if state else {'category': CATEGORIES, 'kind': KINDS, 'status': STATUSES}
        for name, choices in enums.items():
            if isinstance(value.get(name), str):
                raw = value[name].strip().casefold()
                value[name] = {label: key for key, label in choices.items()}.get(raw, raw)
        if state:
            value.setdefault('phase', 'unknown')
            if isinstance(value['phase'], str):
                aliases = {'in_progress': 'ongoing', 'completed': 'finished', 'done': 'finished'}
                value['phase'] = aliases.get(value['phase'], value['phase'])
            try:
                ttl = float(value.get('ttl_minutes', 60))
                if isinstance(value.get('ttl_minutes'), bool) or not math.isfinite(ttl) or ttl <= 0:
                    ttl = 60
            except (ValueError, TypeError):
                ttl = 60
            value['ttl_minutes'] = min(ttl, 600)
        return value

    return {'updates': [item(v) for v in updates],
            'state': item(parsed.get('state', parsed.get('current_state')), state=True)}


def _apply_single_update(
    document, item, refs, absorbed, applied_sources, user_name, job, sources, now, errors,
):
    resolved = _resolve_entry(document, item, refs, absorbed, user_name, job, sources)
    if resolved is None:
        return False
    old, cat, topic, merge_entries = resolved
    if merge_entries and not item.get('sources') and job.get('consolidation'):
        ids = list(dict.fromkeys(s for e in merge_entries for s in e.get('sources', [])))
        confirmed = max(e.get('source_ts', 0) for e in merge_entries)
    else:
        ids, confirmed = _lineage(item, old, job, sources)
    if merge_entries:
        ids = list(dict.fromkeys([*ids, *(s for e in merge_entries for s in e.get('sources', []))]))
        confirmed = max(confirmed, old.get('source_ts', 0), *(e.get('source_ts', 0) for e in merge_entries))
    source_order = max(
        (job.get('_source_orders', {}).get(r, 0) for r in item.get('sources', [])
         if job.get('_source_times', {}).get(r) == confirmed),
        default=max((e.get('source_order', 0) for e in [old, *merge_entries]
                     if e.get('source_ts', 0) == confirmed), default=0),
    )
    old_order = (old.get('source_ts', 0), old.get('source_order', 0))
    if old_order > (confirmed, source_order) or ('manual' in old.get('sources', []) and old_order >= (confirmed, source_order)):
        return False
    baseline = job.get('_base_entries', {}).get(old.get('key'))
    if baseline and old != baseline and confirmed <= old.get('source_ts', 0):
        return False  # A delayed digest cannot replace a newer interpretation/manual correction.

    def check_idea_end(previous, replacement):
        if (previous.get('kind') == 'idea' and not item.get('sources')
                and lifecycle(previous, now) not in _ENDED_STATUSES
                and lifecycle(replacement, now) in _ENDED_STATUSES):
            raise ValueError('一周内仍有效的想法不能在整理中提前结束，需要本人完成、取消或替代的来源')

    op = item.get('op', 'upsert')
    if op == 'remove':
        if unfinished_task(old):
            raise ValueError('未完成待办不能直接删除，请更新完成或取消状态')
        if not old:
            return False
        replacement = {**old, 'status': 'retired', 'retired_at': now, 'updated_at': now}
        check_idea_end(old, replacement)
        document['entries'][old['key']] = replacement
        explicit_ids = [sources[r] for r in (item.get('sources') or []) if isinstance(r, str) and r in sources]
        applied_sources.update(explicit_ids)
        return True
    if op not in ('upsert', 'add', 'update'):
        raise ValueError('未知画像操作')

    key = old.get('key') or 'fact.' + uuid.uuid4().hex
    _, cat, content = _entry({'key': key, 'category': cat, 'content': item.get('content', old.get('content'))})
    content = personalize_text(content, user_name)
    if len(content) > 160:
        raise ValueError('使用配置姓名后的正文最多160字，请简写或省略主语')
    group = item.get('subcategory') or old.get('subcategory')
    kind = item.get('kind') or old.get('kind') or {'plans': 'task', 'projects': 'project'}.get(group, 'context')
    status = item.get('status', 'active' if item.get('sources') else old.get('status', 'active'))
    if kind not in KINDS or status not in STATUSES:
        raise ValueError('近期类型或状态无效')
    if any(e['key'] != key and unfinished_task(e) for e in merge_entries):
        raise ValueError('未完成待办不能在合并中消失，请分别维护')
    if status not in _ENDED_STATUSES and (not old or item.get('sources')) and 'manual' not in old.get('sources', []):
        if (kind == 'idea' or group in ('ideas', 'preferences') or
                (kind == 'context' and item.get('sustained', old.get('sustained')) is not True)):
            return False
    if cat != 'recent':
        kind = 'context'
        if old.get('category') == 'recent' and 'status' not in item:
            status = 'active'
    if not old and cat == 'recent':
        if status in _ENDED_STATUSES:
            return False
        reason = item.get('reason')
        if not isinstance(reason, str) or not reason.strip() or len(reason) > 120:
            raise ValueError('新增近期资料需说明后续参考价值（reason，最多120字）；日常琐事只更新活动状态')
    if cat == 'profile' and (not old or old.get('category') != 'profile') and not merge_entries:
        reason = item.get('reason')
        if not isinstance(reason, str) or not reason.strip() or len(reason) > 120:
            raise ValueError('新增核心画像需说明长期理解价值；具体物品等零散信息请放事实档案')
    if kind == 'task' and status == 'retired':
        raise ValueError('待办不能自动退役，请依据用户确认更新为完成或取消')
    if unfinished_task(old):
        if status == 'retired' or ((status in ('done', 'cancelled') or kind != 'task')
                                  and (not item.get('sources'))):
            raise ValueError('未完成待办必须依据用户确认收尾，不能在压缩时退役或改为普通近况')
        if kind != 'task' and status not in ('done', 'cancelled') and not (item.get('continues') is True and item.get('sources')):
            raise ValueError('未完成待办不能改为普通近况')

    _check_active_continuity(old, item, content, status, merge_entries)
    value = _entry_value(item, old, key, cat, topic, content, kind, status,
                         confirmed, source_order, ids, now, errors)
    for previous in [old, *merge_entries]:
        check_idea_end(previous, value)
    if all(old.get(k) == v for k, v in value.items() if k != 'updated_at'):
        if not any(e['key'] != key for e in merge_entries):
            return False
        value['updated_at'] = old.get('updated_at', now)
    candidate = {**document['entries'], key: value}
    for merged in merge_entries:
        if merged['key'] != key:
            candidate.pop(merged['key'], None)
    if not job.get('defer_budget'):
        _check_budget({**document, 'entries': candidate})
    document['entries'][key] = value
    for merged in merge_entries:
        if merged['key'] != key:
            document['entries'].pop(merged['key'], None)
            absorbed.add(merged['key'])
    # Only explicitly cited sources from this update count as newly applied evidence;
    # inherited old['sources'] from merges/consolidation never mark historical repairs updated.
    explicit_ids = [sources[r] for r in (item.get('sources') or []) if isinstance(r, str) and r in sources]
    applied_sources.update(explicit_ids)
    return True


def _apply_analysis(document, parsed, sources, job):
    parsed = _normalize_analysis(parsed, sources)
    refs = job.get('_refs', {})
    user_name = job.get('user_name', '你')
    limit = 24 if job.get('digest') else 10
    errors = [f'本轮超过{limit}项，其余请在重试时继续'] if len(parsed['updates']) > limit else []
    now, changed = time.time(), False
    absorbed = set()
    applied_sources = set()
    for item in parsed['updates'][:limit]:
        try:
            if _apply_single_update(
                document, item, refs, absorbed, applied_sources, user_name, job, sources, now, errors,
            ):
                changed = True
        except (ValueError, TypeError, AttributeError) as exc:
            errors.append(f'画像：{exc}')

    def lineage(item, old=None):
        return _lineage(item, old, job, sources)

    state_changed, state_errors = _apply_state(document, parsed.get('state'), job, lineage, user_name, now)
    changed |= state_changed
    errors.extend(state_errors)
    document['_analysis_errors'] = errors
    document['_applied_sources'] = sorted(applied_sources)
    return changed


def _entry_value(item, old, key, cat, topic, content, kind, status, confirmed, source_order, ids, now, errors):
    value = {**old, 'key': key, 'category': cat, 'topic': topic, 'content': content,
             'kind': kind, 'status': status, 'sustained': bool(item.get('sustained', old.get('sustained', False))),
             'locked': False, 'deleted': False, 'updated_at': now, 'source_ts': confirmed, 'source_order': source_order,
             'sources': list(dict.fromkeys([*old.get('sources', []), *ids]))}
    value['next_step'] = _resolved_next_step(item, old, status)
    if not isinstance(value['next_step'], str) or len(value['next_step']) > 80:
        raise ValueError('下一步最多80字')
    value['subcategory'] = subcategory({**value, 'subcategory': item.get('subcategory', old.get('subcategory'))})
    importance = float(item.get('importance', old.get('importance', 0.6)))
    certainty = item.get('certainty', old.get('certainty', 'fact'))
    keywords = item.get('keywords', old.get('keywords', []))
    if not math.isfinite(importance) or not 0 <= importance <= 1 or certainty not in ('fact', 'inferred', 'conflict'):
        raise ValueError('重要程度或事实确认状态无效')
    if not isinstance(keywords, list) or len(keywords) > 8 or any(not isinstance(k, str) or len(k) > 40 for k in keywords):
        raise ValueError('检索词格式无效')
    value.update(importance=importance, certainty=certainty, keywords=list(dict.fromkeys(k.strip() for k in keywords if k.strip())))
    if item.get('reason'):
        value['reason'] = item['reason'].strip()
    for field in ('available_at', 'due_at', 'expires_at', 'event_at'):
        try:
            # null usually means "not supplied", not evidence that a known time was cancelled.
            value[field] = timestamp(item.get(field) or old.get(field))
        except ValueError as exc:
            value[field] = old.get(field)
            errors.append(f'画像{field}：{exc}；正文已保留')
    clear_dates = item.get('clear_dates') or []
    if (kind in ('idea', 'context') and item.get('sources') and confirmed > old.get('source_ts', 0)
            and value.get('expires_at') and value['expires_at'] <= confirmed
            and not item.get('expires_at') and item.get('duration_days') is None):
        value['expires_at'] = None  # A newly confirmed temporary interest gets a fresh week.
    if not isinstance(clear_dates, list) or any(f not in ('available_at', 'due_at', 'expires_at') for f in clear_dates):
        raise ValueError('清除日期字段无效')
    if clear_dates and not item.get('sources'):
        raise ValueError('清除旧阶段日期需要本人来源')
    for field in clear_dates:
        value[field] = None
    if cat != 'recent' and old.get('category') == 'recent':
        value.update(sustained=False, available_at=None, due_at=None, expires_at=None)
    if cat == 'recent' and item.get('duration_days') is not None:
        try:
            duration = float(item['duration_days'])
            if not math.isfinite(duration) or not 0 < duration <= 365:
                raise ValueError('持续天数需要在0到365之间')
            value['expires_at'] = confirmed + duration*86400
        except (ValueError, TypeError) as exc:
            errors.append(f'持续时间：{exc}；正文已保留')
    if status in ('done', 'cancelled', 'retired'):
        value['retired_at'] = old.get('retired_at') or now
    elif item.get('sources') or (cat != 'recent' and old.get('category') == 'recent'):
        value.pop('retired_at', None)
    return value


def _apply_state(document, state, job, lineage, user_name, now):
    changed, errors = False, []
    if state is not None:
        try:
            if job.get('digest'):
                raise ValueError('历史校对不能更新此刻活动')
            if not isinstance(state, dict):
                raise ValueError('活动状态格式无效')
            ids, confirmed = lineage(state)
            text, phase, ttl = state.get('text'), state.get('phase'), state.get('ttl_minutes', 60)
            if isinstance(text, str):
                text = personalize_text(text.strip(), user_name)
            if not isinstance(text, str) or not text:
                raise ValueError('活动状态缺少文字内容（text或content）')
            if len(text) > STATE_MAX_CHARS:
                raise ValueError(f'活动状态共{len(text)}字，最多{STATE_MAX_CHARS}字，请简写')
            if not isinstance(phase, str) or phase not in PHASES:
                raise ValueError('活动阶段无效，请用planned/ongoing/finished/unknown')
            try:
                ttl = float(ttl) if not isinstance(ttl, bool) else float('nan')
            except (ValueError, TypeError):
                raise ValueError('活动状态有效期无效') from None
            if not math.isfinite(ttl) or ttl <= 0:
                raise ValueError('活动状态有效期无效')
            ttl = min(ttl, 600)
            old = document.get('current_state') or {}
            event_order = max((job.get('_source_orders', {}).get(r, 0) for r in state.get('sources', [])
                               if job.get('_source_times', {}).get(r) == confirmed), default=0)
            if ((old.get('event_at', 0), old.get('event_order', 0)) <= (confirmed, event_order)
                    and (document.get('state_cleared_at', 0), document.get('state_cleared_order', 0)) < (confirmed, event_order)):
                next_state = {'text': text.strip(), 'phase': phase, 'locked': False,
                                             'event_at': confirmed, 'event_order': event_order, 'updated_at': now,
                                             'expires_at': confirmed + ttl*60, 'sources': ids}
                _check_budget({**document, 'current_state': next_state})
                document['current_state'] = next_state
                changed = True
        except (ValueError, TypeError) as exc:
            errors.append(f'状态：{exc}')
    return changed, errors


def _resolve_entry(document, item, refs, absorbed, user_name, job, sources):
    if not isinstance(item, dict):
        raise ValueError('画像更新格式无效')
    old = refs.get(item.get('ref')) or document['entries'].get(item.get('key'), {})
    if old.get('key') in absorbed:
        return None
    if item.get('ref') and not old:
        raise ValueError('未知资料短标签；新增事项请省略ref')
    if old:
        if old['key'] not in document['entries']:
            return None  # Another maintenance pass already absorbed this reference.
        old = document['entries'][old['key']]
    cat = category(item.get('category', old.get('category', 'recent')))
    topic = personalize_text(item.get('topic', old.get('topic', '')).strip(), user_name)
    if len(topic) > 40:
        raise ValueError('主题最多40字')
    if old.get('deleted'):
        raise ValueError('已删除事项不能覆盖；新的用户确认请另建事项')
    if (old and old.get('status') in ('done', 'cancelled', 'retired')
            and item.get('status', 'active') not in ('done', 'cancelled', 'retired')
            and item.get('continues') is not True):
        raise ValueError('已结束事项不能直接沿用旧编号改写为新事项；如确为后续阶段请另建或标注continues=true')
    if not old:
        old = next((e for e in document['entries'].values()
                    if not e.get('deleted') and e.get('status') not in ('done', 'cancelled', 'retired')
                    and e.get('content') == item.get('content') and e.get('category') == cat), {})
    if not old and topic:
        old = next((e for e in document['entries'].values()
                    if not e.get('deleted') and e.get('status') not in ('done', 'cancelled', 'retired')
                    and e.get('category') == cat and e.get('topic', '').strip().casefold() == topic.casefold()
                    and ((item.get('kind') != 'task' and e.get('kind') != 'task') or e.get('content') == item.get('content'))), {})
    if old and not item.get('sources') and job.get('consolidation'):
        for field in ('status','kind','next_step','available_at','due_at','expires_at'):
            if field in item and item[field] != old.get(field):
                raise ValueError('结束事项或改变安排需要真实用户消息依据')
    if not old:
        _check_deleted_evidence(document, item, cat, topic, job, sources)
    merging = item.get('merge_from') or []
    if not isinstance(merging, list) or any(r not in refs for r in merging):
        raise ValueError('合并来源标签无效')
    merge_entries = [refs[r] for r in merging]
    if any(document['entries'].get(e['key']) != e for e in merge_entries):
        return None  # Never absorb an item edited/deleted since the model's snapshot.
    if any(e['key'] in absorbed for e in merge_entries):
        raise ValueError('合并来源已在本轮整理中合并，请引用保留项')
    if merge_entries and any(e.get('deleted') for e in merge_entries):
        raise ValueError('不能合并已删除资料')
    target_key = old.get('key')
    seen_keys = set()
    deduped = []
    for e in merge_entries:
        ek = e['key']
        if ek == target_key or ek in seen_keys:
            continue
        seen_keys.add(ek)
        deduped.append(e)
    return old, cat, topic, deduped


def _check_deleted_evidence(document, item, cat, topic, job, sources):
    deleted = [e for e in document['entries'].values() if e.get('deleted')]
    if not deleted:
        return
    cited = {sources[r] for r in item.get('sources', []) if isinstance(r, str) and r in sources}
    deleted_sources = {s for e in deleted for s in e.get('sources', []) if s != 'manual'}
    if cited & deleted_sources:
        raise ValueError('已删除事项的旧来源不能换编号新建；请使用新的用户确认')
    matching = [e for e in deleted if
                (topic and e.get('topic', '').strip().casefold() == topic.casefold()) or
                (e.get('category') == cat and e.get('content') == item.get('content'))]
    if not matching:
        return  # Unrelated barriers must not block evidence-preserving consolidation.
    _lineage(item, {}, job, sources)
    for entry in matching:
        barrier = (entry.get('source_ts', 0), entry.get('source_order', 0))
        for ref in item['sources']:
            evidence = (job.get('_source_times', {}).get(ref, 0), job.get('_source_orders', {}).get(ref, 0))
            # Acceptance order fences older queued/future-dated facts too;
            # timestamp + order also permits new confirmations in the same second.
            if evidence <= barrier or evidence[1] <= barrier[1]:
                raise ValueError('已删除事项需要删除后接受的新用户确认，旧来源不能恢复')


def _lineage(item, old, job, sources):
    refs = item.get('sources')
    if not refs and old and job.get('consolidation'):
        return old.get('sources', []), old.get('source_ts', 0)
    if not isinstance(refs, list) or not refs or any(not isinstance(r, str) or r not in sources for r in refs):
        raise ValueError('画像更新缺少有效用户来源')
    ids = list(dict.fromkeys(sources[r] for r in refs))
    if not job.get('digest') and job.get('source_id') and job['source_id'] not in ids:
        raise ValueError('本次变动必须有当前用户消息的依据，旧上下文只用于理解')
    confirmed = max(job.get('_source_times', {}).get(r, job['source_ts']) for r in refs)
    return ids, confirmed
