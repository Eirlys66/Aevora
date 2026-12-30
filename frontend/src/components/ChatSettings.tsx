import { useEffect, useState, type ReactNode } from "react";
import { request } from "../api/client";
import PersonaWakeSettings from "./PersonaWakeSettings";
import { useTheme } from "../ui/useTheme";
import ThemeSwitch from "../ui/ThemeSwitch";
import { useChatPreferences, type ChatPreferences } from "../ui/chatPreferences";
import { ChatIcon, ChatOverlay } from "./ChatChrome";
import BackgroundActivitySettings from "./BackgroundActivitySettings";

type Page = "main" | "reading" | "background" | "process" | "send" | "memory" | "autonomy" | "about";
const titles: Record<Page, string> = { main: "设置", reading: "文字与排版", background: "聊天背景", process: "过程信息展示", send: "发送方式", memory: "记忆整理", autonomy: "自主唤醒", about: "关于 Aevora" };
const fontLabels = { small: "小", standard: "标准", large: "大" };
function Toggle({ checked, onChange, label }: { checked: boolean; onChange: (value: boolean) => void; label: string }) {
  return <button type="button" className="chat-toggle" role="switch" aria-label={label} aria-checked={checked} onClick={() => onChange(!checked)}><span /></button>;
}
function Choices<T extends string>({ value, options, onChange, label }: { value: T; options: readonly (readonly [T, string])[]; onChange: (value: T) => void; label: string }) {
  return <div className="chat-choices" role="group" aria-label={label}>{options.map(([id, text]) => <button type="button" key={id} aria-pressed={value === id} onClick={() => onChange(id)}>{text}</button>)}</div>;
}
export default function ChatSettings({ activity, onClose, onModels, onTools, conversationName, modeName, memoryControls, initialPage = "main" }: {
  activity?: ReactNode;
  onClose: () => void; onModels: () => void; onTools: () => void; conversationName: string; modeName: string; memoryControls: ReactNode; initialPage?: Page;
}) {
  const [page, setPage] = useState<Page>(initialPage);
  const [buildInfo, setBuildInfo] = useState<{ commit: string; schema: string } | null>(null);
  useEffect(() => {
    if (page !== "about" || buildInfo) return;
    let alive = true;
    request<{ build_commit?: string; database?: { schema_version?: string | null } }>("/health")
      .then((res) => {
        if (!alive) return;
        setBuildInfo({
          commit: res.build_commit || "unknown",
          schema: res.database?.schema_version ? `v${res.database.schema_version}` : "",
        });
      })
      .catch(() => {});
    return () => { alive = false; };
  }, [page, buildInfo]);
  const [preferences, update] = useChatPreferences();
  const [theme, setTheme] = useTheme();
  const change = <K extends keyof ChatPreferences>(key: K, value: ChatPreferences[K]) => update({ [key]: value });
  const row = (label: string, value: string, next: Page) => <button className="chat-setting-row" onClick={() => setPage(next)}><span>{label}</span><small>{value}</small><ChatIcon name="chevron" /></button>;
  const preview = <div className="chat-reading-preview" aria-label="排版效果预览"><p className="chat-preview-assistant">回来了？慢慢说，我在听。</p><p className="chat-preview-user">今天有些事情想和你分享。</p></div>;
  return <ChatOverlay title={titles[page]} onClose={onClose}>
    <header className="chat-page-heading"><button className="chat-icon-button" aria-label={page === "main" ? "返回聊天" : "返回设置"} onClick={() => page === "main" ? onClose() : setPage("main")}><ChatIcon name="back" /></button><h2>{titles[page]}</h2><span /></header>
    <div className="chat-page-content">
      {page === "main" && <>
        {activity}
        <div className="chat-setting-panel">{row("自主唤醒与安静时段", "按人格设置", "autonomy")}</div>
        <BackgroundActivitySettings />
        <section className="chat-setting-group"><h3>外观与阅读<small>当前设备</small></h3><div className="chat-setting-panel">
          <div className="chat-setting-row"><span>外观主题<small>{theme === "light" ? "晨曦 · 浅色" : "月光 · 深色"}</small></span><ThemeSwitch theme={theme} onChange={setTheme} /></div>
          {row("文字与排版", `${fontLabels[preferences.fontSize]}字号`, "reading")}
          {row("聊天背景", preferences.background < 40 ? "安静" : preferences.background > 80 ? "鲜明" : "柔和", "background")}
          <div className="chat-setting-row"><span>减少动效</span><Toggle label="减少动效" checked={preferences.reducedMotion} onChange={(value) => change("reducedMotion", value)} /></div>
        </div></section>
        <section className="chat-setting-group"><h3>聊天偏好<small>当前设备的所有会话</small></h3><div className="chat-setting-panel">
          {row("过程信息展示", preferences.processDetail === "compact" ? "简洁" : "详细", "process")}
          {row("发送方式", preferences.sendMode === "enter" ? "Enter 发送" : "Ctrl / ⌘ + Enter", "send")}
          <div className="chat-setting-row"><span>保留未发送草稿</span><Toggle label="保留未发送草稿" checked={preferences.preserveDraft} onChange={(value) => change("preserveDraft", value)} /></div>
        </div></section>
        <section className="chat-setting-group"><h3>当前会话<small>{conversationName || "尚未选择会话"}</small></h3><div className="chat-setting-panel">
          {conversationName ? row("记忆整理", modeName, "memory") : <p className="chat-setting-note">创建会话后，可以设置它的整理方式。</p>}
        </div></section>
        <section className="chat-setting-group"><h3>高级设置</h3><div className="chat-setting-panel">
          <button className="chat-setting-row" onClick={onModels}><span>模型与连接</span><small>日常区共用</small><ChatIcon name="chevron" /></button>
          <button className="chat-setting-row" onClick={onTools}><span>工具连接与配置</span><ChatIcon name="chevron" /></button>
        </div></section>
        <button className="chat-about-link" onClick={() => setPage("about")}>关于 Aevora</button>
      </>}
      {page === "reading" && <>{preview}<section className="chat-setting-group"><h3>文字大小</h3><Choices label="文字大小" value={preferences.fontSize} options={[["small", "小"], ["standard", "标准"], ["large", "大"]]} onChange={(value) => change("fontSize", value)} /></section>
        <section className="chat-setting-group"><h3>行距</h3><Choices label="行距" value={preferences.lineHeight} options={[["normal", "标准"], ["relaxed", "宽松"]]} onChange={(value) => change("lineHeight", value)} /></section>
        <section className="chat-setting-group"><h3>消息间距</h3><Choices label="消息间距" value={preferences.spacing} options={[["compact", "紧凑"], ["comfortable", "舒适"]]} onChange={(value) => change("spacing", value)} /></section><p className="chat-setting-note">调整即时生效，保存在当前设备。</p></>}
      {page === "background" && <><div className="chat-background-preview">{preview}</div><section className="chat-setting-group"><h3>背景浓淡</h3><input className="chat-background-range" aria-label="背景浓淡" type="range" min="0" max="100" step="5" value={preferences.background} onChange={(event) => change("background", Number(event.target.value))} /><div className="chat-range-labels"><span>安静</span><span>鲜明</span></div></section><p className="chat-setting-note">只调整背景画面，文字与按钮保持清晰。背景素材与界面独立，后续可单独更换。</p></>}
      {page === "process" && <><section className="chat-setting-group"><h3>过程信息</h3><Choices label="过程信息" value={preferences.processDetail} options={[["compact", "简洁"], ["detailed", "详细"]]} onChange={(value) => change("processDetail", value)} /></section>
        <div className="chat-process-preview"><strong>正在使用工具…</strong><details open={preferences.processDetail === "detailed"}><summary>工具记录 · 1 项</summary><p>查询记忆 · 已完成</p></details></div>
        <div className="chat-setting-panel"><div className="chat-setting-row"><span>完成后自动收起</span><Toggle label="完成后自动收起" checked={preferences.autoCollapse} onChange={(value) => change("autoCollapse", value)} /></div></div><p className="chat-setting-note">简洁模式默认折叠过程，详细模式默认展开。重要状态、错误和待确认提示始终显示；过程说明仅展示助手公开返回的内容。</p></>}
      {page === "send" && <><section className="chat-setting-group"><h3>电脑端发送方式</h3><Choices label="电脑端发送方式" value={preferences.sendMode} options={[["enter", "Enter 发送"], ["modified", "Ctrl / ⌘ + Enter"]]} onChange={(value) => change("sendMode", value)} /></section><p className="chat-setting-note">Enter 发送时，可用 Shift + Enter 换行。手机与平板触屏端回车换行，点击发送按钮发送。</p><p className="chat-setting-note">未发送文字草稿按会话保存在当前浏览器标签页，会话切换、页面刷新或返回日常区后可以恢复。关闭标签页后不保证保留；尚未上传的附件不会自动保存。</p></>}
      {page === "memory" && memoryControls}
      {page === "autonomy" && <PersonaWakeSettings />}
      {page === "about" && <div className="chat-about"><h3>Aevora</h3><p>让过去有归处，让未来有可能。</p><p className="chat-setting-note">外观与聊天偏好保存在当前设备；记忆整理设置随当前会话保存。</p>{buildInfo && <p className="chat-setting-note">运行版本：{buildInfo.commit}{buildInfo.schema ? ` · 数据库 ${buildInfo.schema}` : ""}</p>}</div>}
    </div>
  </ChatOverlay>;
}
