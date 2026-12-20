import { useCallback, useEffect, useMemo, useState } from "react";
import * as api from "../api";
import type {
  GreenhouseOverview,
  GreenhouseT3Item,
  ReflectionReviewResult,
  RevisionItem,
  T3Detail,
  T4Detail,
} from "../api";
import "./GreenhousePanel.css";

type Props = {
  personaId: string;
  onError: (message: string | null) => void;
  onModels: () => void;
};

type MainTab = "seedling" | "bed" | "canopy";
type DrawerState =
  | { kind: "t3"; detail: T3Detail; revisions: RevisionItem[]; editing: boolean; merging: boolean }
  | { kind: "t4"; detail: T4Detail; revisions: RevisionItem[]; editing: boolean }
  | { kind: "new-t3" }
  | { kind: "new-t4" }
  | null;

const ACTION_LABEL: Record<string, string> = {
  new: "新建认知",
  merge: "并入已有",
  skip: "不形成认知",
  link: "建立连线",
  promote: "升格核心",
  keep: "保留观察",
  sink: "主动沉淀",
};

const RESOLVED_LABEL: Record<string, string> = {
  merged: "已合并",
  promoted: "已升格核心",
  sunk: "已沉淀",
};

const RUN_STATUS: Record<string, string> = {
  running: "进行中",
  planned: "已规划",
  applied: "待收尾",
  done: "已完成",
  aborted: "已作废",
};

function shortDate(value: string | null | undefined): string {
  if (!value) return "—";
  const d = new Date(value);
  if (Number.isNaN(d.getTime())) return value.slice(0, 10);
  return `${d.getMonth() + 1}月${d.getDate()}日`;
}

function BotanicalCloche({ index, empty }: { index: number; empty?: boolean }) {
  const palettes = [
    { bloom: "#7ea8d6", accent: "#c7dcf2", stem: "#52784b" },
    { bloom: "#f3e5b8", accent: "#fff8df", stem: "#5b7f52" },
    { bloom: "#df8690", accent: "#f8c8ce", stem: "#4c7246" },
    { bloom: "#9d85c9", accent: "#d8ccf0", stem: "#51754c" },
    { bloom: "#c9a356", accent: "#efe0b4", stem: "#4f7448" },
  ];
  const pal = palettes[index % palettes.length];
  return (
    <svg className="gh-cloche-svg" viewBox="0 0 64 76" aria-hidden="true">
      <path
        d="M12 56 V29 C12 15 21 8 32 8 C43 8 52 15 52 29 V56 Z"
        fill={empty ? "rgba(255,252,242,0.35)" : "rgba(255,253,246,0.72)"}
        stroke={empty ? "#cbbda0" : "#b9914c"}
        strokeWidth="1.6"
        strokeDasharray={empty ? "3 3" : undefined}
      />
      <circle cx="32" cy="6" r="2.6" fill={empty ? "#cbbda0" : "#c69e56"} />
      {!empty && (
        <path d="M18 28 C18 19 22 14 27 12" fill="none" stroke="rgba(255,255,255,0.85)" strokeWidth="2" strokeLinecap="round" />
      )}
      {empty ? (
        <g stroke="#b2a38a" strokeWidth="2" strokeLinecap="round">
          <line x1="32" y1="27" x2="32" y2="39" />
          <line x1="26" y1="33" x2="38" y2="33" />
        </g>
      ) : (
        <g>
          <path d="M32 54 C32 45 31 38 32 30" fill="none" stroke={pal.stem} strokeWidth="2.2" strokeLinecap="round" />
          <path d="M32 46 C26 44 23 41 21 37 C26 37 29 40 32 44" fill={pal.stem} opacity="0.88" />
          <path d="M32 44 C38 42 41 39 43 35 C38 35 35 38 32 42" fill={pal.stem} opacity="0.82" />
          <circle cx="32" cy="25" r="7.5" fill={pal.bloom} />
          <circle cx="26" cy="28" r="5" fill={pal.bloom} opacity="0.9" />
          <circle cx="38" cy="28" r="5" fill={pal.bloom} opacity="0.9" />
          <circle cx="32" cy="24" r="3.4" fill={pal.accent} />
        </g>
      )}
      <path d="M10 56 H54 L51 64 H13 Z" fill={empty ? "#e5dcc8" : "#c79e54"} stroke={empty ? "#cbbda0" : "#8c6b2f"} strokeWidth="1.2" />
      <rect x="16" y="64" width="32" height="5" rx="2" fill={empty ? "#d8ceb8" : "#a77f3c"} />
    </svg>
  );
}

