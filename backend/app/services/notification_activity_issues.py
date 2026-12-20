"""Human-readable incident summaries from existing ledgers; never execute recovery.

Raw exception text, model output and file paths are deliberately not selected.
Missing historical stages remain unknown; an extra attempt alone proves no failure.
"""


_ATOMIC_REASONS = {
    'profile_unavailable': ('准备整理模型', '记忆处理模型的配置不可用。'),
    'media_failed': ('理解图片', '本批图片的描述提取没有完成。'),
    'request_too_large': ('准备整理材料', '这批材料超过了模型一次能处理的容量。'),
    'single_turn_too_large': ('准备整理材料', '一个完整对话回合已超过可处理容量。'),
    'missing_sources': ('检查记忆依据', '生成的记忆缺少可核对的对话来源。'),
    'oversized_atomic_content': ('检查记忆内容', '生成的单条记忆超过了允许长度。'),
    'model_failed': ('生成或检查记忆', '模型调用或生成结果检查没有完成；旧记录未保存更细的阶段。'),
    'snapshot_write_failed': ('保存整理结果', '整理结果的保存没有完成。'),
    'commit_failed': ('发布原子记忆', '生成结果尚未成功发布为正式记忆。'),
    'lease_expired': ('发布前确认任务', '任务超过了本次处理的有效时间，未继续发布。'),
}
_SCOPE_ERRORS = {'scope_changed', 'scope_corrupt', 'scope_superseded', 't1_invalidated'}


def _entry(label, stage, message, outcome, next_step, at):
    return dict(label=label, stage=stage, message=message, outcome=outcome,
                next_step=next_step, at=at)


def atomic_issues(conn, row, rows, batches):
    # Events survive when the same row is reclaimed and its error_code is cleared.
    events = conn.execute(
        "SELECT d.digest,e.type,json_extract(e.payload,'$.code') AS code,e.created_at "
        "FROM daily_events e JOIN daily_distillations d "
        "ON d.id=json_extract(e.payload,'$.batch_id') AND d.conversation_id=e.conversation_id "
        "WHERE d.conversation_id=? AND COALESCE(d.operation_id,d.id)=? "
        "AND e.type IN ('daily.distillation.failed','daily.distillation.staged') ORDER BY e.seq",
        (row['conversation_id'], row['source_id']),
    ).fetchall()
    failures = {b['digest']: (b['error_code'], b['updated_at']) for b in rows
                if b['status'] in {'failed', 'staged'}}
    for event in events:
        failures[event['digest']] = (event['code'], event['created_at'])
    paused = conn.execute('SELECT distill_auto_paused FROM daily_conversations WHERE id=?',
                          (row['conversation_id'],)).fetchone()['distill_auto_paused']
    issues = []
    for index, batch in enumerate(batches, 1):
        failure = failures.get(batch['digest'])
        if not failure:
            continue
        code, stamp = failure
        code = code if isinstance(code, str) else None
        stage, message = _ATOMIC_REASONS.get(code, ('整理记忆', '这批整理未完成；旧记录没有保存可识别的具体失败阶段。'))
        if code in _SCOPE_ERRORS:
            stage, message = '核对原始对话', '原始材料已变动或无法核对，旧结果不能继续发布。'
        state = batch['status']
        if state == 'succeeded':
            outcome, step = '已恢复', '此前遇到问题的同批对话已整理完成，无需为这次失败再次重试。'
        elif state == 'staged':
            outcome, step = '结果已暂存', '生成结果已保留，尚未发布；再次整理时会复用暂存结果，无需重新生成。'
        elif state == 'running':
            outcome, step = '等待整理结果', '这批任务已重新领取，尚未记录完成；后续结果会更新在这里。'
        elif code in _SCOPE_ERRORS:
            outcome, step = '需重新整理', '请按当前对话重新整理；失效结果不会当作正式记忆。'
        elif paused:
            outcome, step = '自动整理已暂停', '后台不会自动重试，请检查相关设置后手动整理。'
        else:
            outcome, step = '本批未完成', '可以检查相关设置后手动整理；这条记录不代表已经自动恢复。'
        issues.append(_entry(f'第 {index} 批', stage, message, outcome, step,
                             batch['updated_at'] if state == 'succeeded' else stamp))
    return issues


def _nightly_stage(code, state):
    if code == 'invalid_material_contract':
        return '检查材料依据', '生成内容没有通过材料与引用检查。'
    if code == 'stale_reference':
        return '核对记忆版本', '原子记忆或主题版本已变化，这项旧计划已失效。'
    if code == 'imported_topic_locked':
        return '确认主题可否修改', '目标主题受保护，这项计划不会改写它。'
    if state == 'artifact_ready':
        return '发布主题摘要', '摘要已暂存，但发布没有完成。'
    if code == 'retries_exhausted':
        return '整理主题内容', '这项计划已达到重试上限；记录没有保存具体失败阶段。'
    return '生成、检查或发布主题', '这项整理遇到过问题；记录没有保存更细的失败阶段。'


def nightly_issues(run, items, *, enabled):
    issues = []
    active = run['status'] in {'planning', 'executing'}
    for index, item in enumerate(items, 1):
        state, code = item['status'], item['error_code']
        if not code and state not in {'failed', 'invalidated'}:
            continue
        stage, message = _nightly_stage(code, state)
        if state in {'succeeded', 'no_change'}:
            outcome = '已恢复'
            step = ('这项摘要已成功发布，无需为这次失败再次重试。' if state == 'succeeded'
                    else '重新检查后确认旧摘要已覆盖材料，本项已结束，无需新增摘要。')
        elif state == 'invalidated':
            outcome, step = '旧计划已失效', '本项不会继续发布；是否纳入后续计划，以后续整理记录为准。'
        elif state == 'failed':
            outcome, step = '本项已停止', '本项不会继续自动重试，需要进一步检查；其他已发布结果保留。'
        elif state == 'merged':
            outcome, step = '已合并到其他计划', '本项不再单独执行，请查看本轮其他计划的结果。'
        else:
            outcome = '结果已暂存' if state == 'artifact_ready' else '等待继续整理'
            if not active:
                step = '本轮已结束，不会再自动续跑本项，需要进一步检查。'
            elif not enabled:
                step = '夜间整理开关已关闭；后续自动续跑需先开启，已在执行的任务可能继续。'
            else:
                step = '后台后续轮次会尝试继续；实际完成后会更新结果。'
            if state == 'artifact_ready':
                step += ' 已暂存的摘要会用于继续发布，无需重新生成。'
        issues.append(_entry(f'计划第 {index} 项', stage, message, outcome, step, item['updated_at']))
    if (active and run['fail_count']) or run['status'] == 'failed':
        stopped = run['status'] == 'failed'
        stage = '规划整理任务' if run['status'] == 'planning' else '规划或续接整理'
        if run['fail_count']:
            message = f"连续续跑失败 {run['fail_count']} 次。"
        elif issues:
            message = '本轮存在未完成的整理；具体原因见本轮异常项。'
        else:
            message = '本轮整理未完成；旧记录没有保存更细的失败阶段。'
        step = ('本轮已停止自动续跑，需要进一步检查。' if stopped else
                '夜间整理开关已关闭，后续自动续跑需先开启。' if not enabled else
                '后台后续轮次会尝试继续。')
        issues.append(_entry('本轮整理', stage, message, '本轮已停止' if stopped else '等待继续整理', step, run['updated_at']))
    return issues
