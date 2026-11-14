import AevoraDialog from "./AevoraDialog";
import ThemeSwitch from "./ThemeSwitch";
import { useTheme } from "./useTheme";
import "./AppearancePanel.css";

export default function AppearancePanel({ onClose }: { onClose: () => void }) {
  const [theme, setTheme] = useTheme();
  return <AevoraDialog title="外观" eyebrow="MOONLIGHT & FIRST LIGHT"
    description="为通用界面选择浅色或深色，让每次停留都舒适。" onClose={onClose}>
    <section className="aevora-panel appearance-preference">
      <span className="appearance-symbol" aria-hidden="true">✧</span>
      <div><h3>通用界面主题</h3><p role="status">{theme === "dark" ? "月光 · 深色模式" : "晨曦 · 浅色模式"}</p></div>
      <ThemeSwitch theme={theme} onChange={setTheme} />
    </section>
    <p className="appearance-hint">轻点或左右拖动切换，选择会自动记住。</p>
    <p className="appearance-cover-note">欢迎页与日常区主界面会切换对应背景，卡片与人物保留当前设计。</p>
    <div className="appearance-actions"><button type="button" className="aevora-button is-primary" onClick={onClose}>完成</button></div>
  </AevoraDialog>;
}
