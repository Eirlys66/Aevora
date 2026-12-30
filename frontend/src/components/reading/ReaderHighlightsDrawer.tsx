import { useState } from "react";
import { deleteReadingHighlight, patchReadingHighlight, type ReadingHighlight } from "../../api/reading";
import { errorMessage } from "../../format";
import HighlightThreadDrawer from "./HighlightThreadDrawer";

export default function ReaderHighlightsDrawer({
  highlights,
  activeHighlightId,
  ensureChapterOpened,
  onJumpHighlight,
  onHighlightsChanged,
  onError,
}: {
  highlights: ReadingHighlight[];
  activeHighlightId: string | null;
  ensureChapterOpened?: () => Promise<void>;
  onJumpHighlight: (h: ReadingHighlight) => void;
  onHighlightsChanged: () => void;
  onError: (msg: string | null) => void;
}) {
  const [editingId, setEditingId] = useState<string | null>(null);
  const [editingNote, setEditingNote] = useState("");
  const [threadHighlightId, setThreadHighlightId] = useState<string | null>(null);

  async function saveNote(h: ReadingHighlight) {
    try {
      await patchReadingHighlight(h.id, { note_text: editingNote });
      setEditingId(null);
      onHighlightsChanged();
    } catch (e) {
      onError(errorMessage(e));
    }
  }

  if (threadHighlightId) {
    return <HighlightThreadDrawer highlightId={threadHighlightId} ensureChapterOpened={ensureChapterOpened} onClose={() => setThreadHighlightId(null)} onError={onError} />;
  }

  return (
    <>
            {highlights.length === 0 && <p className="rr-muted">暂无划线或摘抄。选中书中文字即可添加。</p>}
            {highlights.map((h) => (
              <div key={h.id} className={`rr-list-item${activeHighlightId === h.id ? " is-active" : ""}`}>
                <div className="rr-meta-row">
                  <span className="rr-badge is-brass">{h.author_kind === "user" ? "我" : "他"}</span>
                  <span className="rr-badge">{h.style === "wavy" ? "波浪线" : h.style === "underline" ? "下划线" : "划线"}</span>
                  {h.is_excerpt && <span className="rr-badge">摘抄</span>}
                  {h.anchor_status === "unmatched" && <span className="rr-badge is-danger">待重定位</span>}
                  <span>{h.visibility === "private" ? "私密" : "共读可见"}</span>
                </div>
                <blockquote className="rr-quote">{h.quote_text}</blockquote>
                {editingId === h.id ? (
                  <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
                    <textarea className="rr-textarea" value={editingNote} onChange={(e) => setEditingNote(e.target.value)} />
                    <div className="rr-actions">
                      <button type="button" className="rr-btn is-primary" onClick={() => void saveNote(h)}>保存</button>
                      <button type="button" className="rr-btn" onClick={() => setEditingId(null)}>取消</button>
                    </div>
                  </div>
                ) : (
                  h.note_text && <p style={{ margin: 0, fontSize: 13 }}>{h.note_text}</p>
                )}
                <div className="rr-actions">
                  <button type="button" className="rr-btn is-primary" onClick={() => setThreadHighlightId(h.id)}>{h.visibility === "private" ? "查看记录" : "讨论/互动"}</button>
                  <button type="button" className="rr-btn" onClick={() => onJumpHighlight(h)}>定位原句</button>
                  {h.author_kind === "user" && (
                    <>
                      <button type="button" className="rr-btn" onClick={() => { setEditingId(h.id); setEditingNote(h.note_text || ""); }}>批注</button>
                      <button type="button" className="rr-btn" onClick={() => void patchReadingHighlight(h.id, { is_excerpt: !h.is_excerpt }).then(onHighlightsChanged).catch((e) => onError(errorMessage(e)))}>
                        {h.is_excerpt ? "取消摘抄" : "收藏摘抄"}
                      </button>
                      <button type="button" className="rr-btn is-danger" onClick={() => void deleteReadingHighlight(h.id).then(onHighlightsChanged).catch((e) => onError(errorMessage(e)))}>删除</button>
                    </>
                  )}
                </div>
              </div>
            ))}
    </>
  );
}
