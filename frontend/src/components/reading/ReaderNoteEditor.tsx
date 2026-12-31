export default function ReaderNoteEditor({
  selNote,
  onChangeNote,
  selVisibility,
  onSelectVisibility,
  selExcerpt,
  onToggleExcerpt,
  canCrossPage,
  savingSel,
  onCollapse,
  onStartCrossPage,
  onCancel,
  onSave,
}: {
  selNote: string;
  onChangeNote: (val: string) => void;
  selVisibility: "private" | "space";
  onSelectVisibility: (vis: "private" | "space") => void;
  selExcerpt: boolean;
  onToggleExcerpt: (next: boolean) => void;
  canCrossPage: boolean;
  savingSel: boolean;
  onCollapse: () => void;
  onStartCrossPage: () => void;
  onCancel: () => void;
  onSave: () => void;
}) {
  return (
    <div className="rr-note-editor">
      <div className="rr-note-editor-head">
        <span>写批注</span>
        <button type="button" className="rr-link-btn rr-quote-toggle" disabled={savingSel} onClick={onCollapse}>收起</button>
      </div>
      <textarea
        className="rr-textarea rr-note-textarea"
        autoFocus
        disabled={savingSel}
        value={selNote}
        onChange={(e) => onChangeNote(e.target.value)}
        placeholder="写下此刻的想法（可选，不会触发模型调用）…"
      />
      <div className="rr-row rr-sel-opts-row">
        <div className="rr-vis-group" role="group" aria-label="可见范围">
          <button
            type="button"
            disabled={savingSel}
            aria-pressed={selVisibility === "space"}
            className={`rr-vis-pill${selVisibility === "space" ? " is-active" : ""}`}
            onClick={() => onSelectVisibility("space")}
          >
            共读可见
          </button>
          <button
            type="button"
            disabled={savingSel}
            aria-pressed={selVisibility === "private"}
            className={`rr-vis-pill${selVisibility === "private" ? " is-active" : ""}`}
            onClick={() => onSelectVisibility("private")}
          >
            仅自己可见
          </button>
        </div>
        <label className="rr-row rr-sel-excerpt-label" style={{ fontSize: 12 }}>
          <input type="checkbox" disabled={savingSel} checked={selExcerpt} onChange={(e) => onToggleExcerpt(e.target.checked)} />
          同时收入摘抄本
        </label>
      </div>
      <div className="rr-actions rr-note-actions">
        <div>
          {canCrossPage && (
            <button type="button" className="rr-btn rr-btn-subtle" disabled={savingSel} onClick={onStartCrossPage}>跨页续选</button>
          )}
        </div>
        <div className="rr-actions">
          <button type="button" className="rr-btn" disabled={savingSel} onClick={onCancel}>取消</button>
          <button type="button" className="rr-btn is-primary" disabled={savingSel} onClick={onSave}>
            {savingSel ? "保存中…" : "保存批注"}
          </button>
        </div>
      </div>
    </div>
  );
}
