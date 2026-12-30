import { useEffect, useState } from "react";
import * as api from "../api";
import { useStarcoreCounts } from "../ui/useStarcoreCounts";
import { useNotificationFeed } from "../ui/useNotificationFeed";
import StarcoreAttention from "./StarcoreAttention";
import StarcoreActivities from "./StarcoreActivities";
import StarcoreHealth from "./StarcoreHealth";
import "./Starcore.css";

type TabKey = "attention" | "activities" | "health";

const fmtTime = (value: string) =>
  new Date(value).toLocaleString("zh-CN", {
    month: "numeric",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  });

function UnreadRepliesStrip({ unreadCount }: { unreadCount: number }) {
  const [open, setOpen] = useState(false);
  const feed = useNotificationFeed<api.StarcoreNotice, number>((before, signal) =>
    api.getStarcoreNotices("reply", before, signal),
  );
  const unread = feed.items.filter((n) => !n.read_at);

  async function markRepliesRead(chunk: api.StarcoreNotice[]) {
    const conversations = new Set(
      chunk.map((n) => n.conversation_id).filter((id): id is string => !!id),
    );
    for (const cid of conversations) {
      await api.seeAssistantReplies(
        cid,
        chunk
          .filter((n) => n.conversation_id === cid && n.message_id)
          .map((n) => n.message_id!),
      );
    }
  }

  if (unreadCount === 0 && unread.length === 0) return null;
  const shownCount = unread.length || unreadCount;

  return (
    <section className="sc-replies-strip" aria-label="未读回复">
      <div className="sc-replies-head">
        <button
          type="button"
          className="sc-replies-toggle"
          aria-expanded={open}
          onClick={() => setOpen((v) => !v)}
        >
          <span aria-hidden="true">☾</span>
          <strong>{shownCount} 条未读聊天回复</strong>
          <small>{open ? "收起" : "展开查看"}</small>
        </button>
        {unread.length > 0 && (
          <button
            type="button"
            className="sc-link-btn"
            disabled={feed.reading}
            onClick={() => void feed.mark(unread, markRepliesRead)}
          >
            全部标为已读
          </button>
        )}
      </div>

      {open && (
        <div className="sc-replies-list">
          {unread.map((n) => (
            <div key={n.id} className="sc-reply-row">
              <div className="sc-reply-info">
                <span className="sc-chip sc-chip-persona">{n.persona_name ?? "Aevora"}</span>
                {n.conversation_name && <span className="sc-meta-sep">{n.conversation_name}</span>}
                <time dateTime={n.updated_at}>{fmtTime(n.updated_at)}</time>
              </div>
              {n.target && (
                <a href={`#${n.target}`}>
                  查看回复 <span aria-hidden="true">→</span>
                </a>
              )}
            </div>
          ))}
        </div>
      )}
    </section>
  );
}

export default function Starcore() {
  const counts = useStarcoreCounts();
  const [tab, setTab] = useState<TabKey>("activities");
  const [workerOnline, setWorkerOnline] = useState<boolean | null>(null);
  useEffect(() => {
    if (typeof counts?.worker_running === "boolean") {
      setWorkerOnline(counts.worker_running);
    }
  }, [counts]);
  const effectiveWorkerOnline = workerOnline ?? (typeof counts?.worker_running === "boolean" ? counts.worker_running : null);

  const attentionCount = counts?.attention ? counts.attention.unread : (counts?.action.unread ?? counts?.action.total ?? 0);
  const replyUnread = counts?.reply.unread ?? 0;

  return (
    <main className="aevora-ui starcore-page">
      <div className="starcore-sheet">
        <header className="sc-topbar">
          <div className="sc-topbar-left">
            <a className="starcore-back" href="#/home" aria-label="返回欢迎页">
              ←
            </a>
            <div className="sc-brand">
              <span className="sc-emblem-mini" aria-hidden="true">
                <img src="/welcome/starcore-overlay.webp" alt="" />
              </span>
              <div>
                <h1>星核 · 消息中心</h1>
                <p>统一查看待处理事项、后台行动与运行状态</p>
              </div>
            </div>
          </div>

          <div className="sc-topbar-right">
            {effectiveWorkerOnline !== null && (
              <span className={`sc-worker-pill${effectiveWorkerOnline ? " is-online" : " is-offline"}`}>
                <span className={`sc-dot${effectiveWorkerOnline ? " is-online" : " is-offline"}`} aria-hidden="true" />
                {effectiveWorkerOnline ? "后台在线" : "后台离线"}
              </span>
            )}
            <button
              type="button"
              className="sc-ghost-btn"
              onClick={() => window.dispatchEvent(new Event("aevora-notifications-refresh"))}
            >
              刷新
            </button>
          </div>
        </header>

        <UnreadRepliesStrip unreadCount={replyUnread} />

        <nav className="sc-tabs" role="tablist" aria-label="消息中心页签">
          <button
            type="button"
            role="tab"
            aria-selected={tab === "attention"}
            className={`sc-tab${tab === "attention" ? " is-active" : ""}`}
            onClick={() => setTab("attention")}
          >
            <span>需要处理</span>
            {attentionCount > 0 && (
              <span className="sc-tab-badge" aria-label={`${attentionCount} 项待处理`}>
                {attentionCount}
              </span>
            )}
          </button>

          <button
            type="button"
            role="tab"
            aria-selected={tab === "activities"}
            className={`sc-tab${tab === "activities" ? " is-active" : ""}`}
            onClick={() => setTab("activities")}
          >
            <span>后台动态</span>
          </button>

          <button
            type="button"
            role="tab"
            aria-selected={tab === "health"}
            className={`sc-tab${tab === "health" ? " is-active" : ""}`}
            onClick={() => setTab("health")}
          >
            <span>运行状态</span>
            {effectiveWorkerOnline === false && <span className="sc-tab-dot is-offline" aria-label="后台离线" />}
          </button>
        </nav>

        <div className="sc-stage">
          {tab === "attention" && <StarcoreAttention counts={counts?.attention} />}
          {tab === "activities" && <StarcoreActivities />}
          {tab === "health" && <StarcoreHealth onHealthLoaded={setWorkerOnline} />}
        </div>

        <footer className="starcore-footer">
          ✧<span>只读汇总 · 查看消息中心不会触发模型或重试任务</span>✧
        </footer>
      </div>
    </main>
  );
}
