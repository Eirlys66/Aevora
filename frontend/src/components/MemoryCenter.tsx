import { useCallback, useEffect, useRef, useState } from "react";
import * as api from "../api";
import type { MemoryDetail, MemoryItem, MemoryKind, MemoryLink, MemoryRevision } from "../api";
import MarkdownMessage from "./MarkdownMessage";
import MessageRecall from "./MessageRecall";
import AtomicMemoryPanel from "./AtomicMemoryPanel";
import TopicDigestPanel from "./TopicDigestPanel";
import TopicLinksPanel from "./TopicLinksPanel";
import TopicReviewPanel from "./TopicReviewPanel";
import ReflectionReviewPanel from "./ReflectionReviewPanel";
import CognitionReviewPanel from "./CognitionReviewPanel";
import PrivateLettersPanel from "./PrivateLettersPanel";
import MemoryDomainBrowser from "./MemoryDomainBrowser";
import "./MemoryCenter.css";

type StageGroup = {
  id: string;
  label: string;
  items: { kind: MemoryKind; label: string; intro: string }[];
};

const stageGroups: StageGroup[] = [
  {
    id: "vault",
    label: "记忆库",
    items: [
      { kind: "topic", label: "主题摘要", intro: "按主题沉淀的连续经历与结论，支持按域筛选、查看每周回顾与撤销合并。" },
      { kind: "atomic", label: "原子记忆", intro: "按域结构化沉淀的单条事实记忆，支持修订、来源追溯与心语卡挂靠。" },
    ],
  },
  {
    id: "cognition",
    label: "长期认知",
    items: [
      { kind: "core", label: "核心记忆", intro: "长期常驻的核心自我与关系记忆，以及与认知的关联。" },
      { kind: "cognition", label: "认知", intro: "阶段性提炼的稳定认知结论、来源与月度整理状态。" },
      { kind: "card", label: "心语卡", intro: "挂靠记忆或主题的表达与反思；反思卡可进一步整理为认知。" },
    ],
  },
  {
    id: "private",
    label: "私密",
    items: [
      { kind: "letters", label: "暗房信箱", intro: "AI 写给你的私密信：可以定时显影，由你主动拆封。" },
    ],
  },
  {
    id: "system",
    label: "系统记录",
    items: [
      { kind: "batch", label: "整理批次", intro: "后台从哪些对话开始整理、以及每批产出的技术记录。" },
    ],
  },
];

const stages = stageGroups.flatMap((g) => g.items);
const names = Object.fromEntries(stages.map((s) => [s.kind, s.label]));
const statusNames: Record<string, string> = {
  active: "有效", archived: "已归档", writing: "保存中", inconsistent: "需要检查",
  current: "当前版本", superseded: "历史版本", running: "处理中", staged: "产物已暂存",
  succeeded: "已完成", failed: "失败", pending: "待处理", judging: "判定中", judged: "已判定",
  stalled: "等待处理", candidate: "候选", inactive: "非活跃", artifact_ready: "等待发布",
  coverage_ready: "覆盖检查已完成", synthesizing: "正在综合", published: "已发布",
  declined: "本次不建摘要", aborted: "已作废", expired_pending: "过期待核实",
  discarded: "已放弃", saved: "已保存", ok: "正常", needs_recheck: "需要复核",
};
const statusOptionsByKind: Record<string, string[]> = {
  batch: ["running", "staged", "succeeded", "failed"],
  topic: ["active", "candidate", "archived"],
  card: ["active", "archived", "writing", "inconsistent"],
  cognition: ["active", "inactive", "archived"],
  core: ["active", "archived"],
};
const promptKeyByKind: Record<string, string> = {
  batch: "distill_atomic", atomic: "distill_atomic", topic: "nightly_digest",
  card: "reflection", cognition: "cognition_plan", core: "core_residency",
};
const label = (value: string) => statusNames[value] ?? value;
const message = (error: unknown) => (error instanceof Error ? error.message : "读取失败，请重试");


