import type { DailyDistillMode } from "../api";
import { ChatOverlay } from "./ChatChrome";
import { MEMORY_MODE_LABELS } from "./ChatMemoryStatus";

type Props = {
  title: string;
  mode: DailyDistillMode;
  minutes: string;
  messages: string;
  creating: boolean;
  onModeChange: (mode: DailyDistillMode) => void;
  onTitleChange: (value: string) => void;
  onMinutesChange: (value: string) => void;
  onMessagesChange: (value: string) => void;
  onCreate: () => void | Promise<void>;
  onClose: () => void;
};

export default function NewConversationDialog({ title, mode: selectedMode, minutes, messages, creating, onTitleChange, onModeChange, onMinutesChange, onMessagesChange, onCreate, onClose }: Props) {
  return <ChatOverlay title="新建会话" onClose={() => onClose()}>
        <div className="daily-modal daily-mode-modal">
          <label className="chat-conversation-name">会话名称（可选）
            <input value={title} maxLength={200} disabled={creating} placeholder="留空则用第一条消息命名" onChange={event => onTitleChange(event.target.value)} />
          </label>
          <h3>这个窗口怎么整理记忆？</h3>
          <ul>
            <li><strong>保留整理</strong>：按容量或消息积累提醒、要求整理，整理后按消息条数保留近期完整回合。</li>
            <li><strong>空闲整理</strong>：安静够久且攒够条数，后台自动整理；不保留尾部原文。</li>
            <li><strong>手动整理</strong>：只在你点「整理当前记忆」时整理。</li>
          </ul>
          <div className="daily-modal-options">
            {(["retain", "idle", "manual"] as DailyDistillMode[]).map((mode) => (
              <label key={mode} className={`daily-modal-option ${selectedMode === mode ? "active" : ""}`}>
                <input
                  type="radio" name="new-conv-mode" value={mode}
                  checked={selectedMode === mode}
                  onChange={() => onModeChange(mode)}
                />
                <span>{MEMORY_MODE_LABELS[mode]}</span>
              </label>
            ))}
          </div>
          {selectedMode === "idle" && <div className="daily-modal-params">
            <label className="daily-mode-setting">
              空闲
              <input
                type="number" min={10} max={50} value={minutes}
                onChange={(event) => onMinutesChange(event.target.value)}
              />
              分钟
            </label>
            <label className="daily-mode-setting">
              至少
              <input
                type="number" min={5} max={100} value={messages}
                onChange={(event) => onMessagesChange(event.target.value)}
              />
              条未整理
            </label>
          </div>}
          <p className="daily-modal-hint">随时可以在这个窗口里改；已有窗口继续用原来的设置。</p>
          <div className="daily-modal-actions">
            <button className="daily-secondary" onClick={() => onClose()}>取消</button>
            <button className="daily-primary" disabled={creating} onClick={() => void onCreate()}>{creating ? "创建中…" : "创建"}</button>
          </div>
        </div>
      </ChatOverlay>;
}
