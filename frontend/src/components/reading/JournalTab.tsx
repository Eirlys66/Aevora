import { useCallback, useEffect, useState } from "react";
import {
  createReadingJournal,
  deleteReadingJournal,
  generatePersonaJournal,
  listReadingJournals,
  type ReadingJournalItem,
} from "../../api/readingMemory";
import { errorMessage } from "../../format";

export default function JournalTab({
  spaceId,
  spaceKind,
  highlightJournalId,
  onError,
}: {
  spaceId: string;
  spaceKind?: string;
  highlightJournalId?: string;
  onError: (msg: string | null) => void;
}) {
  const [items, setItems] = useState<ReadingJournalItem[]>([]);
  const [title, setTitle] = useState("");
  const [body, setBody] = useState("");
  const [visibility, setVisibility] = useState<"space" | "private">("space");
  const [busy, setBusy] = useState(false);

  const load = useCallback(async () => {
    try {
      const res = await listReadingJournals(spaceId);
      setItems(res.items);
    } catch (e) {
      onError(errorMessage(e));
    }
  }, [spaceId, onError]);

  useEffect(() => {
    void load();
  }, [load]);

  useEffect(() => {
    if (!highlightJournalId || items.length === 0) return;
    const el = document.querySelector(`[data-journal-id="${highlightJournalId}"]`);
    if (el && typeof el.scrollIntoView === "function") {
      el.scrollIntoView({ behavior: "auto", block: "nearest" });
    }
  }, [highlightJournalId, items]);

  async function submitUserJournal() {
    if (!body.trim()) return;
    setBusy(true);
    try {
      await createReadingJournal(spaceId, { title: title.trim(), body: body.trim(), visibility });
      setTitle("");
      setBody("");
      await load();
    } catch (e) {
      onError(errorMessage(e));
    } finally {
      setBusy(false);
    }
  }

  async function triggerPersonaJournal() {
    setBusy(true);
    try {
      await generatePersonaJournal(spaceId, { visibility: "space" });
      await load();
    } catch (e) {
      onError(errorMessage(e));
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="rr-mem-stack">
      <section className="rr-mem-card rr-mem-stack">
        <strong>写一篇阅读手记</strong>
        <input placeholder="标题（可选）" value={title} onChange={(e) => setTitle(e.target.value)} />
        <textarea rows={3} placeholder="记录此刻的想法（与日常长期记忆完全隔离）" value={body} onChange={(e) => setBody(e.target.value)} />
        <div className="rr-mem-row">
          <select aria-label="手记可见范围" value={visibility} onChange={(e) => setVisibility(e.target.value as "space" | "private")}>
            <option value="space">共读可见</option>
            <option value="private">仅自己可见</option>
          </select>
          <button type="button" className="rr-btn is-primary" disabled={busy || !body.trim()} onClick={() => void submitUserJournal()}>
            保存手记
          </button>
        </div>
        {spaceKind === "coread" && (
          <button type="button" className="rr-btn" disabled={busy} onClick={() => void triggerPersonaJournal()}>
            让共读伙伴写手记
          </button>
        )}
      </section>

      <section className="rr-mem-stack">
        {items.length === 0 && <p className="rr-muted">还没有阅读手记。</p>}
        {items.map((j) => {
          const isTarget = Boolean(highlightJournalId && j.id === highlightJournalId);
          return (
          <article
            key={j.id}
            data-journal-id={j.id}
            className="rr-mem-card"
            style={isTarget ? { borderColor: "var(--rr-brass)", boxShadow: "inset 0 0 0 1px var(--rr-brass)" } : undefined}
          >
            <div className="rr-mem-row">
              <strong>{j.title || (j.author_kind === "persona" ? "伙伴手记" : "我的手记")}</strong>
              <span className="rr-chip">
                {isTarget ? "已定位 · " : ""}第{j.round_number}轮 · {j.visibility === "private" ? "私密" : "共读"}
              </span>
            </div>
            <p>{j.body}</p>
            <div className="rr-mem-row">
              <small className="rr-muted">{j.is_generated ? `模型生成 (${j.model_role || "main"})` : "手写"} · {j.created_at.slice(0, 10)}</small>
              <button type="button" className="rr-btn" disabled={busy} onClick={() => void deleteReadingJournal(j.id).then(load).catch((e) => onError(errorMessage(e)))}>
                删除
              </button>
            </div>
          </article>
          );
        })}
      </section>
    </div>
  );
}
