import { useCallback, useEffect, useRef, useState } from "react";
import * as api from "../api";
import { useNotificationFeed } from "../ui/useNotificationFeed";
import { notifyStarcoreChanged } from "../ui/useStarcoreCounts";

const statusLabels: Record<string, string> = {
  waiting_confirmation: "等待确认",
  failed: "已失败",
  interrupted: "已中断 / 结果待核实",
  retrying: "等待重试",
  degraded: "后台异常",
};

const fmtTime = (value: string) =>
  new Date(value).toLocaleString("zh-CN", {
    month: "numeric",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  });

function RecoveredHistory() {
  const feed = useNotificationFeed<api.StarcoreNotice, number>((before, signal) =>
    api.getStarcoreNotices("recovered", before, signal),
  );
  const unread = feed.items.filter((n) => !n.read_at);

  return (
    <details className="sc-recovered-drawer">
      <summary>
        <span>✧ 最近已恢复记录</span>
        <span className="sc-muted-count">{feed.items.length ? `${feed.items.length} 条` : "暂无"}</span>
      </summary>
      <div className="sc-recovered-body">
        {unread.length > 0 && (
          <div className="sc-subtoolbar">
            <button
              type="button"
              className="sc-link-btn"
              disabled={feed.reading}
              onClick={() =>
                void feed.mark(unread, (chunk) =>
                  api.readStarcoreNotices(
                    chunk.map((n) => n.id),
                    "recovered",
                  ),
                )
              }
            >
              全部标为已读
            </button>
          </div>
        )}
        {feed.items.length > 0 ? (
          <div className="sc-card-list">
            {feed.items.map((n) => (
              <article key={n.id} className={`sc-card sc-card-recovered${n.read_at ? " is-read" : ""}`}>
                <div className="sc-card-meta">
                  <div className="sc-meta-left">
                    <span className="sc-chip sc-chip-persona">{n.persona_name ?? "Aevora"}</span>
                    {n.conversation_name && <span className="sc-meta-sep">{n.conversation_name}</span>}
                    <span className="sc-status-pill is-completed">已恢复</span>
                  </div>
                  <time dateTime={n.updated_at}>{fmtTime(n.updated_at)}</time>
                </div>
                <h3 className="sc-card-title">
                  {!n.read_at && <span className="starcore-unread-dot" aria-label="未读" />}
                  {n.title}
                </h3>
                <p className="sc-card-desc">{n.body}</p>
                {n.target && (
                  <div className="sc-card-foot">
                    <small>{n.resolved_at ? "已确认状态恢复" : "处理已完成"}</small>
                    <a href={`#${n.target}`}>查看记录 →</a>
                  </div>
                )}
              </article>
            ))}
          </div>
        ) : (
          !feed.busy && <p className="sc-empty-inline">有新的恢复记录时，会归档在这里。</p>
        )}
        {feed.cursor && !feed.busy && (
          <button
            type="button"
            className="starcore-more"
            disabled={feed.reading}
            onClick={() => void feed.load("more")}
          >
            查看更早的恢复记录
          </button>
        )}
      </div>
    </details>
  );
}