export default function GreenhousePanel({ personaId, onError, onModels }: Props) {
  const [data, setData] = useState<GreenhouseOverview | null>(null);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);

  const [tab, setTab] = useState<MainTab>("seedling");
  const [reflSub, setReflSub] = useState<"pending" | "reviewed">("pending");
  const [t3Sub, setT3Sub] = useState<"active" | "inactive">("active");
  const [selectedCards, setSelectedCards] = useState<Set<string>>(new Set());
  const [lastReflResult, setLastReflResult] = useState<ReflectionReviewResult | null>(null);

  const [drawer, setDrawer] = useState<DrawerState>(null);
  const [formTitle, setFormTitle] = useState("");
  const [formBody, setFormBody] = useState("");
  const [mergeTargetId, setMergeTargetId] = useState("");

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const next = await api.getGreenhouse(personaId);
      setData(next);
      setSelectedCards((old) =>
        new Set([...old].filter((id) => next.reflection.pending_cards.some((c) => c.id === id))),
      );
    } catch (err) {
      onError(err instanceof Error ? err.message : "读取温室花房失败");
    } finally {
      setLoading(false);
    }
  }, [onError, personaId]);

  useEffect(() => {
    void load();
  }, [load]);

  const toggleCard = (id: string) => {
    setSelectedCards((old) => {
      const next = new Set(old);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  };

  const openT3 = async (id: string) => {
    onError(null);
    try {
      const [detail, rev] = await Promise.all([
        api.getSelfAwarenessDetail(id),
        api.getSelfAwarenessRevisions(id),
      ]);
      setFormTitle(detail.title);
      setFormBody(detail.body);
      setMergeTargetId("");
      setDrawer({ kind: "t3", detail, revisions: rev.revisions, editing: false, merging: false });
    } catch (err) {
      onError(err instanceof Error ? err.message : "读取认知详情失败");
    }
  };

  const openT4 = async (id: string) => {
    onError(null);
    try {
      const [detail, rev] = await Promise.all([
        api.getCoreMemoryDetail(id),
        api.getCoreMemoryRevisions(id),
      ]);
      setFormTitle(detail.title);
      setFormBody(detail.body);
      setDrawer({ kind: "t4", detail, revisions: rev.revisions, editing: false });
    } catch (err) {
      onError(err instanceof Error ? err.message : "读取核心记忆详情失败");
    }
  };

  const runReflection = async () => {
    if (!data || selectedCards.size === 0 || busy) return;
    setBusy(true);
    setNotice(null);
    onError(null);
    try {
      const res = await api.runReflectionReview(personaId, [...selectedCards]);
      setLastReflResult(res);
      setSelectedCards(new Set());
      setNotice(`反思整理已完成（处理 ${res.card_count} 张卡）`);
      await load();
    } catch (err) {
      onError(err instanceof Error ? err.message : "反思整理失败，卡片已保留在待整理池");
    } finally {
      setBusy(false);
    }
  };

  const runMonthlyNow = async () => {
    if (busy) return;
    if (!window.confirm("立即运行一轮认知整理？将调用「认知处理模型」对当前活跃 T3 做合并、连线、升格或沉淀。")) return;
    setBusy(true);
    setNotice(null);
    onError(null);
    try {
      const res = await api.runCognitionReviewNow(personaId);
      const rounds = Array.isArray(res.rounds) ? res.rounds : [];
      const first = rounds[0] as { batches?: { status?: string }[] } | undefined;
      const statuses = (first?.batches ?? []).map((b) => b.status).filter(Boolean).join(" → ");
      setNotice(`本轮认知整理已结束${statuses ? `（${statuses}）` : ""}，可在下方「生长手记」查看明细。`);
      await load();
    } catch (err) {
      onError(err instanceof Error ? err.message : "运行认知整理失败");
    } finally {
      setBusy(false);
    }
  };

  const toggleIntrospectAuto = async () => {
    if (!data || busy) return;
    const nextEnabled = !(data.introspect?.enabled ?? false);
    setBusy(true);
    setNotice(null);
    onError(null);
    try {
      await api.updateBackgroundActivitySettings({ cognition_introspect_enabled: nextEnabled });
      setNotice(nextEnabled ? "已开启夜间自动内省（凌晨夜间巩固后自动筛选原话唤醒内省）。" : "已关闭夜间自动内省（仍可随时手动触发）。");
      await load();
    } catch (err) {
      onError(err instanceof Error ? err.message : "切换夜间内省开关失败");
    } finally {
      setBusy(false);
    }
  };

  const runIntrospectNow = async () => {
    if (busy) return;
    setBusy(true);
    setNotice(null);
    onError(null);
    try {
      const res = await api.runCognitionIntrospectNow(personaId);
      if (res.status === "completed") {
        setNotice(`夜间内省已完成：筛选 ${res.candidate_atoms ?? 0} 条新记忆，递入 ${res.selected_quotes ?? 0} 段原话到活跃聊天窗口。`);
      } else if (res.status === "skipped") {
        setNotice(`本次内省已跳过（${res.reason === "no_new_atoms" ? "自我与关系域暂无未筛新记忆" : res.reason || "暂无新增认知增量"}）。`);
      } else if (res.status === "deferred") {
        setNotice("活跃会话当前忙碌，本次内省已顺延至空闲后自动执行。");
      } else {
        setNotice(`内省状态：${res.status}${res.error ? `（${res.error}）` : ""}`);
      }
      await load();
    } catch (err) {
      onError(err instanceof Error ? err.message : "手动触发夜间内省失败");
    } finally {
      setBusy(false);
    }
  };

  const toggleMonthlyAuto = async () => {
    if (!data || busy) return;
    const nextEnabled = !data.review.enabled;
    setBusy(true);
    setNotice(null);
    onError(null);
    try {
      await api.updateBackgroundActivitySettings({ cognition_review_enabled: nextEnabled });
      setNotice(nextEnabled ? "已开启每月自动认知整理（后台 Worker 到期自动执行）。" : "已关闭每月自动认知整理（仍可随时手动触发）。");
      await load();
    } catch (err) {
      onError(err instanceof Error ? err.message : "切换自动整理开关失败");
    } finally {
      setBusy(false);
    }
  };

  const runResidencyNow = async () => {
    if (busy) return;
    setBusy(true);
    setNotice(null);
    onError(null);
    try {
      const res = await api.runCoreResidencyReviewNow(personaId);
      setNotice(
        res.reviewed
          ? `常驻评选已完成，当前选出 ${res.resident_ids?.length ?? 0} 条常驻核心记忆。`
          : `本次未触发评选（${res.reason === "no_pending" ? "当前没有待评选的核心记忆" : res.reason ?? "无需评选"}）。`,
      );
      await load();
    } catch (err) {
      onError(err instanceof Error ? err.message : "常驻评选失败");
    } finally {
      setBusy(false);
    }
  };

  const t3Groups = useMemo(() => {
    if (!data) return { groups: [] as { groupId: number; items: GreenhouseT3Item[] }[], singles: [] as GreenhouseT3Item[] };
    const filtered = data.t3.items.filter((item) => item.status === t3Sub);
    const byGroup = new Map<number, GreenhouseT3Item[]>();
    const singles: GreenhouseT3Item[] = [];
    for (const item of filtered) {
      if (item.group_id && t3Sub === "active") {
        const list = byGroup.get(item.group_id) ?? [];
        list.push(item);
        byGroup.set(item.group_id, list);
      } else {
        singles.push(item);
      }
    }
    const groups: { groupId: number; items: GreenhouseT3Item[] }[] = [];
    for (const [groupId, items] of byGroup.entries()) {
      if (items.length > 1) groups.push({ groupId, items });
      else singles.push(...items);
    }
    return { groups, singles };
  }, [data, t3Sub]);

  if (loading && !data) {
    return <div className="gh-root"><p className="gh-empty">正在推开温室花房的玻璃门…</p></div>;
  }
  if (!data) {
    return <div className="gh-root"><p className="gh-empty">暂未读到温室花房数据。</p></div>;
  }

  const reflOv = data.reflection.overview;
  const maxCards = reflOv.max_batch_cards;
  const charPct = Math.min(100, Math.round((data.t4.resident_chars_used / Math.max(1, data.t4.resident_chars_limit)) * 100));
  const residentT4 = data.t4.items.filter((i) => i.residency_state === "resident");
  const pendingT4 = data.t4.items.filter((i) => i.residency_state === "pending_review");
  const nonResidentT4 = data.t4.items.filter((i) => i.residency_state !== "resident" && i.residency_state !== "pending_review");
  const activeT3List = data.t3.items.filter((i) => i.status === "active");

  return (
    <div className="gh-root">
      <header className="gh-hero">
        <img className="gh-hero-img" src="/greenhouse/banner.jpg" alt="" />
        <div className="gh-hero-scrim" />
        <div className="gh-plaque">
          <h3>温室花房</h3>
          <p>认知记忆 · 生长与沉淀车厢</p>
        </div>
      </header>

      <div className="gh-metrics">
        <button type="button" className="gh-metric gh-metric-btn" onClick={() => setTab("seedling")}>
          {reflOv.should_remind && <span className="gh-dot-alert" title="已到提醒线" />}
          <span className="gh-metric-label">待整理</span>
          <span className="gh-metric-value">🌱 {reflOv.pending_count}</span>
        </button>
        <button type="button" className="gh-metric gh-metric-btn" onClick={() => setTab("bed")}>
          <span className="gh-metric-label">活跃认知</span>
          <span className="gh-metric-value">🌿 {data.t3.active_count}</span>
        </button>
        <button type="button" className="gh-metric gh-metric-btn" onClick={() => setTab("canopy")}>
          <span className="gh-metric-label">常驻核心</span>
          <span className="gh-metric-value">🌸 {data.t4.resident_count}/{data.t4.resident_limit}</span>
        </button>
        <button type="button" className="gh-metric gh-metric-btn" onClick={onModels} title="前往配置认知处理模型">
          <span className="gh-metric-label">认知模型</span>
          <span className={data.model.configured ? "gh-badge-ok" : "gh-badge-warn"}>
            {data.model.configured ? "已配置" : "去配置"}
          </span>
        </button>
      </div>

      <section className="gh-summary-card">
        <div className="gh-summary-row">
          <span>
            认知整理：上次 <strong>{shortDate(data.review.latest.run?.finished_at ?? data.review.latest.run?.started_at)}</strong>
            {" · "}下次 <strong>{shortDate(data.review.state?.next_due_at)}</strong>
          </span>
          <button type="button" role="switch" aria-checked={data.review.enabled} disabled={busy} className={`gh-switch${data.review.enabled ? " is-on" : ""}`} onClick={() => void toggleMonthlyAuto()}><span className="gh-switch-dot" aria-hidden="true" />{data.review.enabled ? "每月自动 · 已开启" : "每月自动 · 已关闭"}</button>
        </div>
        <div className="gh-summary-row">
          <span>
            夜间内省：上次 <strong>{shortDate(data.introspect?.runs?.[0]?.created_at)}</strong>
            {data.introspect?.runs?.[0] ? ` · ${data.introspect.runs[0].status === "completed" ? `递入 ${data.introspect.runs[0].selected_quote_count} 段` : data.introspect.runs[0].status === "deferred" ? "已顺延" : "无增量跳过"}` : ""}
          </span>
          <button type="button" role="switch" aria-checked={!!data.introspect?.enabled} disabled={busy} className={`gh-switch${data.introspect?.enabled ? " is-on" : ""}`} onClick={() => void toggleIntrospectAuto()}><span className="gh-switch-dot" aria-hidden="true" />{data.introspect?.enabled ? "夜间自动 · 已开启" : "夜间自动 · 已关闭"}</button>
        </div>
        <div className="gh-summary-row">
          <span>
            核心记忆：<strong>{data.t4.resident_count}/{data.t4.resident_limit}</strong>
            {" · "}{data.t4.resident_chars_used.toLocaleString()} / {data.t4.resident_chars_limit.toLocaleString()} 字
          </span>
          <span>{charPct}%</span>
        </div>
        <div className="gh-progress" aria-label="常驻核心记忆字符占用">
          <div className="gh-progress-fill" style={{ width: `${charPct}%` }} />
        </div>
        <div className="gh-actions">
          <button
            type="button"
            className="gh-primary-btn"
            disabled={busy || !data.model.configured || data.t3.active_count === 0}
            onClick={() => void runMonthlyNow()}
          >
            {busy ? "正在整理中…" : "✦ 立即跑一轮认知整理"}
          </button>
          <button
            type="button"
            className="gh-secondary-btn"
            disabled={busy || !data.model.configured}
            onClick={() => void runIntrospectNow()}
          >
            {busy ? "处理中…" : "🌙 立即扫描新记忆并内省"}
          </button>
        </div>
      </section>

      {notice && <div className="gh-notice" role="status">{notice}</div>}

      <nav className="gh-tabs" role="tablist" aria-label="温室花房分区">
        <button type="button" role="tab" aria-selected={tab === "seedling"} className={`gh-tab${tab === "seedling" ? " is-active" : ""}`} onClick={() => setTab("seedling")}>
          <strong>育苗架</strong>
          <span>反思心语卡</span>
        </button>
        <button type="button" role="tab" aria-selected={tab === "bed"} className={`gh-tab${tab === "bed" ? " is-active" : ""}`} onClick={() => setTab("bed")}>
          <strong>生长床</strong>
          <span>T3 自我认知</span>
        </button>
        <button type="button" role="tab" aria-selected={tab === "canopy"} className={`gh-tab${tab === "canopy" ? " is-active" : ""}`} onClick={() => setTab("canopy")}>
          <strong>冠层主株</strong>
          <span>T4 核心记忆</span>
        </button>
      </nav>

      {tab === "seedling" && (
        <section className="gh-section">
          <div className="gh-subbar">
            <div className="gh-pills">
              <button type="button" className={`gh-pill${reflSub === "pending" ? " is-active" : ""}`} onClick={() => setReflSub("pending")}>
                待整理 ({data.reflection.pending_cards.length})
              </button>
              <button type="button" className={`gh-pill${reflSub === "reviewed" ? " is-active" : ""}`} onClick={() => setReflSub("reviewed")}>
                已整理 ({data.reflection.reviewed_cards.length})
              </button>
            </div>
            <button type="button" className="gh-secondary-btn" disabled={loading} onClick={() => void load()}>刷新</button>
          </div>

          {lastReflResult && (
            <div className="gh-summary-card" style={{ margin: 0 }}>
              <div className="gh-summary-row">
                <strong>最近一轮结论（{RUN_STATUS[lastReflResult.status] ?? lastReflResult.status}）</strong>
                <button type="button" className="gh-secondary-btn" onClick={() => setLastReflResult(null)}>收起</button>
              </div>
              {lastReflResult.items.map((it) => (
                <div key={`${it.card_id}-${it.created_at}`} className="gh-summary-row">
                  <span>
                    <span className={`gh-tag ${it.action === "skip" ? "" : "is-sage"}`}>{ACTION_LABEL[it.action] ?? it.action}</span>{" "}
                    {it.card_title ?? it.card_id}
                    {it.reason ? ` — ${it.reason}` : ""}
                  </span>
                  {it.produced_t3_id && (
                    <button type="button" className="gh-secondary-btn" onClick={() => void openT3(it.produced_t3_id!)}>
                      查看认知 →
                    </button>
                  )}
                </div>
              ))}
            </div>
          )}

          {reflSub === "pending" ? (
            data.reflection.pending_cards.length === 0 ? (
              <p className="gh-empty">当前没有待整理的反思心语卡。</p>
            ) : (
              <div className="gh-card-list">
                {data.reflection.pending_cards.map((card) => {
                  const checked = selectedCards.has(card.id);
                  const disabled = !checked && selectedCards.size >= maxCards;
                  return (
                    <label key={card.id} className={`gh-refl-card${checked ? " is-selected" : ""}`}>
                      <input
                        type="checkbox"
                        className="gh-refl-check"
                        checked={checked}
                        disabled={busy || disabled}
                        onChange={() => toggleCard(card.id)}
                      />
                      <div className="gh-refl-body">
                        <span className="gh-refl-title">{card.title}</span>
                        <div className="gh-refl-meta">
                          <span>📅 {shortDate(card.created_at ?? card.updated_at)}</span>
                          {card.revision_no != null && <span>v{card.revision_no}</span>}
                          <span className="gh-tag">反思心语</span>
                        </div>
                      </div>
                    </label>
                  );
                })}
              </div>
            )
          ) : data.reflection.reviewed_cards.length === 0 ? (
            <p className="gh-empty">还没有已整理的反思卡记录。</p>
          ) : (
            <div className="gh-card-list">
              {data.reflection.reviewed_cards.map((card) => (
                <article key={card.id} className="gh-refl-card" style={{ cursor: "default" }}>
                  <div className="gh-refl-body">
                    <span className="gh-refl-title">{card.title}</span>
                    <div className="gh-refl-meta">
                      <span>📅 {shortDate(card.reviewed_at ?? card.created_at ?? card.updated_at)}</span>
                      {card.action && (
                        <span className={`gh-tag ${card.action === "skip" ? "" : "is-sage"}`}>
                          {ACTION_LABEL[card.action] ?? card.action}
                        </span>
                      )}
                      {card.reason && <span>{card.reason}</span>}
                      {card.produced_t3_id && (
                        <button type="button" className="gh-secondary-btn" onClick={() => void openT3(card.produced_t3_id!)}>
                          {card.produced_t3_title ? `查看「${card.produced_t3_title}」→` : "查看认知 →"}
                        </button>
                      )}
                    </div>
                  </div>
                </article>
              ))}
            </div>
          )}

          {reflSub === "pending" && data.reflection.pending_cards.length > 0 && (
            <div className="gh-sticky-bar">
              <span>已选 <strong>{selectedCards.size} / {maxCards}</strong> 张</span>
              <button
                type="button"
                className="gh-primary-btn"
                disabled={busy || selectedCards.size === 0 || !data.model.configured}
                onClick={() => void runReflection()}
              >
                {busy ? "正在整理…" : "✦ 交给认知模型整理"}
              </button>
            </div>
          )}
        </section>
      )}

      {tab === "bed" && (
        <section className="gh-section">
          <div className="gh-subbar">
            <div className="gh-pills">
              <button type="button" className={`gh-pill${t3Sub === "active" ? " is-active" : ""}`} onClick={() => setT3Sub("active")}>
                活跃 ({data.t3.active_count})
              </button>
              <button type="button" className={`gh-pill${t3Sub === "inactive" ? " is-active" : ""}`} onClick={() => setT3Sub("inactive")}>
                已休眠 ({data.t3.inactive_count})
              </button>
            </div>
            <button
              type="button"
              className="gh-secondary-btn"
              onClick={() => {
                setFormTitle("");
                setFormBody("");
                setDrawer({ kind: "new-t3" });
              }}
            >
              + 新建认知
            </button>
          </div>

          {t3Groups.groups.length === 0 && t3Groups.singles.length === 0 ? (
            <p className="gh-empty">{t3Sub === "active" ? "当前还没有活跃的自我认知条目。" : "暂无休眠或已沉淀的认知条目。"}</p>
          ) : (
            <div className="gh-card-list">
              {t3Groups.groups.map((grp) => (
                <div key={grp.groupId} className="gh-group-frame">
                  <div className="gh-group-head">🌿 连线共生组 #{grp.groupId}（{grp.items.length} 条）</div>
                  {grp.items.map((item) => (
                    <button key={item.id} type="button" className="gh-t3-card" onClick={() => void openT3(item.id)}>
                      <div className="gh-t3-main">
                        <strong>{item.title}</strong>
                        <p>{item.body_preview || "（暂无正文预览）"}</p>
                      </div>
                      <span className={`gh-vitality ${item.review_miss_count >= 1 ? "is-warn" : "is-fresh"}`} title="连续 2 轮未整理将自动休眠">
                        {item.review_miss_count >= 1 ? "🍂" : "🌱"} {item.review_miss_count}/2
                      </span>
                    </button>
                  ))}
                </div>
              ))}

              {t3Groups.singles.map((item) => (
                <button key={item.id} type="button" className="gh-t3-card" onClick={() => void openT3(item.id)}>
                  <div className="gh-t3-main">
                    <strong>{item.title}</strong>
                    <p>{item.body_preview || "（暂无正文预览）"}</p>
                  </div>
                  {item.status === "active" ? (
                    <span className={`gh-vitality ${item.review_miss_count >= 1 ? "is-warn" : "is-fresh"}`} title="连续 2 轮未整理将自动休眠">
                      {item.review_miss_count >= 1 ? "🍂" : "🌱"} {item.review_miss_count}/2
                    </span>
                  ) : (
                    <span className="gh-vitality is-dormant">
                      {item.resolved_kind ? RESOLVED_LABEL[item.resolved_kind] ?? item.resolved_kind : "已休眠"}
                    </span>
                  )}
                </button>
              ))}
            </div>
          )}
        </section>
      )}

      {tab === "canopy" && (
        <section className="gh-section">
          <div className="gh-subbar">
            <strong>🌸 常驻核心记忆（{residentT4.length}/{data.t4.resident_limit}）</strong>
            <button
              type="button"
              className="gh-secondary-btn"
              onClick={() => {
                setFormTitle("");
                setFormBody("");
                setDrawer({ kind: "new-t4" });
              }}
            >
              + 新建核心记忆
            </button>
          </div>

          <div className="gh-cloche-grid">
            {Array.from({ length: data.t4.resident_limit }).map((_, idx) => {
              const item = residentT4[idx];
              if (!item) {
                return (
                  <button
                    key={`empty-${idx}`}
                    type="button"
                    className="gh-cloche-slot is-empty"
                    onClick={() => {
                      setFormTitle("");
                      setFormBody("");
                      setDrawer({ kind: "new-t4" });
                    }}
                  >
                    <BotanicalCloche index={idx} empty />
                    <span className="gh-cloche-title">空花盆 · 新建</span>
                  </button>
                );
              }
              return (
                <button key={item.id} type="button" className="gh-cloche-slot" onClick={() => void openT4(item.id)}>
                  <BotanicalCloche index={idx} />
                  <span className="gh-cloche-title">{item.title}</span>
                </button>
              );
            })}
          </div>

          <details className="gh-fold" open={pendingT4.length > 0}>
            <summary>
              <span>🌼 待评选（{pendingT4.length}）</span>
              <span style={{ fontSize: 12, color: "var(--gh-muted)" }}>满 {data.t4.resident_limit} 席后的候选核心</span>
            </summary>
            <div className="gh-fold-body">
              {pendingT4.length === 0 ? (
                <p className="gh-empty">当前没有待评选的核心记忆。</p>
              ) : (
                <>
                  {pendingT4.map((item) => (
                    <button key={item.id} type="button" className="gh-t3-card" onClick={() => void openT4(item.id)}>
                      <div className="gh-t3-main">
                        <strong>{item.title}</strong>
                        <p>{item.body}</p>
                      </div>
                      <span className="gh-tag is-amber">待评选</span>
                    </button>
                  ))}
                  <button
                    type="button"
                    className="gh-primary-btn"
                    disabled={busy || !data.model.configured}
                    onClick={() => void runResidencyNow()}
                  >
                    {busy ? "评选中…" : "✦ 立即执行一次常驻评选"}
                  </button>
                </>
              )}
            </div>
          </details>

          <details className="gh-fold">
            <summary>
              <span>📦 非驻历史（{nonResidentT4.length}）</span>
              <span style={{ fontSize: 12, color: "var(--gh-muted)" }}>不自动进上下文，可按需查阅</span>
            </summary>
            <div className="gh-fold-body">
              {nonResidentT4.length === 0 ? (
                <p className="gh-empty">暂无非驻核心记忆。</p>
              ) : (
                nonResidentT4.map((item) => (
                  <button key={item.id} type="button" className="gh-t3-card" onClick={() => void openT4(item.id)}>
                    <div className="gh-t3-main">
                      <strong>{item.title}</strong>
                      <p>{item.body}</p>
                    </div>
                    <span className="gh-tag">非驻</span>
                  </button>
                ))
              )}
            </div>
          </details>
        </section>
      )}

      <section className="gh-section">
        <details className="gh-fold">
          <summary>
            <span>📖 生长手记（整理日志）</span>
            <span style={{ fontSize: 12, color: "var(--gh-muted)" }}>
              {data.review.latest.run ? `最近 ${data.review.latest.run.month}` : "暂无记录"}
            </span>
          </summary>
          <div className="gh-fold-body">
            {data.review.latest.run && (
              <div className="gh-summary-card" style={{ margin: 0 }}>
                <div className="gh-summary-row">
                  <strong>
                    月度整理 · {data.review.latest.run.month} 第 {data.review.latest.run.batch_no} 批（{RUN_STATUS[data.review.latest.run.status] ?? data.review.latest.run.status}）
                  </strong>
                  <span>{shortDate(data.review.latest.run.finished_at ?? data.review.latest.run.started_at)}</span>
                </div>
                {data.review.latest.items.slice(0, 12).map((it) => (
                  <div key={`${it.t3_id}-${it.action}`} className="gh-summary-row">
                    <span>
                      <span className={`gh-tag ${it.action === "keep" ? "" : "is-sage"}`}>
                        {ACTION_LABEL[it.action] ?? it.action}
                      </span>{" "}
                      {it.title ?? it.t3_id}
                      {it.reason ? ` — ${it.reason}` : ""}
                    </span>
                  </div>
                ))}
              </div>
            )}

            {data.reflection.recent_reviews.length > 0 && (
              <div className="gh-summary-card" style={{ margin: 0 }}>
                <strong>近期反思整理</strong>
                {data.reflection.recent_reviews.map((r) => (
                  <div key={r.id} className="gh-summary-row">
                    <span>处理 {r.card_count} 张反思卡 · {RUN_STATUS[r.status] ?? r.status}</span>
                    <span>{shortDate(r.finished_at ?? r.started_at)}</span>
                  </div>
                ))}
              </div>
            )}

            {!data.review.latest.run && data.reflection.recent_reviews.length === 0 && (
              <p className="gh-empty">还没有生长整理记录。</p>
            )}
          </div>
        </details>
      </section>

      {drawer && (
        <div className="gh-drawer-backdrop" onClick={() => setDrawer(null)}>
          <div className="gh-drawer" onClick={(e) => e.stopPropagation()}>
            {drawer.kind === "new-t3" && (
              <>
                <div className="gh-drawer-head">
                  <h4>🌱 新建 T3 自我认知</h4>
                  <button type="button" className="gh-secondary-btn" onClick={() => setDrawer(null)}>关闭</button>
                </div>
                <form
                  className="gh-form"
                  onSubmit={(e) => {
                    e.preventDefault();
                    if (!formTitle.trim() || !formBody.trim() || busy) return;
                    setBusy(true);
                    void api
                      .createSelfAwareness(personaId, {
                        title: formTitle.trim(),
                        body: formBody.trim(),
                        idempotency_key: api.newIdempotencyKey(),
                      })
                      .then(async () => {
                        setDrawer(null);
                        setNotice("已新建一条 T3 自我认知。");
                        await load();
                      })
                      .catch((err) => onError(err instanceof Error ? err.message : "新建认知失败"))
                      .finally(() => setBusy(false));
                  }}
                >
                  <label>标题<input value={formTitle} onChange={(e) => setFormTitle(e.target.value)} maxLength={120} required /></label>
                  <label>正文<textarea rows={5} value={formBody} onChange={(e) => setFormBody(e.target.value)} required /></label>
                  <div className="gh-actions">
                    <button type="submit" className="gh-primary-btn" disabled={busy || !formTitle.trim() || !formBody.trim()}>保存认知</button>
                  </div>
                </form>
              </>
            )}

            {drawer.kind === "new-t4" && (
              <>
                <div className="gh-drawer-head">
                  <h4>🌸 新建 T4 核心记忆（第一人称）</h4>
                  <button type="button" className="gh-secondary-btn" onClick={() => setDrawer(null)}>关闭</button>
                </div>
                <form
                  className="gh-form"
                  onSubmit={(e) => {
                    e.preventDefault();
                    if (!formTitle.trim() || !formBody.trim() || busy) return;
                    setBusy(true);
                    void api
                      .createCoreMemory(personaId, {
                        title: formTitle.trim(),
                        body: formBody.trim(),
                        t3_ids: [],
                        idempotency_key: api.newIdempotencyKey(),
                      })
                      .then(async () => {
                        setDrawer(null);
                        setNotice("已新建一条 T4 核心记忆。");
                        await load();
                      })
                      .catch((err) => onError(err instanceof Error ? err.message : "新建核心记忆失败"))
                      .finally(() => setBusy(false));
                  }}
                >
                  <label>标题<input value={formTitle} onChange={(e) => setFormTitle(e.target.value)} maxLength={120} required /></label>
                  <label>第一人称正文（请使用「我…」表达）<textarea rows={5} value={formBody} onChange={(e) => setFormBody(e.target.value)} required /></label>
                  <div className="gh-actions">
                    <button type="submit" className="gh-primary-btn" disabled={busy || !formTitle.trim() || !formBody.trim()}>栽入花房</button>
                  </div>
                </form>
              </>
            )}

            {drawer.kind === "t3" && (
              <>
                <div className="gh-drawer-head">
                  <div>
                    <h4>{drawer.detail.title}</h4>
                    <div className="gh-refl-meta">
                      <span className="gh-tag is-sage">T3 自我认知</span>
                      <span>v{drawer.detail.revision_no}</span>
                      <span>{drawer.detail.status === "active" ? "活跃" : "已休眠"}</span>
                    </div>
                  </div>
                  <button type="button" className="gh-secondary-btn" onClick={() => setDrawer(null)}>关闭</button>
                </div>

                {!drawer.editing && !drawer.merging ? (
                  <>
                    <pre className="gh-prose">{drawer.detail.body}</pre>
                    {drawer.detail.linked_group && drawer.detail.linked_group.length > 1 && (
                      <div className="gh-refl-meta">
                        <span>连线同组：</span>
                        {drawer.detail.linked_group.map((g) => (
                          <button key={g.id} type="button" className="gh-tag is-sage" onClick={() => void openT3(g.id)}>
                            {g.title}
                          </button>
                        ))}
                      </div>
                    )}
                    <div className="gh-actions">
                      <button type="button" className="gh-secondary-btn" onClick={() => setDrawer({ ...drawer, editing: true })}>修订正文</button>
                      {drawer.detail.status === "active" && activeT3List.length > 1 && (
                        <button type="button" className="gh-secondary-btn" onClick={() => setDrawer({ ...drawer, merging: true })}>并入另一条</button>
                      )}
                      <button
                        type="button"
                        className="gh-secondary-btn"
                        disabled={busy}
                        onClick={() => {
                          const nextStatus = drawer.detail.status === "active" ? "inactive" : "active";
                          setBusy(true);
                          void api
                            .setSelfAwarenessStatus(drawer.detail.id, nextStatus)
                            .then(async () => {
                              setDrawer(null);
                              setNotice(nextStatus === "active" ? "已重新激活该认知条目。" : "已将该认知条目置为休眠。");
                              await load();
                            })
                            .catch((err) => onError(err instanceof Error ? err.message : "状态更新失败"))
                            .finally(() => setBusy(false));
                        }}
                      >
                        {drawer.detail.status === "active" ? "置为休眠" : "重新激活"}
                      </button>
                    </div>
                    {drawer.revisions.length > 1 && (
                      <details className="gh-fold">
                        <summary><span>修订历史（{drawer.revisions.length} 版）</span></summary>
                        <div className="gh-fold-body">
                          {drawer.revisions.map((r) => (
                            <div key={r.id} className="gh-summary-row">
                              <span>v{r.revision_no} · {r.title}</span>
                              <span>{shortDate(r.created_at)}</span>
                            </div>
                          ))}
                        </div>
                      </details>
                    )}
                  </>
                ) : drawer.editing ? (
                  <form
                    className="gh-form"
                    onSubmit={(e) => {
                      e.preventDefault();
                      setBusy(true);
                      void api
                        .reviseSelfAwareness(drawer.detail.id, {
                          title: formTitle.trim(),
                          body: formBody.trim(),
                          expected_revision_id: drawer.detail.current_revision_id,
                          idempotency_key: api.newIdempotencyKey(),
                        })
                        .then(async () => {
                          setDrawer(null);
                          setNotice("已保存新版本认知。");
                          await load();
                        })
                        .catch((err) => onError(err instanceof Error ? err.message : "修订失败"))
                        .finally(() => setBusy(false));
                    }}
                  >
                    <label>标题<input value={formTitle} onChange={(e) => setFormTitle(e.target.value)} required /></label>
                    <label>正文<textarea rows={5} value={formBody} onChange={(e) => setFormBody(e.target.value)} required /></label>
                    <div className="gh-actions">
                      <button type="submit" className="gh-primary-btn" disabled={busy}>保存修订</button>
                      <button type="button" className="gh-secondary-btn" onClick={() => setDrawer({ ...drawer, editing: false })}>取消</button>
                    </div>
                  </form>
                ) : (
                  <form
                    className="gh-form"
                    onSubmit={(e) => {
                      e.preventDefault();
                      if (!mergeTargetId) return;
                      setBusy(true);
                      void api
                        .getSelfAwarenessDetail(mergeTargetId)
                        .then((target) =>
                          api.mergeSelfAwareness(target.id, {
                            source_t3_ids: [drawer.detail.id],
                            title: formTitle.trim() || target.title,
                            body: formBody.trim() || `${target.body}\n\n${drawer.detail.body}`,
                            expected_revision_id: target.current_revision_id,
                            idempotency_key: api.newIdempotencyKey(),
                          }),
                        )
                        .then(async () => {
                          setDrawer(null);
                          setNotice("已合并认知条目。");
                          await load();
                        })
                        .catch((err) => onError(err instanceof Error ? err.message : "合并失败"))
                        .finally(() => setBusy(false));
                    }}
                  >
                    <label>
                      并入目标认知
                      <select value={mergeTargetId} onChange={(e) => setMergeTargetId(e.target.value)} required>
                        <option value="">请选择目标条目…</option>
                        {activeT3List
                          .filter((x) => x.id !== drawer.detail.id)
                          .map((x) => (
                            <option key={x.id} value={x.id}>{x.title}</option>
                          ))}
                      </select>
                    </label>
                    <label>合并后标题<input value={formTitle} onChange={(e) => setFormTitle(e.target.value)} required /></label>
                    <label>合并后正文<textarea rows={5} value={formBody} onChange={(e) => setFormBody(e.target.value)} required /></label>
                    <div className="gh-actions">
                      <button type="submit" className="gh-primary-btn" disabled={busy || !mergeTargetId}>确认合并</button>
                      <button type="button" className="gh-secondary-btn" onClick={() => setDrawer({ ...drawer, merging: false })}>取消</button>
                    </div>
                  </form>
                )}
              </>
            )}

            {drawer.kind === "t4" && (
              <>
                <div className="gh-drawer-head">
                  <div>
                    <h4>{drawer.detail.title}</h4>
                    <div className="gh-refl-meta">
                      <span className="gh-tag is-sage">
                        {drawer.detail.residency_state === "resident"
                          ? "常驻核心"
                          : drawer.detail.residency_state === "pending_review"
                            ? "待评选"
                            : "非驻核心"}
                      </span>
                      <span>v{drawer.detail.revision_no}</span>
                    </div>
                  </div>
                  <button type="button" className="gh-secondary-btn" onClick={() => setDrawer(null)}>关闭</button>
                </div>

                {!drawer.editing ? (
                  <>
                    <pre className="gh-prose">{drawer.detail.body}</pre>
                    {drawer.detail.t3_links && drawer.detail.t3_links.length > 0 && (
                      <div className="gh-refl-meta">
                        <span>根系关联 T3：</span>
                        {drawer.detail.t3_links.map((lk) => (
                          <button key={lk.t3_id} type="button" className="gh-tag is-sage" onClick={() => void openT3(lk.t3_id)}>
                            {lk.title ?? lk.t3_id}
                          </button>
                        ))}
                      </div>
                    )}
                    <div className="gh-actions">
                      <button type="button" className="gh-secondary-btn" onClick={() => setDrawer({ ...drawer, editing: true })}>修订正文</button>
                      <button
                        type="button"
                        className="gh-danger-btn"
                        disabled={busy}
                        onClick={() => {
                          if (!window.confirm("确定删除这条核心记忆吗？")) return;
                          setBusy(true);
                          void api
                            .deleteCoreMemory(drawer.detail.id)
                            .then(async () => {
                              setDrawer(null);
                              setNotice("已删除该核心记忆。");
                              await load();
                            })
                            .catch((err) => onError(err instanceof Error ? err.message : "删除失败"))
                            .finally(() => setBusy(false));
                        }}
                      >
                        删除核心记忆
                      </button>
                    </div>
                  </>
                ) : (
                  <form
                    className="gh-form"
                    onSubmit={(e) => {
                      e.preventDefault();
                      setBusy(true);
                      void api
                        .reviseCoreMemory(drawer.detail.id, {
                          title: formTitle.trim(),
                          body: formBody.trim(),
                          expected_revision_id: drawer.detail.current_revision_id,
                          idempotency_key: api.newIdempotencyKey(),
                        })
                        .then(async () => {
                          setDrawer(null);
                          setNotice("已保存核心记忆新版本。");
                          await load();
                        })
                        .catch((err) => onError(err instanceof Error ? err.message : "修订核心记忆失败"))
                        .finally(() => setBusy(false));
                    }}
                  >
                    <label>标题<input value={formTitle} onChange={(e) => setFormTitle(e.target.value)} required /></label>
                    <label>第一人称正文<textarea rows={5} value={formBody} onChange={(e) => setFormBody(e.target.value)} required /></label>
                    <div className="gh-actions">
                      <button type="submit" className="gh-primary-btn" disabled={busy}>保存修订</button>
                      <button type="button" className="gh-secondary-btn" onClick={() => setDrawer({ ...drawer, editing: false })}>取消</button>
                    </div>
                  </form>
                )}
              </>
            )}
          </div>
        </div>
      )}
    </div>
  );
}
