import { useEffect, useState } from "react";
import { type DailyPersona } from "../../api/personas";
import {
  deleteReadingBook,
  inviteReadingSpace,
  patchReadingBook,
  uploadReadingCover,
  type ReadingBook,
  type ReadingBookStatus,
  type ReadingDeletionImpact,
} from "../../api/reading";
import { errorMessage } from "../../format";
import ReadingModeSettings, { type ReadingModeValue } from "./ReadingModeSettings";
import { BookDetailTracesSection } from "./PartnerReadingTracesCard";

export default function ReadingShelfModals({
  personas,
  defaultPersonaId,
  inviteTarget,
  onCloseInvite,
  editTarget,
  onCloseEdit,
  deleteImpact,
  onCloseDelete,
  onReload,
  onError,
}: {
  personas: DailyPersona[];
  defaultPersonaId: string;
  inviteTarget: ReadingBook | null;
  onCloseInvite: () => void;
  editTarget: ReadingBook | null;
  onCloseEdit: () => void;
  deleteImpact: ReadingDeletionImpact | null;
  onCloseDelete: () => void;
  onReload: () => Promise<void>;
  onError: (msg: string | null) => void;
}) {
  const defaultInviteMode = (): ReadingModeValue => ({ boundary_mode: "accompany", allow_ahead: false, free_reading_enabled: false });
  const resolveInviteMode = (book: ReadingBook | null, pid: string): ReadingModeValue => {
    const existing = book?.spaces?.find((sp) => sp.space_kind === "coread" && sp.status === "active" && sp.persona_id === pid);
    if (!existing) return defaultInviteMode();
    return {
      boundary_mode: existing.boundary_mode === "independent" ? "independent" : "accompany",
      allow_ahead: existing.boundary_mode === "independent" ? !!existing.allow_ahead : false,
      free_reading_enabled: !!existing.free_reading_enabled,
    };
  };

  const [invitePersonaId, setInvitePersonaId] = useState(defaultPersonaId);
  const [inviteMode, setInviteMode] = useState<ReadingModeValue>(defaultInviteMode);
  const [editTitle, setEditTitle] = useState("");
  const [editAuthor, setEditAuthor] = useState("");
  const [editCategory, setEditCategory] = useState("");
  const [editTags, setEditTags] = useState("");
  const [editStatus, setEditStatus] = useState<ReadingBookStatus>("want_to_read");
  const [deleteInvitations, setDeleteInvitations] = useState(false);

  const existingInviteSpace = inviteTarget?.spaces?.find(
    (sp) => sp.space_kind === "coread" && sp.status === "active" && sp.persona_id === invitePersonaId,
  ) ?? null;

  useEffect(() => {
    if (!inviteTarget) {
      setInviteMode(defaultInviteMode());
      setInvitePersonaId(defaultPersonaId || personas[0]?.id || "");
      return;
    }
    const nextPid = defaultPersonaId || personas[0]?.id || "";
    setInvitePersonaId(nextPid);
    setInviteMode(resolveInviteMode(inviteTarget, nextPid));
  }, [inviteTarget, defaultPersonaId, personas]);

  useEffect(() => { setDeleteInvitations(false); }, [deleteImpact]);

  useEffect(() => {
    if (!editTarget) return;
    setEditTitle(editTarget.title);
    setEditAuthor(editTarget.author);
    setEditCategory(editTarget.category);
    setEditTags(editTarget.tags.join(", "));
    setEditStatus(editTarget.owner_status);
  }, [editTarget]);

  async function saveEdit() {
    if (!editTarget) return;
    try {
      await patchReadingBook(editTarget.id, {
        title: editTitle,
        author: editAuthor,
        category: editCategory,
        tags: editTags.split(/[,，]/).map((s) => s.trim()).filter(Boolean),
        owner_status: editStatus,
      });
      onCloseEdit();
      await onReload();
    } catch (e) {
      onError(errorMessage(e));
    }
  }

  async function handleInvite() {
    if (!inviteTarget || !invitePersonaId) return;
    try {
      await inviteReadingSpace(inviteTarget.id, invitePersonaId, inviteMode.boundary_mode, { allow_ahead: inviteMode.allow_ahead, free_reading_enabled: inviteMode.free_reading_enabled });
      onCloseInvite();
      await onReload();
    } catch (e) {
      onError(errorMessage(e));
    }
  }

  return (
    <>
      {inviteTarget && (
        <div className="rr-modal-scrim" onMouseDown={(e) => { if (e.target === e.currentTarget) onCloseInvite(); }}>
          <section className="rr-modal" role="dialog" aria-modal="true" aria-label="邀请共读">
            <header className="rr-modal-head"><h2>邀请共读：《{inviteTarget.title}》</h2><button type="button" className="rr-btn is-icon" onClick={onCloseInvite}>×</button></header>
            <p className="rr-muted">每位人格拥有独立共读空间，正文复用，批注、进度与记忆互相隔离。</p>
            <label className="rr-field">
              选择人格
              <select
                className="rr-select"
                value={invitePersonaId}
                onChange={(e) => {
                  const nextPid = e.target.value;
                  setInvitePersonaId(nextPid);
                  setInviteMode(resolveInviteMode(inviteTarget, nextPid));
                }}
              >
                {personas.map((p) => <option key={p.id} value={p.id}>{p.label}</option>)}
              </select>
            </label>
            {existingInviteSpace && (
              <p className="rr-muted" style={{ margin: 0, fontSize: 12 }}>当前已存在共读空间，以下回显其现有设置，确认后将更新。</p>
            )}
            <ReadingModeSettings value={inviteMode} onChange={setInviteMode} />
            <div className="rr-actions" style={{ justifyContent: "flex-end" }}>
              <button type="button" className="rr-btn" onClick={onCloseInvite}>取消</button>
              <button type="button" className="rr-btn is-primary" onClick={() => void handleInvite()}>{existingInviteSpace ? "更新共读设置" : "建立共读空间"}</button>
            </div>
          </section>
        </div>
      )}

      {editTarget && (
        <div className="rr-modal-scrim" onMouseDown={(e) => { if (e.target === e.currentTarget) onCloseEdit(); }}>
          <section className="rr-modal" role="dialog" aria-modal="true" aria-label="编辑书籍信息">
            <header className="rr-modal-head"><h2>编辑书籍信息</h2><button type="button" className="rr-btn is-icon" onClick={onCloseEdit}>×</button></header>
            <label className="rr-field">书名<input className="rr-input" value={editTitle} onChange={(e) => setEditTitle(e.target.value)} /></label>
            <label className="rr-field">作者<input className="rr-input" value={editAuthor} onChange={(e) => setEditAuthor(e.target.value)} /></label>
            <label className="rr-field">分类<input className="rr-input" value={editCategory} onChange={(e) => setEditCategory(e.target.value)} /></label>
            <label className="rr-field">标签（逗号分隔）<input className="rr-input" value={editTags} onChange={(e) => setEditTags(e.target.value)} /></label>
            <label className="rr-field">
              阅读状态
              <select className="rr-select" value={editStatus} onChange={(e) => setEditStatus(e.target.value as ReadingBookStatus)}>
                <option value="want_to_read">想读</option>
                <option value="reading">在读</option>
                <option value="paused">搁置</option>
                <option value="finished">已读完</option>
              </select>
            </label>
            <label className="rr-field">
              更换封面
              <input type="file" accept="image/png,image/jpeg,image/webp,image/gif" onChange={(e) => {
                const f = e.target.files?.[0];
                if (f && editTarget) void uploadReadingCover(editTarget.id, f).then(onReload).catch((err) => onError(errorMessage(err)));
              }} />
            </label>
            <BookDetailTracesSection book={editTarget} defaultPersonaId={defaultPersonaId} onError={onError} />
            <div className="rr-actions" style={{ justifyContent: "flex-end" }}>
              <button type="button" className="rr-btn" onClick={onCloseEdit}>取消</button>
              <button type="button" className="rr-btn is-primary" onClick={() => void saveEdit()}>保存</button>
            </div>
          </section>
        </div>
      )}

      {deleteImpact && (
        <div className="rr-modal-scrim" onMouseDown={(e) => { if (e.target === e.currentTarget) onCloseDelete(); }}>
          <section className="rr-modal" role="dialog" aria-modal="true" aria-label="确认永久删除">
            <header className="rr-modal-head"><h2>永久删除《{deleteImpact.title}》</h2><button type="button" className="rr-btn is-icon" onClick={onCloseDelete}>×</button></header>
            <p className="rr-muted">以下关联记录将被一并永久清除，无法恢复：{deleteImpact.versions} 个正文版本、{deleteImpact.spaces} 个阅读空间、{deleteImpact.highlights} 条划线/摘抄、{deleteImpact.resources} 项图片资源。{typeof deleteImpact.invitations === "number" && deleteImpact.invitations > 0 ? `另有 ${deleteImpact.invitations} 封共读邀请记录。` : ""}</p>
            {typeof deleteImpact.invitations === "number" && deleteImpact.invitations > 0 && (
              <label className="rr-row" style={{ fontSize: 13 }}>
                <input type="checkbox" checked={deleteInvitations} onChange={(e) => setDeleteInvitations(e.target.checked)} />
                同时清理该书的共读邀请记录（不勾选则仅保留失效历史，不恢复封面）
              </label>
            )}
            <div className="rr-actions" style={{ justifyContent: "flex-end" }}>
              <button type="button" className="rr-btn" onClick={onCloseDelete}>取消</button>
              <button type="button" className="rr-btn is-danger" onClick={() => void deleteReadingBook(deleteImpact.book_id, true, deleteInvitations).then(() => { onCloseDelete(); return onReload(); }).catch((e) => onError(errorMessage(e)))}>确认永久删除</button>
            </div>
          </section>
        </div>
      )}
    </>
  );
}