export default function StarcoreAttention({counts}: {counts?: api.StarcoreCounts["attention"]}) {
  const [items, setItems] = useState<api.StarcoreAttentionItem[]>([]);
  const [busy, setBusy] = useState(true);
  const [reading, setReading] = useState(false);
  const [error, setError] = useState("");

  const [page, setPage] = useState({ offset: 0, total: 0, unread: 0 });
  const pending = useRef<AbortController | null>(null);
  const requestedOffset = useRef(0);
  const load = useCallback(async (offset = requestedOffset.current) => {
    requestedOffset.current = offset;
    pending.current?.abort();
    if (document.hidden) return;
    const controller = new AbortController();
    pending.current = controller;
    const { signal } = controller;
    setBusy(true);
    setError("");
    try {
      let data = await api.getStarcoreAttention(signal, offset);
      if (signal.aborted) return;
      if (offset && !data.items.length) {
        offset = 0;
        data = await api.getStarcoreAttention(signal);
        if (signal.aborted) return;
      }
      requestedOffset.current = offset;
      setPage({ offset, total: data.total, unread: data.unread });
      setItems(data.items);
    } catch {
      if (!signal.aborted) setError("暂时无法读取待处理事项，请稍后重试。");
    } finally {
      if (!signal.aborted) {
        setBusy(false);
      }
    }
  }, []);

  useEffect(() => {
    void load();
    const onRefresh = () => void load();
    document.addEventListener("visibilitychange", onRefresh);
    window.addEventListener("aevora-notifications-refresh", onRefresh);
    window.addEventListener("aevora-notifications-changed", onRefresh);
    return () => {
      pending.current?.abort();
      document.removeEventListener("visibilitychange", onRefresh);
      window.removeEventListener("aevora-notifications-refresh", onRefresh);
      window.removeEventListener("aevora-notifications-changed", onRefresh);
    };
  }, [load]);

  // 计数轮询或其他标签页的回执改变数字时，补读当前页，保留翻页目标。
  const previous = useRef(counts);
  useEffect(() => {
    const old = previous.current;
    previous.current = counts;
    if (counts && old &&
        (counts.total !== old.total || counts.unread !== old.unread)) void load();
  }, [counts, load]);

  const unread = items.filter((it) => !it.read_at);

  async function markAllRead() {
    if (!unread.length || reading) return;
    setReading(true);
    setError("");
    try {
      await api.readStarcoreAttention(unread.map((it) => it.id));
      // 用服务端刷新结果确认本批回执，期间到达的新事件不在本批内。
      notifyStarcoreChanged();
    } catch {
      setError("未能保存已读状态，请重试。任务状态未发生改变。");
    } finally {
      setReading(false);
    }
  }

  return (
    <section className="sc-panel" aria-label="需要处理">
      <div className="sc-panel-bar">
        <div>
          <h2 className="sc-panel-title">需要处理</h2>
          <p className="sc-panel-sub">
            {items.length > 0
              ? `当前有 ${page.total} 项待关注（${page.unread} 项未读）· 标为已读不代表问题已解决，也不会自动重试`
              : "等待确认、重试耗尽、结果待核实或后台持续异常会集中显示在这里。"}
          </p>
        </div>
        {unread.length > 0 && (
          <button
            type="button"
            className="sc-ghost-btn"
            disabled={reading || busy}
            onClick={() => void markAllRead()}
          >
            {reading ? "标记中…" : "已展示项标为已读"}
          </button>
        )}
      </div>

      {error && (
        <p role="alert" className="starcore-error">
          {error}
          <button type="button" onClick={() => void load()}>
            重试
          </button>
        </p>
      )}
      {busy && !items.length && (
        <p className="starcore-loading" role="status">
          正在检查待处理事项…
        </p>
      )}

      {!busy && !error && !items.length && (
        <div className="sc-empty-box">
          <span className="sc-empty-icon" aria-hidden="true">✦</span>
          <p>目前没有需要你处理的异常或待确认事项。</p>
        </div>
      )}

      {items.length > 0 && (
        <div className="sc-card-list">
          {items.map((item) => (
            <article
              key={item.id}
              className={`sc-card sc-card-attention is-${item.status}${item.read_at ? " is-read" : ""}`}
            >
              <div className="sc-card-meta">
                <div className="sc-meta-left">
                  <span className="sc-chip sc-chip-persona">{item.persona_name}</span>
                  {item.conversation_name && <span className="sc-meta-sep">{item.conversation_name}</span>}
                  <span className={`sc-status-pill is-${item.status}`}>
                    {statusLabels[item.status] ?? item.status}
                  </span>
                  {item.read_at && <span className="sc-seen-tag">已读 · 未解决</span>}
                </div>
                <time dateTime={item.updated_at}>{fmtTime(item.updated_at)}</time>
              </div>

              <h3 className="sc-card-title">
                {!item.read_at && <span className="starcore-unread-dot" aria-label="未读" />}
                {item.title}
              </h3>

              <dl className="sc-kv-grid">
                <div>
                  <dt>发生在哪里</dt>
                  <dd>{item.where}</dd>
                </div>
                <div>
                  <dt>什么没完成</dt>
                  <dd>{item.what_failed}</dd>
                </div>
                <div>
                  <dt>已保留结果</dt>
                  <dd>{item.preserved}</dd>
                </div>
                <div>
                  <dt>接下来会怎样</dt>
                  <dd>{item.next_step}</dd>
                </div>
              </dl>

              <details className="sc-diag">
                <summary>查看脱敏诊断信息</summary>
                <div className="sc-diag-grid">
                  {Object.entries(item.diagnostics).map(([k, v]) => (
                    <span key={k}>
                      <strong>{k}</strong>：{String(v ?? "未记录")}
                    </span>
                  ))}
                </div>
              </details>

              <div className="sc-card-foot">
                <span className={`sc-action-badge${item.user_action_needed ? " is-needed" : ""}`}>
                  {item.user_action_label}
                </span>
                {item.target ? (
                  <a href={`#${item.target}`}>
                    {item.target_label} <span aria-hidden="true">→</span>
                  </a>
                ) : (
                  <span className="sc-foot-muted">仅状态提示</span>
                )}
              </div>
            </article>
          ))}
        </div>
      )}

      {(page.offset > 0 || page.total > items.length) && (
        <nav className="sc-panel-bar" aria-label="待处理事项分页">
          <button className="sc-ghost-btn" disabled={busy || reading || page.offset === 0}
            onClick={() => void load(Math.max(0, page.offset - 50))}>上一页</button>
          <span>{page.offset + 1}–{page.offset + items.length} / {page.total}</span>
          <button className="sc-ghost-btn" disabled={busy || reading || page.offset + items.length >= page.total}
            onClick={() => void load(page.offset + items.length)}>下一页</button>
        </nav>
      )}
      <RecoveredHistory />
    </section>
  );
}
