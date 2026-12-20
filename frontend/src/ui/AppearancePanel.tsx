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
    <p className="appearance-cover-note">浅色欢迎页与人格页显示列车主题，深色保留月光风格。</p>
    <div className="appearance-actions"><button type="button" className="aevora-button is-primary" onClick={onClose}>完成</button></div>
  </AevoraDialog>;
}
