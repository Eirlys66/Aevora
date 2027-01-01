import { useState } from "react";
import {
  updateReadingResumeSettings,
  type BookMemoryCategoryStat,
  type BookMemoryView,
  type ReadingResumeSettings,
} from "../../api/readingMemory";
import { errorMessage } from "../../format";

export const MEMORY_SHELVES = [
  ["recent_chapter_summaries", "章节摘要"],
  ["stage_summaries", "阶段摘要"],
  ["facts", "人物与事件"],
  ["annotation_digests", "批注摘要"],
  ["latest_journals", "阅读手记"],
] as const;

function statusTone(status: BookMemoryCategoryStat["status"]): string {
  if (status === "完整保留") return "is-ok";
  if (status === "部分缩短") return "is-warn";
  if (status === "部分未带入") return "is-trim";
  return "is-empty";
}

function formatCategoryDetail(cat: BookMemoryCategoryStat): string {
  if (cat.candidate_count === 0) return "0 / 0";
  const base = `${cat.included_count} / ${cat.candidate_count}`;
  const notes: string[] = [];
  if (cat.shortened_count > 0) notes.push(`缩短 ${cat.shortened_count}`);
  if (cat.dropped_count > 0) notes.push(`未带入 ${cat.dropped_count}`);
  return notes.length > 0 ? `${base}（${notes.join("，")}）` : base;
}

export function ResumeBudgetSelector({
  settings,
  onSaved,
}: {
  settings: ReadingResumeSettings;
  onSaved: () => void;
}) {
  const [saving, setSaving] = useState<number | null>(null);
  const [notice, setNotice] = useState("");
  const [err, setErr] = useState("");

  async function choose(value: number) {
    if (saving !== null || value === settings.resume_max_chars) return;
    setSaving(value);
    setNotice("");
    setErr("");
    try {
      await updateReadingResumeSettings(value);
      setNotice(`已切换为 ${value.toLocaleString()} 字符（全局生效）`);
      onSaved();
    } catch (e) {
      setErr(errorMessage(e));
    } finally {
      setSaving(null);
    }
  }

  return (
    <section className="rr-budget-settings" aria-label="续读前情容量设置">
      <div className="rr-budget-settings-head">
        <strong>续读前情容量</strong>
        <span>全局设置 · 默认 {settings.default_resume_max_chars.toLocaleString()} 字符</span>
      </div>
      <div className="rr-budget-options" role="group" aria-label="选择续读容量档位">
        {settings.allowed_options.map((opt) => {
          const active = opt === settings.resume_max_chars;
          const isDef = opt === settings.default_resume_max_chars;
          return (
            <button
              key={opt}
              type="button"
              className={`rr-budget-opt${active ? " is-active" : ""}`}
              aria-pressed={active}
              disabled={saving !== null}
              onClick={() => void choose(opt)}
            >
              <span>{opt.toLocaleString()}</span>
              {isDef && <small>默认</small>}
            </button>
          );
        })}
      </div>
      <p className="rr-budget-note">修改后下一次恢复前情立即生效，无需重启或重建摘要。主动查阅与正文阅读额度独立计算。</p>
      {notice && <p className="rr-budget-feedback is-ok" role="status">{notice}</p>}
      {err && <p className="rr-budget-feedback is-err" role="alert">{err}</p>}
    </section>
  );
}

export default function BookContextPreview({
  data,
  onRefresh,
}: {
  data: BookMemoryView;
  onRefresh: () => void;
}) {
  const p = data.preview;
  const items = Object.values(data.groups).flat();
  const dropped = items.filter((r) => r.candidate && r.excerpt === null);

  return (
    <>
      <ResumeBudgetSelector settings={data.settings} onSaved={onRefresh} />
      {!p ? (
        <p role="status">{data.reason}</p>
      ) : (
        <>
          <p>
            如果{data.persona}现在调取前情，会带上什么？这里只展示你可见的部分。预览不会调用模型、记录略读或消耗阅读额度。
          </p>
          <div className="rr-index-meter">
            <div className="rr-meter-head">
              <strong>前情约 {p.size.toLocaleString()} / {p.budget.toLocaleString()} 字符</strong>
              <span className={`rr-status-badge ${statusTone(p.overall_status)}`}>{p.overall_status}</span>
            </div>
            <meter min={0} max={p.budget} value={Math.min(p.size, p.budget)} aria-label="前情预算使用量" />
            <p>
              配置档位 {p.configured_budget.toLocaleString()} 字符。
              {p.capped_by_model_window
                ? `当前模型窗口（${p.model_max_input_tokens?.toLocaleString() ?? "未知"} tokens）自动收紧至 ${p.budget.toLocaleString()} 字符。`
                : ""}
              {p.trimmed ? "已按渐进规则裁剪。" : "完整容纳，未触发裁剪。"}
            </p>
            <p className="rr-tool-size-note">
              完整工具返回预计约 {p.tool_size.toLocaleString()} 字符（另含边界与进度信息，与续读前情预算分开计量）。
            </p>
            {p.has_hidden_in_budget && (
              <p className="rr-hidden-budget-note">部分对方私密或超前内容已计入预算占用，此处不展示原文。</p>
            )}
          </div>

          <section className="rr-cat-stats" aria-label="分类取材统计">
            <h4>分类取材情况</h4>
            <div className="rr-cat-grid">
              {p.categories.map((cat) => (
                <div className="rr-cat-row" key={cat.key}>
                  <span className="rr-cat-label">{cat.label}</span>
                  <span className="rr-cat-count">{formatCategoryDetail(cat)}</span>
                  <span className={`rr-status-badge ${statusTone(cat.status)}`}>{cat.status}</span>
                </div>
              ))}
            </div>
          </section>

          <h4>上次停下的地方</h4>
          <p>{p.chapter === null ? "伙伴还没有保存阅读位置" : `伙伴读到第 ${p.chapter + 1} 章`}</p>
          <p>本轮已打开 {p.opened} 章 · {p.ahead ? "允许超前阅读" : "按已打开章节阅读"}</p>
          {p.bookmarks.map((text, i) => <blockquote key={i}>书签 · {text}</blockquote>)}
          {p.pending.map((text, i) => <blockquote key={i}>待回复 · {text}</blockquote>)}
          {MEMORY_SHELVES.map(([key, name]) => {
            const rows = data.groups[key].filter((r) => r.excerpt !== null);
            return rows.length > 0 && (
              <section key={key}>
                <h4>{name} · {rows.length}</h4>
                {rows.map((r) => <div key={r.id}><p>{r.title}</p><blockquote>{r.excerpt}</blockquote></div>)}
              </section>
            );
          })}
          {p.fallback.length > 0 && (
            <section>
              <h4>摘要不足，补入附近原文</h4>
              {p.fallback.map((text, i) => <blockquote key={i}>{text}</blockquote>)}
            </section>
          )}
          {!p.fallback.length && !items.some((r) => r.excerpt !== null) && (
            <p>这次没有可展示的摘要、手记或原文。</p>
          )}
          {dropped.length > 0 && (
            <details className="rr-index-section">
              <summary>因预算未带入<small>{dropped.length} 条</small></summary>
              {dropped.map((r) => <p key={r.id}>{r.title}</p>)}
            </details>
          )}
        </>
      )}
    </>
  );
}
