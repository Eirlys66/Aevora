import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import * as api from "../api";
import type { AtomicMemoryItem, AtomicMemoryRevision, DailyDomain } from "../api";
import "./AtomicMemoryPanel.css";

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

const WEEKDAYS = ["周日", "周一", "周二", "周三", "周四", "周五", "周六"];

const DOMAIN_COLOR_KEYS = new Set(["bond", "work", "life", "mood", "play", "social"]);
const DOMAIN_NAME_TO_KEY: Record<string, string> = {
  彼此关系: "bond",
  工作与项目: "work",
  生活与健康: "life",
  心境与自我: "mood",
  兴趣与玩乐: "play",
  人际与社交: "social",
};

function domainToneKey(systemKey?: string | null, domainName?: string): string {
  if (systemKey && DOMAIN_COLOR_KEYS.has(systemKey)) return systemKey;
  if (domainName && DOMAIN_NAME_TO_KEY[domainName]) return DOMAIN_NAME_TO_KEY[domainName];
  return "custom";
}

function parseSpokenDate(iso?: string | null): Date | null {
  if (!iso) return null;
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? null : d;
}

function formatDateGroupKey(item: AtomicMemoryItem): { key: string; label: string } {
  const d = parseSpokenDate(item.spoken_at) ?? parseSpokenDate(item.created_at);
  if (!d) return { key: "unknown", label: "日期未知" };
  const year = d.getFullYear();
  const month = d.getMonth() + 1;
  const day = d.getDate();
  const wk = WEEKDAYS[d.getDay()];
  const pad = (n: number) => String(n).padStart(2, "0");
  const key = `${year}-${pad(month)}-${pad(day)}`;
  const nowYear = new Date().getFullYear();
  const label = year === nowYear ? `${month}月${day}日 · ${wk}` : `${year}年${month}月${day}日 · ${wk}`;
  return { key, label };
}

function formatTimeHHMM(iso?: string | null): string {
  const d = parseSpokenDate(iso);
  if (!d) return "";
  return `${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}`;
}

function epistemicTone(status: string): string {
  if (status === "confirmed") return "confirmed";
  if (status === "suggestion") return "suggestion";
  if (status === "speculation") return "speculation";
  return "reported";
}

function triageTone(status: string): string {
  if (status === "pending") return "pending";
  if (status === "assigned") return "assigned";
  return "standalone";
}

function looksExpandable(text: string): boolean {
  return text.length > 96 || text.includes("\n");
}

type Props = {
  personaId: string;
  domainId?: string;
  onCloseGuard?: (guard: () => boolean) => void;
  onError: (text: string | null) => void;
  onChanged?: () => void;
};

