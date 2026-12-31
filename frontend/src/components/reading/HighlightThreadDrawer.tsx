import { useCallback, useEffect, useState } from "react";
import {
  addThreadReply,
  askPartnerOnHighlight,
  confirmSendHighlightToChat,
  getHighlightThread,
  leaveHighlightForPartner,
  previewSendHighlightToChat,
  type ReadingAnnotation,
  type SendToChatPreview,
} from "../../api/readingCoread";
import { errorMessage } from "../../format";

export default function HighlightThreadDrawer({
  highlightId,
  ensureChapterOpened,
  onClose,
  onError,
}: {
  highlightId: string;
  ensureChapterOpened?: () => Promise<void>;
  onClose: () => void;
  onError: (msg: string | null) => void;
}) {
  const [shared, setShared] = useState(false);
  const [replies, setReplies] = useState<ReadingAnnotation[]>([]);
  const [quote, setQuote] = useState("");
  const [openingNote, setOpeningNote] = useState("");
  const [authorKind, setAuthorKind] = useState<"user" | "persona">("user");
  const [openingCreatedAt, setOpeningCreatedAt] = useState("");
  const [personaId, setPersonaId] = useState<string | null>(null);
  const [threadState, setThreadState] = useState("open");
  const [draft, setDraft] = useState("");
  const [busy, setBusy] = useState(false);
  const [localMsg, setLocalMsg] = useState<string | null>(null);
  const [chatPreview, setChatPreview] = useState<SendToChatPreview | null>(null);
  const [selectedConv, setSelectedConv] = useState("");

  const load = useCallback(async () => {
    try {
      await ensureChapterOpened?.();
      const res = await getHighlightThread(highlightId);
      setShared(res.highlight.visibility === "space");
      setQuote(res.highlight.quote_text);
      setOpeningNote(res.highlight.note_text || "");
      setAuthorKind(res.highlight.author_kind);
      setOpeningCreatedAt(res.highlight.created_at || "");
      setReplies(res.replies);
      setPersonaId(res.space.persona_id);
      setThreadState(res.thread_state);
    } catch (e) {
      onError(errorMessage(e));
    }
  }, [highlightId, ensureChapterOpened, onError]);

  useEffect(() => {
    void load();
  }, [load]);

  async function doNote() {
    if (!draft.trim()) return;
    setBusy(true);
    setLocalMsg(null);
    try {
      await addThreadReply(highlightId, draft.trim());
      setDraft("");
      await load();
    } catch (e) {
      setLocalMsg(errorMessage(e));
    } finally {
      setBusy(false);
    }
  }

  async function doLeave() {
    if (!draft.trim()) return;
    setBusy(true);
    setLocalMsg(null);
    try {
      await ensureChapterOpened?.();
      await leaveHighlightForPartner(highlightId, draft.trim());
      setDraft("");
      setLocalMsg("已加入他的待读列表，不会立即调用模型。");
      await load();
    } catch (e) {
      setLocalMsg(errorMessage(e));
    } finally {
      setBusy(false);
    }
  }

  async function doAsk() {
    if (!draft.trim()) return;
    setBusy(true);
    setLocalMsg(null);
    try {
      await ensureChapterOpened?.();
      await askPartnerOnHighlight(highlightId, draft.trim());
      setDraft("");
      await load();
    } catch (e) {
      // Preserve draft on failure / offline / door lock
      setLocalMsg(`${errorMessage(e)}（你的草稿已保留）`);
    } finally {
      setBusy(false);
    }
  }

  async function openChatPreview() {
    setBusy(true);
    setLocalMsg(null);
    try {
      const p = await previewSendHighlightToChat(highlightId, draft.trim());
      setChatPreview(p);
      setSelectedConv(p.conversations[0]?.id ?? "");
    } catch (e) {
      setLocalMsg(errorMessage(e));
    } finally {
      setBusy(false);
    }
  }

  async function confirmSendChat() {
    if (!chatPreview || !chatPreview.persona_id) return;
    setBusy(true);
    try {
      const res = await confirmSendHighlightToChat(highlightId, chatPreview.persona_id, selectedConv || undefined, draft.trim());
      setChatPreview(null);
      setDraft("");
      setLocalMsg(`已带到日常聊天（会话 ${res.conversation_id.slice(0, 8)}…）`);
    } catch (e) {
      setLocalMsg(errorMessage(e));
    } finally {
      setBusy(false);
    }
  }

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 10 }}>
      <div className="rr-row" style={{ justifyContent: "space-between" }}>
        <span className="rr-badge is-brass">
          {!shared ? "私密划线" : threadState === "replied" ? "已回应" : threadState === "pending_partner" ? "待他阅读回复" : "讨论中"}
        </span>
        <button type="button" className="rr-btn" onClick={onClose}>返回列表</button>
      </div>
      <blockquote className="rr-quote">{quote}</blockquote>
      <div style={{ display: "flex", flexDirection: "column", gap: 8 }}>
        {openingNote.trim() && (
          <div className="rr-list-item" data-opening-note="true">
            <div className="rr-meta-row">
              <span className="rr-badge is-brass">{authorKind === "user" ? "我" : "他"}</span>
              <span className="rr-badge">批注</span>
              {openingCreatedAt && (
                <span>{new Date(openingCreatedAt).toLocaleString("zh-CN", { month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit" })}</span>
              )}
            </div>
            <p style={{ margin: 0, fontSize: 13, whiteSpace: "pre-wrap" }}>{openingNote}</p>
          </div>
        )}
        {replies.map((r) => (
          <div key={r.id} className="rr-list-item">
            <div className="rr-meta-row">
              <span className="rr-badge is-brass">{r.author_kind === "user" ? "我" : "他"}</span>
              <span className="rr-badge">{r.interaction_mode === "leave_for_partner" ? "留给他看" : r.interaction_mode === "ask_now" ? "问问他" : r.interaction_mode === "partner_reply" ? "回复" : "批注"}</span>
              {r.reply_state === "pending_partner" && <span className="rr-badge">待读</span>}
              <span>{new Date(r.created_at).toLocaleString("zh-CN", { month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit" })}</span>
            </div>
            <p style={{ margin: 0, fontSize: 13, whiteSpace: "pre-wrap" }}>{r.body}</p>
          </div>
        ))}
        {replies.length === 0 && <p className="rr-muted">{!shared ? "私密划线仅自己可见，可在列表中编辑批注。" : (openingNote.trim() ? "还没有后续回复，可以直接回应这条批注。" : "还没有批注或回复，写下你的第一句想法吧。")}</p>}
      </div>

      {shared && <>
        <textarea
          className="rr-textarea"
          disabled={busy}
          value={draft}
          onChange={(e) => setDraft(e.target.value)}
          placeholder="写批注、留给他看，或直接问问他…"
        />
        {localMsg && <p className="rr-muted" style={{ margin: 0 }}>{localMsg}</p>}
        <div className="rr-actions">
          <button type="button" className="rr-btn" disabled={busy || !draft.trim()} onClick={() => void doNote()}>记批注</button>
          {personaId && (
            <>
              <button type="button" className="rr-btn" disabled={busy || !draft.trim()} onClick={() => void doLeave()}>留给他看</button>
              <button type="button" className="rr-btn is-primary" disabled={busy || !draft.trim()} onClick={() => void doAsk()}>问问他</button>
              <button type="button" className="rr-btn" disabled={busy} onClick={() => void openChatPreview()}>带到聊天里</button>
            </>
          )}
        </div>
      </>}
      {shared && chatPreview && (
        <div className="rr-modal-scrim" onMouseDown={(e) => { if (e.target === e.currentTarget) setChatPreview(null); }}>
          <section className="rr-modal" role="dialog" aria-modal="true" aria-label="确认带到聊天里">
            <header className="rr-modal-head"><h2>带到聊天里预览</h2><button type="button" className="rr-btn is-icon" onClick={() => setChatPreview(null)}>×</button></header>
            <p className="rr-muted" style={{ margin: 0 }}>将保留书名、虚构阅读语境和回到原句的链接，需你确认后发送。</p>
            <blockquote className="rr-quote" style={{ whiteSpace: "pre-wrap" }}>{chatPreview.preview_text}</blockquote>
            <label className="rr-field">
              目标会话
              <select className="rr-select" value={selectedConv} onChange={(e) => setSelectedConv(e.target.value)}>
                <option value="">新建共读讨论会话</option>
                {chatPreview.conversations.map((c) => <option key={c.id} value={c.id}>{c.title || "日常会话"}</option>)}
              </select>
            </label>
            <div className="rr-actions" style={{ justifyContent: "flex-end" }}>
              <button type="button" className="rr-btn" onClick={() => setChatPreview(null)}>取消</button>
              <button type="button" className="rr-btn is-primary" disabled={busy} onClick={() => void confirmSendChat()}>确认发送</button>
            </div>
          </section>
        </div>
      )}
    </div>
  );
}
