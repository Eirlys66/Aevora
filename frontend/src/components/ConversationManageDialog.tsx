import { useEffect, useRef, useState, type FormEvent } from "react";
import { archiveDailyConversation, getConversationDeletionImpact, renameDailyConversation,
  type ConversationDeletionImpact, type DailyConversation } from "../api";
import { ChatIcon, ChatOverlay } from "./ChatChrome";

type Props = {
  conversation: DailyConversation;
  deletionBlocked: boolean;
  onRenamed: (conversation: DailyConversation) => void;
  onArchived: (conversationId: string) => void;
  onClose: () => void;
};

export default function ConversationManageDialog({ conversation, deletionBlocked, onRenamed, onArchived, onClose }: Props) {
  const [title, setTitle] = useState(conversation.title);
  const [impact, setImpact] = useState<ConversationDeletionImpact | null>(null);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const mounted = useRef(true);
  useEffect(() => { mounted.current = true; return () => { mounted.current = false; }; }, []);
  const close = () => { if (!pending) onClose(); };

  async function rename(event: FormEvent) {
    event.preventDefault();
    if (pending || !title.trim()) return;
    setPending(true); setError(null);
    try {
      const updated = await renameDailyConversation(conversation.id, title.trim());
      if (mounted.current) onRenamed(updated);
    } catch (err) {
      if (mounted.current) setError(err instanceof Error ? err.message : "改名失败，请重试");
    } finally { if (mounted.current) setPending(false); }
  }

  async function previewDeletion() {
    if (pending || deletionBlocked) return;
    setPending(true); setError(null);
    try {
      const result = await getConversationDeletionImpact(conversation.id);
      if (mounted.current) setImpact(result);
    } catch (err) {
      if (mounted.current) setError(err instanceof Error ? err.message : "读取会话信息失败，请重试");
    } finally { if (mounted.current) setPending(false); }
  }

  async function archive() {
    if (pending || deletionBlocked || !impact) return;
    setPending(true); setError(null);
    try {
      await archiveDailyConversation(conversation.id, impact.plan_digest);
      if (mounted.current) onArchived(conversation.id);
    } catch (err) {
      if (mounted.current) {
        setImpact(null);
        setError(err instanceof Error ? err.message : "删除失败，请重新检查后重试");
      }
    } finally { if (mounted.current) setPending(false); }
  }

  return <ChatOverlay title="管理会话" onClose={close}>
    <header className="chat-page-heading">
      <button type="button" className="chat-icon-button" disabled={pending} aria-label="返回会话列表" onClick={close}><ChatIcon name="back" /></button>
      <h2>管理会话</h2><span />
    </header>
    <div className="chat-page-content chat-conversation-settings" aria-busy={pending}>
      <p className="chat-setting-note">会话 ID：{conversation.id}</p>
      {error && <p role="alert" className="chat-tool-attention">{error}</p>}
      {!impact ? <>
        <form onSubmit={event => void rename(event)}>
          <label className="chat-conversation-name">会话名称
            <input value={title} maxLength={200} required disabled={pending} onChange={event => setTitle(event.target.value)} />
          </label>
          <p className="chat-setting-note">只修改显示名称，记忆来源仍使用会话 ID。</p>
          <button type="submit" className="daily-primary" disabled={pending || !title.trim() || title.trim() === conversation.title}>保存名称</button>
        </form>
        <section className="chat-conversation-delete">
          <h3>删除会话窗口</h3>
          <p>从会话列表隐藏，保留原文、附件和已生成的记忆。</p>
          <p>删除后不能继续在该窗口聊天或整理；尚未整理的原文不再自动处理，建议先完成整理。</p>
          {deletionBlocked && <p role="status">当前会话正在处理，请结束后再删除。</p>}
          <button type="button" className="daily-secondary" disabled={pending || deletionBlocked} onClick={() => void previewDeletion()}>{pending ? "处理中…" : "删除会话"}</button>
        </section>
      </> : <section className="chat-conversation-delete" aria-label="删除确认">
        <h3>确认删除这个窗口？</h3>
        <p>「{conversation.title || "新会话"}」将从会话列表隐藏。</p>
        <p>保留 {impact.user_message_count} 条用户原文、{impact.assistant_message_count} 条助手回复及 {impact.media_reference_count} 处附件引用；已生成的记忆也会保留。</p>
        <p>这不会让模型忘记相关内容。该窗口不能继续聊天或整理，当前没有界面恢复入口。</p>
        <div className="daily-modal-actions">
          <button type="button" className="daily-secondary" disabled={pending} onClick={() => setImpact(null)}>取消删除</button>
          <button type="button" className="daily-primary" disabled={pending || deletionBlocked} onClick={() => void archive()}>{pending ? "删除中…" : "确认删除窗口"}</button>
        </div>
      </section>}
    </div>
  </ChatOverlay>;
}