export default function AtomicMemoryPanel({ personaId, domainId: controlledDomainId, onCloseGuard, onError, onChanged }: Props) {
  const [domains, setDomains] = useState<DailyDomain[]>([]);
  const [domainId, setDomainId] = useState(controlledDomainId ?? "");
  const [triageFilter, setTriageFilter] = useState("");
  const [cognitionFilter, setCognitionFilter] = useState("");
  const [search, setSearch] = useState("");
  const [query, setQuery] = useState("");
  const [offset, setOffset] = useState(0);
  const [items, setItems] = useState<AtomicMemoryItem[]>([]);
  const [total, setTotal] = useState(0);
  const [loading, setLoading] = useState(true);
  const [expandedIds, setExpandedIds] = useState<Record<string, boolean>>({});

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
  const sourcesRef = useRef<HTMLDetailsElement | null>(null);
  const pendingFocusSources = useRef(false);
  const [editPrecision, setEditPrecision] = useState<"day" | "month" | "year" | "range" | "unknown">("unknown");
  const [saving, setSaving] = useState(false);
  const [notice, setNotice] = useState("");
  const leaveState = useRef({ saving: false, dirty: false });
  leaveState.current = {
    saving,
    dirty: !!(
      editing &&
      detail &&
      (editContent !== detail.content ||
        editDomainId !== detail.domain_id ||
        editDate !== (detail.event_date ?? "") ||
        editDateEnd !== (detail.event_date_end ?? "") ||
        editPrecision !== detail.event_date_precision)
    ),
  };

  useEffect(() => {
    onCloseGuard?.(() => !leaveState.current.saving && (!leaveState.current.dirty || window.confirm("放弃尚未保存的原子记忆修订？")));
    return () => onCloseGuard?.(() => true);
  }, [onCloseGuard]);

  useEffect(() => {
    if (controlledDomainId !== undefined) {
      setDomainId(controlledDomainId);
    }
  }, [controlledDomainId]);

  useEffect(() => {
    ++detailGeneration.current;
    setSelectedId("");
    setDetail(null);
    setRevisions([]);
    setEditing(false);
    setSaving(false);
    setExpandedIds({});
    return () => {
      ++detailGeneration.current;
    };
  }, [personaId]);

  useEffect(() => {
    setOffset(0);
    setSelectedId("");
    setDetail(null);
    ++detailGeneration.current;
  }, [domainId]);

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

  const openDetail = useCallback(async (id: string, opts?: { edit?: boolean; focusSources?: boolean }) => {
    const generation = ++detailGeneration.current;
    setSelectedId(id);
    setDetail(null);
    setRevisions([]);
    setSaving(false);
    setEditing(false);
    setNotice("");
    pendingFocusSources.current = !!opts?.focusSources;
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
      if (opts?.edit) setEditing(true);
    } catch (err) {
      if (generation === detailGeneration.current && activePersona.current === personaId) {
        onError(err instanceof Error ? err.message : "读取原子记忆详情失败");
      }
    }
  }, [personaId, onError]);

  useEffect(() => {
    if (detail && pendingFocusSources.current && sourcesRef.current) {
      pendingFocusSources.current = false;
      sourcesRef.current.open = true;
      sourcesRef.current.scrollIntoView({ behavior: "smooth", block: "nearest" });
    }
  }, [detail]);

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
      if (generation === detailGeneration.current && activePersona.current === personaId) {
        onError(err instanceof Error ? err.message : "保存修订失败");
      }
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
      if (generation === detailGeneration.current && activePersona.current === personaId) {
        onError(err instanceof Error ? err.message : "删除失败");
      }
    } finally {
      if (generation === detailGeneration.current && activePersona.current === personaId) setSaving(false);
    }
  }

  const publicDomains = useMemo(
    () => domains.filter((d) => d.status === "active" && d.system_key !== "private"),
    [domains],
  );

  const groupedItems = useMemo(() => {
    const groups: { key: string; label: string; items: AtomicMemoryItem[] }[] = [];
    const byKey = new Map<string, { key: string; label: string; items: AtomicMemoryItem[] }>();
    for (const item of items) {
      const { key, label } = formatDateGroupKey(item);
      let g = byKey.get(key);
      if (!g) {
        g = { key, label, items: [] };
        byKey.set(key, g);
        groups.push(g);
      }
      g.items.push(item);
    }
    return groups;
  }, [items]);

  if (selectedId && detail && detail.id === selectedId && detail.persona_id === personaId) {
    return (
      <div className="memory-detail am-detail">
        <div className="memory-detail-head">
          <button
            type="button"
            className="daily-secondary"
            onClick={() => {
              ++detailGeneration.current;
              setSelectedId("");
              setDetail(null);
              setSaving(false);
            }}
          >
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
                {publicDomains.map((d) => (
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

        <details className="memory-existing" ref={sourcesRef} open>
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
      <form
        className="am-search-bar"
        onSubmit={(e) => {
          e.preventDefault();
          setOffset(0);
          setQuery(search);
        }}
      >
        <div className="am-search-input-wrap">
          <svg className="am-search-icon" viewBox="0 0 16 16" aria-hidden="true">
            <circle cx="7" cy="7" r="4.8" fill="none" stroke="currentColor" strokeWidth="1.4" />
            <path d="M10.7 10.7 14 14" fill="none" stroke="currentColor" strokeWidth="1.4" strokeLinecap="round" />
          </svg>
          <input
            className="am-search-input"
            value={search}
            onChange={(e) => setSearch(e.target.value)}
            placeholder="搜索正文、线索或实体"
            maxLength={200}
          />
        </div>
        <div className="am-search-controls">
          <select
            className="am-select"
            aria-label="整理状态"
            value={triageFilter}
            onChange={(e) => {
              setTriageFilter(e.target.value);
              setOffset(0);
            }}
          >
            <option value="">整理状态</option>
            <option value="pending">待夜间整理</option>
            <option value="assigned">已归入主题</option>
            <option value="standalone">独立碎事</option>
          </select>
          <select
            className="am-select"
            aria-label="认知内省状态"
            value={cognitionFilter}
            onChange={(e) => {
              setCognitionFilter(e.target.value);
              setOffset(0);
            }}
          >
            <option value="">认知状态</option>
            <option value="screened">已入认知内省</option>
            <option value="linked_t3">已沉淀 T3</option>
            <option value="unscreened">未经认知内省</option>
          </select>
          <button type="submit" className="am-btn am-btn--primary">查找</button>
          <button type="button" className="am-btn am-btn--icon" aria-label="刷新" title="刷新" onClick={() => void loadList()}>
            <svg viewBox="0 0 16 16" aria-hidden="true">
              <path d="M13.2 8a5.2 5.2 0 1 1-1.4-3.5M13.2 3.2v2.4h-2.4" fill="none" stroke="currentColor" strokeWidth="1.4" strokeLinecap="round" strokeLinejoin="round" />
            </svg>
          </button>
        </div>
      </form>

      <div className="am-domain-bar" role="group" aria-label="按域筛选">
        <button
          type="button"
          className={`am-domain-pill${domainId === "" ? " is-active" : ""}`}
          aria-pressed={domainId === ""}
          onClick={() => {
            setDomainId("");
            setOffset(0);
          }}
        >
          全部
        </button>
        {publicDomains.map((d) => {
          const tone = domainToneKey(d.system_key, d.name);
          const active = domainId === d.id;
          return (
            <button
              key={d.id}
              type="button"
              className={`am-domain-pill am-domain--${tone}${active ? " is-active" : ""}`}
              aria-pressed={active}
              onClick={() => {
                setDomainId(d.id);
                setOffset(0);
              }}
            >
              <span className="am-domain-dot" aria-hidden="true" />
              <span>{d.name}</span>
            </button>
          );
        })}
      </div>

      {loading ? (
        <p className="am-empty">正在读取原子记忆…</p>
      ) : items.length === 0 ? (
        <p className="am-empty">当前筛选下还没有原子记忆。</p>
      ) : (
        <div className="memory-list am-groups">
          {groupedItems.map((group) => (
            <section className="am-date-group" key={group.key}>
              <div className="am-date-header">
                <span>{group.label}</span>
                <span className="am-date-line" aria-hidden="true" />
              </div>
              <ul className="am-card-list">
                {group.items.map((item) => {
                  const tone = domainToneKey(item.domain_system_key, item.domain_name);
                  const timeStr = formatTimeHHMM(item.spoken_at);
                  const isExpanded = !!expandedIds[item.id];
                  const canExpand = looksExpandable(item.content);
                  const cues = Array.isArray(item.cues) ? item.cues.slice(0, 3) : [];
                  return (
                    <li className="am-card" key={item.id}>
                      <div className="am-card-top">
                        <div className="am-card-top-left">
                          <span className={`am-domain-tag am-domain--${tone}`}>{item.domain_name}</span>
                          {timeStr && <time className="am-card-time" dateTime={item.spoken_at}>{timeStr}</time>}
                        </div>
                        <div className="am-card-top-right">
                          <span className={`am-status-pill am-epistemic--${epistemicTone(item.epistemic_status)}`}>
                            {EPISTEMIC_LABELS[item.epistemic_status] ?? item.epistemic_status}
                          </span>
                          <span className={`am-status-pill am-triage--${triageTone(item.triage_status)}`}>
                            {TRIAGE_LABELS[item.triage_status] ?? item.triage_status}
                          </span>
                          {item.cognition_introspect_status && COGNITION_LABELS[item.cognition_introspect_status] && (
                            <span className="am-status-pill am-cognition-pill">
                              {COGNITION_LABELS[item.cognition_introspect_status]}
                              {(item.cognition_t3_ids?.length ?? 0) > 1 ? ` (${item.cognition_t3_ids!.length})` : ""}
                            </span>
                          )}
                          <span className="am-version">v{item.revision_no}</span>
                        </div>
                      </div>

                      <div className="am-card-middle">
                        <button
                          type="button"
                          className="am-card-body-btn"
                          onClick={() => void openDetail(item.id)}
                        >
                          <p className={`am-card-text${isExpanded ? " is-expanded" : ""}`}>
                            {item.content}
                          </p>
                        </button>
                        {canExpand && (
                          <button
                            type="button"
                            className="am-expand-btn"
                            aria-expanded={isExpanded}
                            onClick={() => setExpandedIds((prev) => ({ ...prev, [item.id]: !prev[item.id] }))}
                          >
                            {isExpanded ? "收起" : "展开"}
                          </button>
                        )}
                      </div>

                      <div className="am-card-bottom">
                        <div className="am-cues">
                          {cues.map((cue, idx) => (
                            <span className="am-cue" key={`${item.id}-cue-${idx}`}>#{cue}</span>
                          ))}
                        </div>
                        <div className="am-card-actions">
                          <button
                            type="button"
                            className="am-icon-btn"
                            aria-label="编辑"
                            title="编辑"
                            onClick={() => void openDetail(item.id, { edit: true })}
                          >
                            <svg viewBox="0 0 16 16" aria-hidden="true">
                              <path d="M11.3 2.5a1.5 1.5 0 0 1 2.1 2.1l-7.7 7.7-2.9.8.8-2.9 7.7-7.7Z" fill="none" stroke="currentColor" strokeWidth="1.3" strokeLinejoin="round" />
                            </svg>
                          </button>
                          <button
                            type="button"
                            className="am-icon-btn"
                            aria-label="查看来源"
                            title="查看来源"
                            onClick={() => void openDetail(item.id, { focusSources: true })}
                          >
                            <svg viewBox="0 0 16 16" aria-hidden="true">
                              <path d="M6.7 9.3a3 3 0 0 0 4.2 0l1.8-1.8a3 3 0 0 0-4.2-4.2L7.5 4.3M9.3 6.7a3 3 0 0 0-4.2 0L3.3 8.5a3 3 0 0 0 4.2 4.2l1-1" fill="none" stroke="currentColor" strokeWidth="1.3" strokeLinecap="round" />
                            </svg>
                          </button>
                          <button
                            type="button"
                            className="am-icon-btn"
                            aria-label="更多"
                            title="更多详情与修订"
                            onClick={() => void openDetail(item.id)}
                          >
                            <svg viewBox="0 0 16 16" aria-hidden="true">
                              <circle cx="3.5" cy="8" r="1.15" fill="currentColor" />
                              <circle cx="8" cy="8" r="1.15" fill="currentColor" />
                              <circle cx="12.5" cy="8" r="1.15" fill="currentColor" />
                            </svg>
                          </button>
                        </div>
                      </div>
                    </li>
                  );
                })}
              </ul>
            </section>
          ))}
        </div>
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