const folderPalette: Record<string, { tab: string; body: string; stroke: string; glyph: string }> = {
  topic: { tab: "#b7cce4", body: "#dde9f5", stroke: "#58789c", glyph: "M12 10.5 13 13l2.5 1-2.5 1-1 2.5-1-2.5-2.5-1 2.5-1 1-2.5Z" },
  atomic: { tab: "#e7c0aa", body: "#f6e3d7", stroke: "#9b644d", glyph: "M8 12h8M8 15h5M8 10h8" },
  core: { tab: "#cfbddd", body: "#e8dff1", stroke: "#755a8f", glyph: "M12 11a2.5 2.5 0 1 1 0 5 2.5 2.5 0 0 1 0-5Zm0-1.5v-1M12 17.5v1M9 13.5H8M16 13.5h-1" },
  cognition: { tab: "#bad0ae", body: "#dcead4", stroke: "#4c7244", glyph: "M12 17v-5m0 0c0-2 2-3.5 4-3.5-.3 2-1.8 3.5-4 3.5Zm0 0c0-1.6-1.5-2.8-3.3-2.9.2 1.6 1.4 2.9 3.3 2.9Z" },
  card: { tab: "#e6cf8f", body: "#f6ebd0", stroke: "#94742d", glyph: "M12 17v-4.5m0 0c1.4-2 3.2-2.2 3.6-2.2-.2 1.8-1.4 3.2-3.6 3.2m0-1c-1.4-2-3.2-2.2-3.6-2.2.2 1.8 1.4 3.2 3.6 3.2" },
  letters: { tab: "#dfb3b4", body: "#f2dede", stroke: "#8f4b50", glyph: "M7.5 11h9v6h-9v-6Zm0 1 4.5 3 4.5-3" },
  batch: { tab: "#d4c3aa", body: "#ebe2d3", stroke: "#735f46", glyph: "M8.5 11.5h7M8.5 14h7M8.5 16.5h4.5" },
};

function MemoryFolderIcon({ kind }: { kind: string }) {
  const c = folderPalette[kind] ?? folderPalette.batch;
  return (
    <svg className="memory-folder-svg" viewBox="0 0 24 22" width="32" height="28" fill="none" aria-hidden="true">
      <path d="M2.5 5.2A1.8 1.8 0 0 1 4.3 3.4h4.7l1.8 2h8.9a1.8 1.8 0 0 1 1.8 1.8v2.2h-19V5.2Z" fill={c.tab} stroke={c.stroke} strokeWidth="1.15" />
      <rect x="2.5" y="7.4" width="19" height="12.2" rx="2.4" fill={c.body} stroke={c.stroke} strokeWidth="1.2" />
      <path d={c.glyph} stroke={c.stroke} strokeWidth="1.25" strokeLinecap="round" strokeLinejoin="round" />
    </svg>
  );
}

type TopicSubTab = "list" | "reviews" | "links";

