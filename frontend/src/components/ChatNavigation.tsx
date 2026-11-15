import type { DailyConversation, DailyHomeCard } from "../api";
import { ChatAvatar, ChatIcon, ChatOverlay } from "./ChatChrome";

export type DailyPanel = "memoryPrompts" | "memoryCenter" | "worldbook" | "models" | "tools" | "domains" | "materialPool" | "topicDigest" | "reflectionReview" | "cognitionReview" | "album";
const entries: { id: DailyPanel; label: string; detail: string }[] = [
  { id: "worldbook", label: "世界书", detail: "人格设定与常驻资料" },
  { id: "album", label: "相册", detail: "回看对话里的图片" },
  { id: "tools", label: "工具包", detail: "查看工具与连接配置" },
  { id: "models", label: "模型配置", detail: "日常区共用的模型连接" },
  { id: "domains", label: "域", detail: "查看与管理主题范围" },
  { id: "memoryPrompts", label: "记忆提示词", detail: "全局整理要求，查看、修改与回退" },
  { id: "memoryCenter", label: "记忆总览", detail: "追溯对话如何成为记忆，查看正文与版本" },
  { id: "materialPool", label: "材料池", detail: "查看整理后的材料" },
  { id: "topicDigest", label: "主题摘要", detail: "查看逐渐积累的主题" },
  { id: "reflectionReview", label: "反思整理", detail: "回看与整理反思卡片" },
  { id: "cognitionReview", label: "认知整理", detail: "查看月度认知整理状态" },
];
const modeLabels = { retain: "保留整理", idle: "空闲整理", manual: "手动整理" };

export function ConversationDrawer({ name, english, card, conversations, activeId, loading, onSelect, onCreate, onFunctions, onSettings, onClose }: {
  name: string; english?: string; card?: DailyHomeCard; conversations: DailyConversation[]; activeId: string; loading: boolean;
  onSelect: (id: string) => void; onCreate: () => void; onFunctions: () => void; onSettings: () => void; onClose: () => void;
}) {
  return <ChatOverlay title="会话列表" onClose={onClose} drawer>
    <header className="chat-drawer-head"><div className="chat-persona"><ChatAvatar card={card} label={name} /><div><strong>{name}</strong>{english && <small lang="en">{english}</small>}</div></div>
      <button className="chat-icon-button" aria-label="收起会话列表" onClick={onClose}><ChatIcon name="back" /></button></header>
    <button className="chat-new-conversation" disabled={loading} onClick={onCreate}><ChatIcon name="plus" />新建会话</button>
    <div className="chat-list-label">会话<span>{conversations.length}</span></div>
    <nav className="chat-conversation-list" aria-label="当前人格的会话">
      {conversations.map((conversation) => <button key={conversation.id} className={`chat-conversation${conversation.id === activeId ? " is-active" : ""}`}
        aria-current={conversation.id === activeId ? "true" : undefined} onClick={() => onSelect(conversation.id)}>
        <span className="chat-conversation-title">{conversation.title || "新会话"}</span>
        <span className="chat-conversation-meta"><small>{modeLabels[conversation.distill_mode ?? "retain"]}</small><time dateTime={conversation.updated_at}>{new Date(conversation.updated_at).toLocaleDateString("zh-CN", { month: "numeric", day: "numeric" })}</time></span>
      </button>)}
      {!loading && conversations.length === 0 && <p className="chat-muted">还没有会话，从第一句话开始吧。</p>}
    </nav>
    <div className="chat-map-placeholder"><ChatIcon name="star" /><span>专属地图入口<small>待设计</small></span></div>
    <footer className="chat-drawer-footer"><button onClick={onFunctions}><ChatIcon name="grid" /><span>功能中心</span><ChatIcon name="chevron" /></button>
      <button className="chat-settings-entry" aria-label="设置" onClick={onSettings}><ChatIcon name="settings" /></button></footer>
  </ChatOverlay>;
}

export function ChatFunctionCenter({ onClose, onOpen }: { onClose: () => void; onOpen: (panel: DailyPanel) => void }) {
  return <ChatOverlay title="功能中心" onClose={onClose}>
    <header className="chat-page-heading"><button className="chat-icon-button" onClick={onClose} aria-label="返回聊天"><ChatIcon name="back" /></button><h2>功能中心</h2><span /></header>
    <div className="chat-page-content"><p className="chat-page-intro">对话之外，也在这里慢慢积累。</p><div className="chat-feature-list">
      {entries.map((entry) => <button key={entry.id} onClick={() => onOpen(entry.id)}><span><strong>{entry.label}</strong><small>{entry.detail}</small></span><ChatIcon name="chevron" /></button>)}
    </div></div>
  </ChatOverlay>;
}
