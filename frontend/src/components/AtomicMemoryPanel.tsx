import { useCallback, useEffect, useRef, useState } from "react";
import * as api from "../api";
import type { AtomicMemoryItem, AtomicMemoryRevision, DailyDomain } from "../api";

const EPISTEMIC_LABELS: Record<string, string> = {
  confirmed: "已确认",
  reported: "已陈述",
  suggestion: "建议",
  speculation: "推测",
};

const TRIAGE_LABELS: Record<string, string> = {
  pending: "待夜间整理",
  assigned: "已归入主题",
  standalone: "独立碎事",
};

const COGNITION_LABELS: Record<string, string> = {
  linked_t3: "已沉淀 T3",
  screened: "已入认知内省",
};

const PRECISION_LABELS: Record<string, string> = {
  day: "精确到日",
  month: "精确到月",
  year: "精确到年",
  range: "时间范围",
  unknown: "时间不详",
};

type Props = {
  personaId: string;
  domainId?: string;
  onCloseGuard?: (guard:()=>boolean)=>void;
  onError: (text: string | null) => void;
  onChanged?: () => void;
};

export default function AtomicMemoryPanel({ personaId, domainId: controlledDomainId, onCloseGuard, onError, onChanged }: Props) {
  const [domains, setDomains] = useState<DailyDomain[]>([]);
  const [localDomainId, setDomainId] = useState("");
  const domainId = controlledDomainId ?? localDomainId;
  const [triageFilter, setTriageFilter] = useState("");
  const [cognitionFilter, setCognitionFilter] = useState("");
  const [search, setSearch] = useState("");
  const [query, setQuery] = useState("");
  const [offset, setOffset] = useState(0);
  const [items, setItems] = useState<AtomicMemoryItem[]>([]);
  const [total, setTotal] = useState(0);
  const [loading, setLoading] = useState(true);

  const [selectedId, setSelectedId] = useState("");
  const [detail, setDetail] = useState<AtomicMemoryItem | null>(null);
  const [revisions, setRevisions] = useState<AtomicMemoryRevision[]>([]);
  const [editing, setEditing] = useState(false);
  const [editContent, setEditContent] = useState("");
  const [editDomainId, setEditDomainId] = useState("");
  const [editDate, setEditDate] = useState("");
  const [editDateEnd, setEditDateEnd] = useState("");
  const detailGeneration = useRef(0);
  const listGeneration = useRef(0);
  const activePersona = useRef(personaId);
  activePersona.current = personaId;
  const [editPrecision, setEditPrecision] = useState<"day" | "month" | "year" | "range" | "unknown">("unknown");
  const [saving, setSaving] = useState(false);
  const [notice, setNotice] = useState("");
  const leaveState = useRef({saving:false,dirty:false});
  leaveState.current={saving,dirty:!!(editing&&detail&&(editContent!==detail.content||editDomainId!==detail.domain_id||editDate!==(detail.event_date??"")||editDateEnd!==(detail.event_date_end??"")||editPrecision!==detail.event_date_precision))};
  useEffect(()=>{
    onCloseGuard?.(()=>!leaveState.current.saving&&(!leaveState.current.dirty||window.confirm('放弃尚未保存的原子记忆修订？')));
    return()=>onCloseGuard?.(()=>true);
  },[onCloseGuard]);

  useEffect(() => {
    ++detailGeneration.current;
    setSelectedId(""); setDetail(null); setRevisions([]); setEditing(false); setSaving(false);
    return () => { ++detailGeneration.current; };
  }, [personaId]);

  useEffect(() => {setOffset(0);setSelectedId("");setDetail(null);++detailGeneration.current;}, [domainId]);

  useEffect(() => {
    void api.listDailyDomains(personaId)
      .then((list) => setDomains(list))
      .catch((err) => onError(err instanceof Error ? err.message : "读取域失败"));
  }, [personaId, onError]);

  const loadList = useCallback(async (signal?: AbortSignal) => {
    const generation = ++listGeneration.current;
    setLoading(true);
    try {
      const res = await api.listAtomicMemories(
        personaId,
        {
          domain_id: domainId || undefined,
          triage_status: triageFilter || undefined,
          cognition_status: cognitionFilter || undefined,
          q: query,
          offset,
          limit: 25,
        },
        signal,
      );
      if (!signal?.aborted && activePersona.current === personaId && generation === listGeneration.current) {
        setItems(res.items);
        setTotal(res.total);
      }
    } catch (err) {
      if (!signal?.aborted && generation === listGeneration.current) {
        onError(err instanceof Error ? err.message : "读取原子记忆失败");
      }
    } finally {
      if (!signal?.aborted && generation === listGeneration.current) setLoading(false);
    }
  }, [personaId, domainId, triageFilter, cognitionFilter, query, offset, onError]);

  useEffect(() => {
    const c = new AbortController();
    void loadList(c.signal);
    return () => c.abort();
  }, [loadList]);

  const openDetail = useCallback(async (id: string) => {
    const generation = ++detailGeneration.current;
    setSelectedId(id);
    setDetail(null); setRevisions([]); setSaving(false);
    setEditing(false);
    setNotice("");
    try {
      const [d, revs] = await Promise.all([
        api.getAtomicMemoryDetail(personaId, id),
        api.getAtomicMemoryRevisions(personaId, id),
      ]);
      if (generation !== detailGeneration.current || activePersona.current !== personaId || d.id !== id || d.persona_id !== personaId) return;
      setDetail(d);
      setRevisions(revs.revisions);
      setEditContent(d.content);
      setEditDomainId(d.domain_id);
      setEditDate(d.event_date ?? "");
      setEditDateEnd(d.event_date_end ?? "");
      setEditPrecision((d.event_date_precision as typeof editPrecision) || "unknown");
    } catch (err) {
      if (generation === detailGeneration.current && activePersona.current === personaId) onError(err instanceof Error ? err.message : "读取原子记忆详情失败");
    }
  }, [personaId, onError]);

  async function submitRevision() {
    if (!detail || detail.id !== selectedId || detail.persona_id !== personaId || saving || !editContent.trim()) return;
    const generation = detailGeneration.current;
    setSaving(true);
    setNotice("");
    try {
      const updated = await api.reviseAtomicMemory(personaId, detail.id, {
        content: editContent.trim(),
        expected_revision_id: detail.revision_id,
        expected_sha256: detail.content_sha256,
        domain_id: editDomainId || detail.domain_id,
        event_date: editPrecision === "unknown" ? null : editDate.trim(),
        event_date_precision: editPrecision,
        event_date_end: editPrecision === "range" ? editDateEnd.trim() : null,
      });
      const revs = await api.getAtomicMemoryRevisions(personaId, detail.id);
      if (generation !== detailGeneration.current || activePersona.current !== personaId) return;
      setDetail(updated);
      setRevisions(revs.revisions);
      setEditing(false);
      setNotice("已保存新修订；旧吸收标记已清空并重置为待夜间整理。");
      await loadList();
      if (generation === detailGeneration.current && activePersona.current === personaId) onChanged?.();
    } catch (err) {
      if (generation === detailGeneration.current && activePersona.current === personaId) onError(err instanceof Error ? err.message : "保存修订失败");
    } finally {
      if (generation === detailGeneration.current && activePersona.current === personaId) setSaving(false);
    }
  }

  async function removeItem() {
    if (!detail || detail.id !== selectedId || detail.persona_id !== personaId || saving || !window.confirm("确认删除这条原子记忆？所属整理批次的已整理进度不受影响。")) return;
    const generation = detailGeneration.current;
    setSaving(true);
    try {
      await api.deleteAtomicMemory(personaId, detail.id);
      if (generation !== detailGeneration.current || activePersona.current !== personaId) return;
      setSelectedId("");
      setDetail(null);
      await loadList();
      if (generation === detailGeneration.current && activePersona.current === personaId) onChanged?.();
    } catch (err) {
      if (generation === detailGeneration.current && activePersona.current === personaId) onError(err instanceof Error ? err.message : "删除失败");
    } finally {
      if (generation === detailGeneration.current && activePersona.current === personaId) setSaving(false);
    }
  }

  if (selectedId && detail && detail.id === selectedId && detail.persona_id === personaId) {
    return (
      <div className="memory-detail">
        <div className="memory-detail-head">
          <button type="button" className="daily-secondary" onClick={() => { ++detailGeneration.current; setSelectedId(""); setDetail(null); setSaving(false); }}>
            返回列表
          </button>
          <span className="daily-muted">
            {detail.domain_name} · {detail.event_date || PRECISION_LABELS[detail.event_date_precision] || "时间不详"} · {EPISTEMIC_LABELS[detail.epistemic_status] ?? detail.epistemic_status} · {TRIAGE_LABELS[detail.triage_status] ?? detail.triage_status}
          </span>
          {!editing && (
            <>
              <button type="button" className="daily-secondary" disabled={saving} onClick={() => setEditing(true)}>编辑修订</button>
              <button type="button" className="daily-secondary" disabled={saving} onClick={() => void removeItem()}>删除</button>
            </>
          )}
        </div>
        {notice && <p className="memory-notice" role="status">{notice}</p>}
        {editing ? (
          <div className="daily-form">
            <label>所属域
              <select value={editDomainId} onChange={(e) => setEditDomainId(e.target.value)}>
                {domains.filter((d) => d.status === "active").map((d) => (
                  <option key={d.id} value={d.id}>
                    {d.name}{d.system_key ? ` (${d.system_key})` : " (自定义)"}
                  </option>
                ))}
              </select>
            </label>
            <div className="memory-filters">
              <label>事件日期
                <input value={editDate} placeholder="YYYY-MM-DD / YYYY-MM / YYYY" onChange={(e) => setEditDate(e.target.value)} />
              </label>
              {editPrecision === "range" && <label>结束日期
                <input value={editDateEnd} placeholder="YYYY-MM-DD / YYYY-MM / YYYY" onChange={(e) => setEditDateEnd(e.target.value)} />
              </label>}
              <label>日期精度
                <select value={editPrecision} onChange={(e) => setEditPrecision(e.target.value as typeof editPrecision)}>
                  <option value="day">精确到日</option>
                  <option value="month">精确到月</option>
                  <option value="year">精确到年</option>
                  <option value="range">范围</option>
                  <option value="unknown">时间不详</option>
                </select>
              </label>
            </div>
            <label>正文（AI 第一人称）
              <textarea rows={4} value={editContent} maxLength={1200} onChange={(e) => setEditContent(e.target.value)} />
            </label>
            <div className="daily-profile-actions">
              <button type="button" className="daily-secondary" disabled={saving || !editContent.trim()} onClick={() => void submitRevision()}>
                {saving ? "保存中…" : "保存新修订"}
              </button>
              <button type="button" className="daily-secondary" disabled={saving} onClick={() => setEditing(false)}>取消</button>
            </div>
          </div>
        ) : (
          <div className="memory-body">
            <p>{detail.content}</p>
            {detail.cues.length > 0 && <p className="daily-muted">线索：{detail.cues.join(" / ")}</p>}
            {detail.entities.length > 0 && <p className="daily-muted">实体：{detail.entities.join(" · ")}</p>}
            <p className="daily-muted">
              重要度：{detail.importance.toFixed(2)} · 修订 v{detail.revision_no} · 发言时间：{detail.spoken_at}
              {detail.cognition_introspect_status && COGNITION_LABELS[detail.cognition_introspect_status]
                ? ` · ${COGNITION_LABELS[detail.cognition_introspect_status]}`
                : ""}
              {detail.cognition_screened_at ? `（${detail.cognition_screened_at.slice(0, 10)}）` : ""}
            </p>
            {(detail.cognition_t3_titles?.length ?? 0) > 0 && (
              <p className="daily-muted">关联认知（T3）：{detail.cognition_t3_titles!.join(" / ")}</p>
            )}
          </div>
        )}

        <details className="memory-existing" open>
          <summary>来源追溯（{detail.sources.length} 条消息 / {detail.assets.length} 个图片附件）</summary>
          {(detail.source_messages?.length ?? 0) > 0 ? (
            <ul className="memory-list">
              {detail.source_messages!.map((sm) => (
                <li key={`${sm.role}-${sm.message_id}`}>
                  <details>
                    <summary>
                      <strong>{sm.role === "user" ? "用户原话" : "助手回复"}</strong>
                      {` · 会话 ID：${sm.conversation_id}`}
                      {sm.created_at ? ` · ${new Date(sm.created_at).toLocaleString()}` : ""}
                    </summary>
                    <pre className="memory-source">{sm.content}</pre>
                  </details>
                </li>
              ))}
            </ul>
          ) : detail.sources.length === 0 ? (
            <p className="daily-muted">无关联消息引用。</p>
          ) : (
            <ul className="memory-list">
              {detail.sources.map((s) => (
                <li key={`${s.kind}-${s.message_id}`}>
                  <span>{s.kind === "user" ? "用户原话" : "助手回复"}：{s.message_id}</span>
                </li>
              ))}
            </ul>
          )}
        </details>

        {detail.emotion_cards && detail.emotion_cards.total > 0 && (
          <details className="memory-existing" open>
            <summary>挂靠的心语卡（{detail.emotion_cards.total}）</summary>
            <ul className="memory-list">
              {detail.emotion_cards.items.map((c) => (
                <li key={c.card_id}>{c.title} (v{c.revision_no})</li>
              ))}
            </ul>
          </details>
        )}

        <details className="memory-existing">
          <summary>历史修订（{revisions.length}）</summary>
          <ul className="memory-list">
            {revisions.map((r) => (
              <li key={r.revision_id}>
                v{r.revision_no} [{r.state === "current" ? "当前" : "历史"} · {r.edit_origin}] {r.content}
              </li>
            ))}
          </ul>
        </details>
      </div>
    );
  }

  return (
    <div className="atomic-panel">
      {controlledDomainId===undefined&&<div className="memory-filters" style={{ flexWrap: "wrap", gap: "8px", marginBottom: "8px" }}>
        <button
          type="button"
          className={domainId === "" ? "daily-primary" : "daily-secondary"}
          onClick={() => { setDomainId(""); setOffset(0); }}
        >
          全部域
        </button>
        {domains.filter((d) => d.status === "active").map((d) => (
          <button
            key={d.id}
            type="button"
            className={domainId === d.id ? "daily-primary" : "daily-secondary"}
            onClick={() => { setDomainId(d.id); setOffset(0); }}
          >
            {d.name}{d.system_key ? ` (${d.system_key})` : ""}
          </button>
        ))}
      </div>}

      <form className="memory-search" onSubmit={(e) => { e.preventDefault(); setOffset(0); setQuery(search); }}>
        <input value={search} onChange={(e) => setSearch(e.target.value)} placeholder="搜索原子记忆正文、线索或实体" maxLength={200} />
        <select aria-label="整理状态" value={triageFilter} onChange={(e) => { setTriageFilter(e.target.value); setOffset(0); }}>
          <option value="">全部整理状态</option>
          <option value="pending">待夜间整理</option>
          <option value="assigned">已归入主题</option>
          <option value="standalone">独立碎事</option>
        </select>
        <select aria-label="认知内省状态" value={cognitionFilter} onChange={(e) => { setCognitionFilter(e.target.value); setOffset(0); }}>
          <option value="">全部认知状态</option>
          <option value="screened">已入认知内省</option>
          <option value="linked_t3">已沉淀 T3</option>
          <option value="unscreened">未经认知内省</option>
        </select>
        <button type="submit" className="daily-secondary">查找</button>
        <button type="button" className="daily-secondary" onClick={() => void loadList()}>刷新</button>
      </form>

      {loading ? (
        <p className="daily-muted">正在读取原子记忆…</p>
      ) : items.length === 0 ? (
        <p className="daily-muted">当前筛选下还没有原子记忆。</p>
      ) : (
        <ul className="memory-list">
          {items.map((item) => (
            <li key={item.id}>
              <button type="button" className="memory-item-btn" onClick={() => void openDetail(item.id)}>
                <strong>[{item.domain_name}] {item.event_date || PRECISION_LABELS[item.event_date_precision] || "时间不详"}</strong>
                <span>{item.content}</span>
                <small className="daily-muted">
                  {EPISTEMIC_LABELS[item.epistemic_status] ?? item.epistemic_status} · {TRIAGE_LABELS[item.triage_status] ?? item.triage_status}
                  {item.cognition_introspect_status && COGNITION_LABELS[item.cognition_introspect_status] ? (
                    <> · <span className="badge">{COGNITION_LABELS[item.cognition_introspect_status]}{(item.cognition_t3_ids?.length ?? 0) > 1 ? ` (${item.cognition_t3_ids!.length})` : ""}</span></>
                  ) : null}
                  {" "}· v{item.revision_no}
                </small>
              </button>
            </li>
          ))}
        </ul>
      )}

      {total > 25 && (
        <div className="memory-pager">
          <button type="button" className="daily-secondary" disabled={offset === 0} onClick={() => setOffset(Math.max(0, offset - 25))}>上一页</button>
          <span className="daily-muted">{offset + 1}–{Math.min(offset + 25, total)} / {total}</span>
          <button type="button" className="daily-secondary" disabled={offset + 25 >= total} onClick={() => setOffset(offset + 25)}>下一页</button>
        </div>
      )}
    </div>
  );
}
