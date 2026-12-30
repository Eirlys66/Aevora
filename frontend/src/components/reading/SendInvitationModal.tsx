import { useEffect, useMemo, useState } from "react";
import { listDailyPersonas, type DailyPersona } from "../../api/personas";
import { listReadingBooks, type ReadingBook } from "../../api/reading";
import {
  previewReadingInvitation,
  sendReadingInvitation,
  type ReadingInvitation,
  type ReadingInvitationPreview,
} from "../../api/readingInvitations";
import { errorMessage } from "../../format";
import "./ReadingInvitationCard.css";

function makeIdemKey(): string {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    return `ui-${crypto.randomUUID()}`;
  }
  return `ui-${Date.now()}-${Math.random().toString(36).slice(2, 10)}`;
}

export default function SendInvitationModal({
  fixedBookId,
  fixedPersonaId,
  conversationId,
  onClose,
  onSent,
}: {
  fixedBookId?: string;
  fixedPersonaId?: string;
  conversationId?: string | null;
  onClose: () => void;
  onSent?: (inv: ReadingInvitation) => void;
}) {
  const [books, setBooks] = useState<ReadingBook[]>([]);
  const [personas, setPersonas] = useState<DailyPersona[]>([]);
  const [bookId, setBookId] = useState(fixedBookId || "");
  const [personaId, setPersonaId] = useState(fixedPersonaId || "");
  const [targetConvId, setTargetConvId] = useState(conversationId || "");
  const [text, setText] = useState("");
  const [preview, setPreview] = useState<ReadingInvitationPreview | null>(null);
  const [step, setStep] = useState<"edit" | "preview">("edit");
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const idemKey = useMemo(() => makeIdemKey(), []);

  useEffect(() => {
    listReadingBooks({ scope: "all" })
      .then((res) => {
        const active = res.books.filter((b) => !b.deleted_at && b.import_status === "ready");
        setBooks(active);
        setBookId((prev) => prev || fixedBookId || active[0]?.id || "");
      })
      .catch((e) => setErr(errorMessage(e)));
    listDailyPersonas()
      .then((ps) => {
        setPersonas(ps);
        setPersonaId((prev) => prev || fixedPersonaId || ps[0]?.id || "");
      })
      .catch(() => {});
  }, [fixedBookId, fixedPersonaId]);

  async function handlePreview() {
    if (!bookId || !personaId || !text.trim()) {
      setErr("请选择书籍、对方并写下邀请语。");
      return;
    }
    setBusy(true);
    setErr(null);
    try {
      const pv = await previewReadingInvitation(bookId, personaId);
      setPreview(pv);
      if (!targetConvId && !conversationId && pv.conversations[0]?.id) {
        setTargetConvId(pv.conversations[0].id);
      }
      setStep("preview");
    } catch (e) {
      setErr(errorMessage(e));
    } finally {
      setBusy(false);
    }
  }

  async function handleConfirmSend() {
    if (!bookId || !personaId || !text.trim()) return;
    setBusy(true);
    setErr(null);
    try {
      const res = await sendReadingInvitation({
        book_id: bookId,
        persona_id: personaId,
        invitation_text: text.trim(),
        conversation_id: targetConvId || conversationId || null,
        idempotency_key: idemKey,
        post_to_chat: true,
      });
      onSent?.(res.invitation);
      onClose();
    } catch (e) {
      setErr(errorMessage(e));
    } finally {
      setBusy(false);
    }
  }

  const chosenBook = books.find((b) => b.id === bookId);

  return (
    <div className="ric-modal-scrim" onMouseDown={(e) => { if (e.target === e.currentTarget) onClose(); }}>
      <section className="ric-modal" role="dialog" aria-modal="true" aria-label="发送共读邀请">
        <header className="ric-modal-head">
          <h2>寄出共读邀请笺</h2>
          <button type="button" className="ric-btn" onClick={onClose} aria-label="关闭">×</button>
        </header>

        {step === "edit" ? (
          <>
            <label className="ric-field">
              选择书籍
              <select value={bookId} disabled={!!fixedBookId} onChange={(e) => setBookId(e.target.value)}>
                {books.length === 0 && <option value="">书架暂无可邀请书籍</option>}
                {books.map((b) => (
                  <option key={b.id} value={b.id}>《{b.title}》{b.author ? ` — ${b.author}` : ""}</option>
                ))}
              </select>
            </label>
            <label className="ric-field">
              寄给哪位伙伴
              <select value={personaId} disabled={!!fixedPersonaId} onChange={(e) => setPersonaId(e.target.value)}>
                {personas.map((p) => (
                  <option key={p.id} value={p.id}>{p.label}</option>
                ))}
              </select>
            </label>
            <label className="ric-field">
              邀请语
              <textarea
                rows={4}
                maxLength={2000}
                value={text}
                onChange={(e) => setText(e.target.value)}
                placeholder="写下想一起读这本书的理由或一句开场白…"
              />
            </label>
            {err && <div className="ric-unavailable" role="alert">{err}</div>}
            <div className="ric-actions" style={{ justifyContent: "flex-end" }}>
              <button type="button" className="ric-btn" onClick={onClose}>取消</button>
              <button
                type="button"
                className="ric-btn is-primary"
                disabled={busy || !bookId || !personaId || !text.trim()}
                onClick={() => void handlePreview()}
              >
                预览邀请笺
              </button>
            </div>
          </>
        ) : preview && (
          <>
            <div className="ric-preview-box">
              <div><strong>寄给：</strong>{preview.persona_label}</div>
              <div><strong>书目：</strong>《{preview.book_snapshot.title}》（{preview.book_snapshot.author || "佚名"} · 第 {preview.book_snapshot.version_number} 版 · {preview.book_snapshot.chapter_count || 0} 章）</div>
              {preview.previous_count > 0 && (
                <div>历史往来：这本书你们此前已有 {preview.previous_count} 封邀请记录，本次会独立新增一封。</div>
              )}
              <div><strong>邀请原话：</strong>{text.trim()}</div>
              <div style={{ marginTop: 6, opacity: 0.85 }}>说明：预览仅含可分享书目信息；发送邀请本身不会授予正文访问权。</div>
            </div>
            {!conversationId && preview.conversations.length > 0 && (
              <label className="ric-field">
                投递到哪个会话
                <select value={targetConvId} onChange={(e) => setTargetConvId(e.target.value)}>
                  {preview.conversations.map((c) => (
                    <option key={c.id} value={c.id}>{c.title || "日常会话"}</option>
                  ))}
                </select>
              </label>
            )}
            {chosenBook && preview.existing_space_id && (
              <div style={{ fontSize: 12, opacity: 0.85 }}>提示：你们已有《{chosenBook.title}》的共读空间，接受时会保留既有进度。</div>
            )}
            {err && <div className="ric-unavailable" role="alert">{err}</div>}
            <div className="ric-actions" style={{ justifyContent: "flex-end" }}>
              <button type="button" className="ric-btn" disabled={busy} onClick={() => setStep("edit")}>返回修改</button>
              <button type="button" className="ric-btn is-primary" disabled={busy} onClick={() => void handleConfirmSend()}>
                {busy ? "寄出中…" : "确认寄出"}
              </button>
            </div>
          </>
        )}
      </section>
    </div>
  );
}