export default function MemoryCenter({
  personaId, initialKind = "topic", initialKindExplicit = false, initialSelection, conversationId = "", onError, onCloseGuard, onOpenPrompts,
}: {
  personaId: string; initialKind?: MemoryKind; initialKindExplicit?: boolean; initialSelection?: MemoryLink; conversationId?: string;
  onError: (text: string | null) => void; onCloseGuard?: (guard: () => boolean) => void; onOpenPrompts?: (key: string) => void;
}) {
  const [kind, setKind] = useState<MemoryKind>(initialKind);
  const [topicTab, setTopicTab] = useState<TopicSubTab>("list");
  const [domainId, setDomainId] = useState("");
  const [counts, setCounts] = useState<Record<string, number>>({});
  const [lettersReady, setLettersReady] = useState(0);
  const [items, setItems] = useState<MemoryItem[]>([]);
  const [total, setTotal] = useState(0);
  const [offset, setOffset] = useState(0);
  const [search, setSearch] = useState("");
  const [query, setQuery] = useState("");
  const [filters, setFilters] = useState({ status: "", since: "", until: "" });
  const [mobileView, setMobileView] = useState<"home" | "list">(initialSelection || initialKindExplicit ? "list" : "home");
  const [filterOpen, setFilterOpen] = useState(false);
  const [thisConversation, setThisConversation] = useState(false);
  const [trail, setTrail] = useState<MemoryLink[]>(initialSelection ? [initialSelection] : []);
  const selected = trail[trail.length - 1];
  const [detail, setDetail] = useState<MemoryDetail | null>(null);
  const [history, setHistory] = useState<MemoryRevision[]>([]);
  const [historyMore, setHistoryMore] = useState(false);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [editing, setEditing] = useState(false);
  const [title, setTitle] = useState("");
  const [body, setBody] = useState("");
  const [saving, setSaving] = useState(false);
  const [extraBusy, setExtraBusy] = useState(false);
  const savedRevision = useRef("");
  const [notice, setNotice] = useState("");
  const [refresh, setRefresh] = useState(0);
  const saveKey = useRef("");
  const mounted = useRef(true);
  const detailRequests = useRef<AbortController[]>([]);
  const atomicLeaveGuard = useRef<() => boolean>(() => true);
  const registerAtomicGuard = useCallback((guard: () => boolean) => { atomicLeaveGuard.current = guard; }, []);
  const dirty = editing && detail && (title !== detail.title || body !== detail.edit_body);
  const allowLeave = () => atomicLeaveGuard.current() && !saving && (!dirty || window.confirm("放弃尚未保存的修改？"));
  const guardState = useRef({ dirty: false, saving: false });
  guardState.current = { dirty: !!dirty, saving };

  useEffect(() => {
    onCloseGuard?.(() => atomicLeaveGuard.current() && !guardState.current.saving && (!guardState.current.dirty || window.confirm("放弃尚未保存的修改？")));
    return () => onCloseGuard?.(() => true);
  }, [onCloseGuard]);

  async function readSourcePage(bodyOffset: number) {
    if (loading || !selected || selected.kind !== "import_source") return;
    const controller = new AbortController();
    detailRequests.current.push(controller);
    setLoading(true); setError(null);
    try {
      const next = await api.getMemoryDetail(personaId, selected, controller.signal, 0, bodyOffset);
      if (!controller.signal.aborted && mounted.current) setDetail(next);
    } catch (e) { if (!controller.signal.aborted) setError(message(e)); }
    finally {
      detailRequests.current = detailRequests.current.filter((c) => c !== controller);
      if (!controller.signal.aborted) setLoading(false);
    }
  }

  const stage = stages.find((s) => s.kind === kind) ?? stages[0];

  useEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; detailRequests.current.forEach((c) => c.abort()); };
  }, []);

  useEffect(() => {
    const c = new AbortController();
    void api.getMemoryOverview(personaId, c.signal).then((r) => setCounts(r.counts)).catch((e) => { if (!c.signal.aborted) setError(message(e)); });
    return () => c.abort();
  }, [personaId, refresh]);

  useEffect(() => {
    const c = new AbortController();
    const read = () => void api.getPrivateLettersReadyCount(personaId, c.signal).then((n) => { if (!c.signal.aborted) setLettersReady(n); }).catch(() => {});
    read();
    window.addEventListener("focus", read);
    return () => { c.abort(); window.removeEventListener("focus", read); };
  }, [personaId, refresh]);

  const shouldLoadStandardList = kind !== "letters" && kind !== "atomic" && !(kind === "topic" && topicTab !== "list");

  useEffect(() => {
    if (!shouldLoadStandardList) { setItems([]); setTotal(0); setLoading(false); return; }
    const c = new AbortController();
    setLoading(true); setError(null); setItems([]);
    void api.listMemoryItems(personaId, kind, offset, query, thisConversation && kind === "batch" ? conversationId : "", c.signal, {
      ...filters, ...(kind === "topic" && domainId ? { domain_id: domainId } : {}),
    })
      .then((r) => { if (!c.signal.aborted) { setItems(r.items); setTotal(r.total); } })
      .catch((e) => { if (!c.signal.aborted) setError(message(e)); })
      .finally(() => { if (!c.signal.aborted) setLoading(false); });
    return () => c.abort();
  }, [personaId, kind, topicTab, shouldLoadStandardList, offset, query, thisConversation, conversationId, refresh, filters, domainId]);

  useEffect(() => {
    detailRequests.current.forEach((c) => c.abort()); detailRequests.current = [];
    setExtraBusy(false); setEditing(false); setDetail(null); setError(null); setNotice("");
    if (!selected) return;
    const c = new AbortController();
    setLoading(true);
    void api.getMemoryDetail(personaId, selected, c.signal)
      .then((r) => {
        if (c.signal.aborted) return;
        setDetail(r); setHistory(r.history.items); setHistoryMore(r.history.has_more);
        if (r.revision_id === savedRevision.current) setNotice("已保存新版本，历史与来源已保留。");
      })
      .catch((e) => { if (!c.signal.aborted) setError(message(e)); })
      .finally(() => { if (!c.signal.aborted) setLoading(false); });
    return () => c.abort();
  }, [personaId, selected, refresh]);

  function choose(next: MemoryKind) {
    if (!allowLeave()) return false;
    if (next !== "atomic" && next !== "topic") setDomainId("");
    setKind(next);
    if (next === "topic") setTopicTab("list");
    setFilters((f) => ({ ...f, status: "" }));
    setOffset(0); setQuery(""); setSearch(""); setTrail([]);
    setMobileView("list");
    return true;
  }
  function open(item: MemoryLink) { if (!allowLeave()) return; setTrail((old) => [...old, item]); }
  function back() { if (!allowLeave()) return; setTrail((old) => old.slice(0, -1)); }

  async function more(part: "history" | "links") {
    if (!detail || !selected || extraBusy) return;
    const c = new AbortController(); detailRequests.current.push(c); setExtraBusy(true);
    try {
      if (part === "history") {
        const r = await api.getMemoryHistory(personaId, selected, history.length, c.signal);
        if (!c.signal.aborted) { setHistory((old) => [...old, ...r.items]); setHistoryMore(r.has_more); }
      } else {
        const r = await api.getMemoryDetail(personaId, selected, c.signal, detail.links.length);
        if (!c.signal.aborted) setDetail((old) => (old ? { ...old, links: [...old.links, ...r.links], links_has_more: r.links_has_more } : old));
      }
    } catch (e) { if (!c.signal.aborted) setError(message(e)); }
    finally { if (!c.signal.aborted) setExtraBusy(false); }
  }

  async function save() {
    if (!detail?.revision_id || !selected || saving) return;
    setSaving(true); setError(null);
    try {
      const r = await api.correctMemoryText(personaId, selected, {
        title, body, expected_revision_id: detail.revision_id, idempotency_key: saveKey.current,
      });
      if (!mounted.current) return;
      savedRevision.current = r.revision_id; setEditing(false);
      setTrail((old) => [...old.slice(0, -1), { ...selected, revision_id: r.revision_id }]);
      setRefresh((n) => n + 1);
    } catch (e) { if (mounted.current) setError(message(e)); }
    finally { if (mounted.current) setSaving(false); }
  }

  const hasDateFilter = Boolean(filters.since || filters.until);
  const statusOptions = statusOptionsByKind[kind] ?? [];
  const showDomainFilter = kind === "atomic" || (kind === "topic" && topicTab === "list");
  const hasSideFilters = kind !== "letters" && !(kind === "topic" && topicTab !== "list");
  const activeFilterCount =
    (shouldLoadStandardList && filters.status ? 1 : 0) +
    (shouldLoadStandardList && hasDateFilter ? 1 : 0) +
    (domainId && showDomainFilter ? 1 : 0) +
    (shouldLoadStandardList && thisConversation && kind === "batch" ? 1 : 0);

  function changeDomain(id: string) {
    if (!allowLeave()) return;
    setDomainId(id);
    setOffset(0);
  }

  function resetAllFilters() {
    if (domainId && !allowLeave()) return;
    setFilters({ status: "", since: "", until: "" });
    setDomainId("");
    setThisConversation(false);
    setOffset(0);
  }

  return (
    <div
      className="memory-center"
      data-mobile-view={selected ? "detail" : mobileView}
      data-filter-open={filterOpen && !selected && hasSideFilters ? "true" : "false"}
    >
      <div className="memory-shell">
        <aside className="memory-sidebar" aria-label="记忆档案室目录">
          <div className="memory-archive-hero">
            <img className="memory-archive-banner" src="/memory-archive/banner.webp" alt="" draggable={false} />
            <div className="memory-archive-scrim" aria-hidden="true" />
            <div className="memory-archive-plaque">
              <span className="memory-archive-eyebrow">ARCHIVE CARRIAGE</span>
              <h3>记忆档案室</h3>
            </div>
          </div>

          <nav className="memory-nav-groups" aria-label="记忆架构分区">
            {stageGroups.map((group) => (
              <div key={group.id} className="memory-nav-group">
                <span className="memory-nav-group-label">{group.label}</span>
                <div className="memory-stages">
                  {group.items.map((s) => (
                    <button key={s.kind} type="button" data-kind={s.kind} aria-current={kind === s.kind ? "page" : undefined} disabled={saving} onClick={() => choose(s.kind)}>
                      <MemoryFolderIcon kind={s.kind} />
                      <span className="memory-stage-label">{s.label}</span>
                      <small>{s.kind === "letters" ? (lettersReady > 0 ? lettersReady : "") : counts[s.kind] ?? "…"}</small>
                    </button>
                  ))}
                </div>
              </div>
            ))}
          </nav>
        </aside>

        <div className="memory-main">
          {!selected ? (
            <>
              <header className="memory-main-bar">
                <div className="memory-main-bar-left">
                  <button type="button" className="memory-mobile-back" onClick={() => setMobileView("home")}>
                    ← 档案室
                  </button>
                  <h3>{stage.label}</h3>
                  {kind !== "letters" && counts[kind] !== undefined && <span className="memory-count-badge">{counts[kind]}</span>}
                </div>
                <div className="memory-main-bar-actions">
                  {shouldLoadStandardList && (
                    <button type="button" className="memory-bar-btn" onClick={() => setRefresh((n) => n + 1)}>
                      刷新
                    </button>
                  )}
                  {hasSideFilters && (
                    <button
                      type="button"
                      className={`memory-bar-btn memory-filter-toggle${filterOpen ? " is-open" : ""}${activeFilterCount > 0 ? " has-active" : ""}`}
                      aria-expanded={filterOpen}
                      onClick={() => setFilterOpen((v) => !v)}
                    >
                      <span>{filterOpen ? "收起筛选" : "筛选"}</span>
                      {activeFilterCount > 0 && <em className="memory-filter-dot">{activeFilterCount}</em>}
                    </button>
                  )}
                </div>
              </header>

              {kind === "topic" && (
                <div className="memory-subtabs" role="tablist" aria-label="主题摘要子视图">
                  <button type="button" role="tab" aria-selected={topicTab === "list"} onClick={() => setTopicTab("list")}>主题列表</button>
                  <button type="button" role="tab" aria-selected={topicTab === "reviews"} onClick={() => setTopicTab("reviews")}>每周回顾</button>
                  <button type="button" role="tab" aria-selected={topicTab === "links"} onClick={() => setTopicTab("links")}>跨域连线与后台概览</button>
                </div>
              )}

              {kind === "atomic" && (
                <AtomicMemoryPanel key={`${personaId}:${refresh}`} personaId={personaId} domainId={domainId}
                  onCloseGuard={registerAtomicGuard} onError={onError} onChanged={() => setRefresh((n) => n + 1)} />
              )}
              {kind === "letters" && (
                <PrivateLettersPanel personaId={personaId} onError={onError} onChanged={() => setRefresh((n) => n + 1)} onReadyCount={setLettersReady} />
              )}
              {kind === "topic" && topicTab === "reviews" && (
                <TopicReviewPanel personaId={personaId} refresh={refresh} onOpenTopic={open} onChanged={() => setRefresh((n) => n + 1)} onError={onError} />
              )}
              {kind === "topic" && topicTab === "links" && (
                <div className="memory-topic-extras">
                  <section className="memory-extra-card">
                    <h4>主题跨域连线</h4>
                    <TopicLinksPanel key={`links:${refresh}`} personaId={personaId} onError={onError} />
                  </section>
                  <details className="memory-existing">
                    <summary>后台整理状态与全人格摘要速览</summary>
                    <TopicDigestPanel key={`digests:${refresh}`} personaId={personaId} onError={onError} />
                  </details>
                </div>
              )}

              {shouldLoadStandardList && (
                <>
                  {kind === "card" && (
                    <details className="memory-existing" open={initialKind === "card" || undefined}>
                      <summary>选择反思卡进行整理</summary>
                      <ReflectionReviewPanel key={refresh} personaId={personaId} onError={onError} />
                    </details>
                  )}
                  {kind === "cognition" && (
                    <details className="memory-existing">
                      <summary>月度认知整理状态</summary>
                      <CognitionReviewPanel key={refresh} personaId={personaId} onError={onError} />
                    </details>
                  )}

                  <form className="memory-search" onSubmit={(e) => { e.preventDefault(); setOffset(0); setQuery(search); }}>
                    <label className="aevora-visually-hidden" htmlFor="memory-search">{kind === "batch" ? "按会话 ID 查找" : "按标题查找"}</label>
                    <input id="memory-search" value={search} onChange={(e) => setSearch(e.target.value)} placeholder={kind === "batch" ? "按会话 ID 查找…" : "搜索标题关键词…"} maxLength={200} />
                    <button type="submit" className="daily-secondary">查找</button>
                  </form>

                  {!loading && !error && !items.length && (
                    <p className="memory-empty">{query || filters.status || hasDateFilter || domainId ? "当前筛选条件下没有记录。" : "这个人格还没有这类记录。"}</p>
                  )}

                  <div className="memory-list">
                    {items.map((item) => (
                      <button type="button" key={item.id} className="memory-row-card" onClick={() => open(item)}>
                        <span className="memory-row-main">
                          <strong>{item.title}</strong>
                          <small>{new Date(item.created_at).toLocaleString()}</small>
                        </span>
                        <span className={`memory-status memory-status-${item.status}`}>{label(item.status)}</span>
                      </button>
                    ))}
                  </div>

                  {total > 0 && (
                    <div className="memory-pagination">
                      <span>共 {total} 条 · 第 {Math.floor(offset / 20) + 1} 页</span>
                      <div>
                        <button type="button" className="daily-secondary" disabled={loading || offset === 0} onClick={() => setOffset((n) => Math.max(0, n - 20))}>上一页</button>
                        <button type="button" className="daily-secondary" disabled={loading || offset + items.length >= total} onClick={() => setOffset((n) => n + 20)}>下一页</button>
                      </div>
                    </div>
                  )}
                </>
              )}
            </>
          ) : (
        <>
          <div className="memory-detail-topbar">
            <button type="button" className="daily-secondary" disabled={saving} onClick={back}>← 返回{trail.length > 1 ? "上一条记录" : stage.label}</button>
            <p className="memory-trail">{trail.map((t) => names[t.kind] ?? (t.kind === "import_source" ? "外部文件证据" : "原始对话")).join(" / ")}</p>
          </div>

          {detail && (
            <article className="memory-detail">
              <header>
                <div>
                  <h3>{detail.title}</h3>
                  <span>{label(detail.status)}{detail.revision_no ? ` · 版本 ${detail.revision_no} · ${label(detail.revision_state ?? "")}` : ""}</span>
                </div>
                {!editing && detail.editable && (
                  <button type="button" className="daily-secondary" onClick={() => { setTitle(detail.title); setBody(detail.edit_body); saveKey.current = api.newIdempotencyKey(); setEditing(true); }}>
                    编辑当前版本
                  </button>
                )}
              </header>
              {detail.conversation_id && <p className="memory-note">会话 ID：{detail.conversation_id}</p>}
              {detail.notes.map((note, i) => <p key={i} className="memory-note">{note}</p>)}
              {notice && <p className="topic-review-notice" role="status">{notice}</p>}

              {editing ? (
                <form className="memory-editor" onSubmit={(e) => { e.preventDefault(); void save(); }}>
                  <label>标题<input required maxLength={200} value={title} disabled={saving} onChange={(e) => { setTitle(e.target.value); saveKey.current = api.newIdempotencyKey(); }} /></label>
                  <label>正文<textarea required rows={12} maxLength={detail.body_limit ?? 100000} value={body} disabled={saving} onChange={(e) => { setBody(e.target.value); saveKey.current = api.newIdempotencyKey(); }} /></label>
                  {detail.kind === "core" && <small>核心记忆沿用第一人称表达。</small>}
                  <p>保存会生成新版本，保留历史与来源。已有下游内容不会立即重写；新版按后续流程参与处理。</p>
                  <div className="memory-actions">
                    <button className="daily-primary" disabled={saving || !dirty}>{saving ? "正在保存…" : "保存为新版本"}</button>
                    <button type="button" className="daily-secondary" disabled={saving} onClick={() => { if (allowLeave()) setEditing(false); }}>取消编辑</button>
                  </div>
                </form>
              ) : (
                <>
                  {detail.body ? (["user", "assistant", "import_source"].includes(detail.kind) ? <pre className="memory-source">{detail.body}</pre> : <MarkdownMessage content={detail.revision_id ? detail.edit_body : detail.body} />) : <p className="memory-empty">这条记录尚无已保存正文。</p>}
                </>
              )}

              {detail.kind === "import_source" && (
                <div className="memory-pagination">
                  <button className="daily-secondary" disabled={loading || !(detail.source_offset_chars ?? 0)} onClick={() => void readSourcePage(Math.max(0, (detail.source_offset_chars ?? 0) - 8000))}>上一段证据</button>
                  <button className="daily-secondary" disabled={loading || !detail.source_has_more} onClick={() => void readSourcePage(detail.source_next_offset_chars ?? 0)}>下一段证据</button>
                </div>
              )}
              {detail.kind === "assistant" && detail.conversation_id && <MessageRecall key={detail.id} conversationId={detail.conversation_id} messageId={detail.id} />}
              {detail.records.length > 0 && (
                <section className="memory-records"><h4>处理记录</h4>{detail.records.map((r, i) => <div key={i}><strong>{r.title}</strong><p>{r.text}</p></div>)}{detail.records_truncated && <p>这里只展示最近100条处理记录。</p>}</section>
              )}
              {detail.links.length > 0 && (
                <section><h4>来源与关联</h4><div className="memory-links">{detail.links.map((link, i) => <button type="button" key={`${link.kind}:${link.id}:${link.revision_id}:${i}`} disabled={saving} onClick={() => open(link)}><strong>{link.title}</strong><small>{link.relation}</small></button>)}</div>{detail.links_has_more && <button className="daily-secondary" disabled={extraBusy || saving} onClick={() => void more("links")}>查看更多关联</button>}</section>
              )}
              {!!detail.revision_id && (
                <section>
                  <h4>版本历史</h4>
                  {detail.revision_state === "superseded" && <button className="daily-secondary" disabled={saving} onClick={() => open({ ...detail, revision_id: null })}>查看当前版本</button>}
                  <div className="memory-versions">{history.map((r) => <button type="button" key={r.id} disabled={saving || r.id === detail.revision_id} onClick={() => open({ ...detail, revision_id: r.id })}>版本 {r.revision_no} · {label(r.state)}<small>{new Date(r.created_at).toLocaleString()} · {r.edit_actor ? { owner: "人工", assistant: "助手", nightly: "后台整理" }[r.edit_actor] : "操作者未记录"}</small></button>)}</div>
                  {historyMore && <button className="daily-secondary" disabled={extraBusy || saving} onClick={() => void more("history")}>更早版本</button>}
                </section>
              )}
            </article>
          )}
        </>
      )}

          {loading && <p className="daily-muted" role="status">正在读取记忆记录…</p>}
          {error && (
            <div role="alert" className="memory-error">
              <p>{error}</p>
              <button type="button" className="daily-secondary" disabled={saving} onClick={() => { if (allowLeave()) setRefresh((n) => n + 1); }}>重新读取</button>
              {editing && <p>修改内容仍在编辑框中。版本冲突时请先复制草稿，再重新读取核对。</p>}
            </div>
          )}
        </div>

        {!selected && hasSideFilters && (
          <>
            {filterOpen && <div className="memory-filter-scrim" onClick={() => setFilterOpen(false)} aria-hidden="true" />}
            <aside className={`memory-filter-aside${filterOpen ? " is-open" : ""}`} aria-label="侧边筛选栏" aria-hidden={!filterOpen}>
              <div className="memory-filter-aside-inner">
                <header className="memory-filter-head">
                  <h4>筛选与工具</h4>
                  <div className="memory-filter-head-actions">
                    {activeFilterCount > 0 && (
                      <button type="button" className="memory-filter-reset" onClick={resetAllFilters}>重置</button>
                    )}
                    <button type="button" className="memory-filter-close" onClick={() => setFilterOpen(false)} aria-label="收起筛选栏">收起</button>
                  </div>
                </header>

                {showDomainFilter && (
                  <section className="memory-filter-section">
                    <h5>主题域</h5>
                    <MemoryDomainBrowser key={`${personaId}:${kind}`} personaId={personaId} selectedId={domainId} kind={kind} refresh={refresh}
                      onSelect={changeDomain} />
                  </section>
                )}

                {shouldLoadStandardList && statusOptions.length > 0 && (
                  <section className="memory-filter-section">
                    <h5>状态</h5>
                    <div className="memory-status-pills" role="group" aria-label="按状态筛选">
                      <button type="button" className="memory-status-pill" aria-pressed={!filters.status} onClick={() => { setFilters((f) => ({ ...f, status: "" })); setOffset(0); }}>全部状态</button>
                      {statusOptions.map((s) => (
                        <button type="button" key={s} className="memory-status-pill" aria-pressed={filters.status === s}
                          onClick={() => { setFilters((f) => ({ ...f, status: f.status === s ? "" : s })); setOffset(0); }}>
                          {label(s)}
                        </button>
                      ))}
                    </div>
                  </section>
                )}

                {shouldLoadStandardList && (
                  <section className="memory-filter-section">
                    <h5>创建日期</h5>
                    <div className="memory-filters">
                      <label>从<input aria-label="开始日期" type="date" value={filters.since} onChange={(e) => { setFilters((f) => ({ ...f, since: e.target.value })); setOffset(0); }} /></label>
                      <label>到<input aria-label="结束日期" type="date" value={filters.until} onChange={(e) => { setFilters((f) => ({ ...f, until: e.target.value })); setOffset(0); }} /></label>
                    </div>
                  </section>
                )}

                {shouldLoadStandardList && !!conversationId && kind === "batch" && (
                  <section className="memory-filter-section">
                    <label className="memory-filter">
                      <input type="checkbox" checked={thisConversation} onChange={(e) => { setThisConversation(e.target.checked); setOffset(0); }} />
                      只看当前会话
                    </label>
                  </section>
                )}

                <section className="memory-filter-section memory-filter-meta">
                  <h5>关于「{stage.label}」</h5>
                  <p>{stage.intro}</p>
                  {onOpenPrompts && (
                    <button type="button" className="daily-secondary memory-prompt-btn" onClick={() => onOpenPrompts(promptKeyByKind[kind] ?? "distill_atomic")}>
                      查看本阶段提示词
                    </button>
                  )}
                </section>
              </div>
            </aside>
          </>
        )}
      </div>
    </div>
  );
}
