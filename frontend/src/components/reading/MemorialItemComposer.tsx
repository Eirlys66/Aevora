import { useEffect, useRef, useState } from "react";
import {
  addReadingMemorialItem,
  listReadingMemorialSources,
  type MemorialItemKind,
  type ReadingMemorialSourceOption,
  type ReadingMemorialSourcesResponse,
} from "../../api/readingMemorial";
import { errorMessage } from "../../format";

export const KIND_LABELS: Record<MemorialItemKind, string> = {
  favorite_quote: "各自收藏",
  favorite_character: "喜欢的人物",
  first_divergence: "第一次分歧",
  book_review: "书评",
  one_liner: "写给彼此的话",
};

const EMPTY_SOURCES: ReadingMemorialSourcesResponse = { highlights: [], annotations: [], journals: [] };

export default function MemorialItemComposer({
  spaceId,
  includeHidden,
  onToggleIncludeHidden,
  onAdded,
  onError,
}: {
  spaceId: string;
  includeHidden: boolean;
  onToggleIncludeHidden: (next: boolean) => void;
  onAdded: () => Promise<void>;
  onError: (msg: string | null) => void;
}) {
  const [kind, setKind] = useState<MemorialItemKind>("one_liner");
  const [title, setTitle] = useState("");
  const [body, setBody] = useState("");
  const [selectedSourceKey, setSelectedSourceKey] = useState("");
  const [sources, setSources] = useState<ReadingMemorialSourcesResponse>(EMPTY_SOURCES);
  const [busy, setBusy] = useState(false);

  const spaceIdRef = useRef(spaceId);
  const sourceSeqRef = useRef(0);
  spaceIdRef.current = spaceId;

  useEffect(() => {
    setKind("one_liner");
    setTitle("");
    setBody("");
    setSelectedSourceKey("");
    setSources(EMPTY_SOURCES);
    const seq = ++sourceSeqRef.current;
    listReadingMemorialSources(spaceId)
      .then((res) => {
        if (seq === sourceSeqRef.current && spaceIdRef.current === spaceId) setSources(res);
      })
      .catch(() => {
        if (seq === sourceSeqRef.current && spaceIdRef.current === spaceId) setSources(EMPTY_SOURCES);
      });
  }, [spaceId]);

  const allSourceOptions: ReadingMemorialSourceOption[] = [
    ...sources.highlights,
    ...sources.annotations,
    ...sources.journals,
  ];
  const pickedSource = selectedSourceKey
    ? allSourceOptions.find((o) => `${o.source_kind}:${o.source_id}` === selectedSourceKey) || null
    : null;

  async function handleAdd() {
    if (!body.trim()) return;
    const reqSpaceId = spaceId;
    setBusy(true);
    try {
      await addReadingMemorialItem(reqSpaceId, {
        kind,
        title: title.trim(),
        body: body.trim(),
        author_kind: "user",
        source_kind: pickedSource?.source_kind || "",
        source_id: pickedSource?.source_id || null,
        anchor_para_index: pickedSource?.anchor_para_index ?? null,
      });
      if (spaceIdRef.current === reqSpaceId) {
        setTitle("");
        setBody("");
        setSelectedSourceKey("");
        await onAdded();
      }
    } catch (e) {
      if (spaceIdRef.current === reqSpaceId) onError(errorMessage(e));
    } finally {
      if (spaceIdRef.current === reqSpaceId) setBusy(false);
    }
  }

  return (
    <section className="rr-panel-card" style={{ padding: 12 }}>
      <h4 style={{ margin: 0, fontSize: 13 }}>记下一条纪念（绝不自动推断对方喜好）</h4>
      <div className="rr-row" style={{ flexWrap: "wrap", gap: 8 }}>
        <select className="rr-select" aria-label="纪念条目类型" value={kind} onChange={(e) => setKind(e.target.value as MemorialItemKind)}>
          {(Object.keys(KIND_LABELS) as MemorialItemKind[]).map((k) => (
            <option key={k} value={k}>{KIND_LABELS[k]}</option>
          ))}
        </select>
        <input className="rr-input" style={{ flex: 1, minWidth: 140 }} value={title} onChange={(e) => setTitle(e.target.value)} placeholder="标题（可选）" />
      </div>
      <select className="rr-select" aria-label="关联来源" value={selectedSourceKey} onChange={(e) => setSelectedSourceKey(e.target.value)}>
        <option value="">自由填写（不关联来源）</option>
        {sources.highlights.length > 0 && (
          <optgroup label="划线">
            {sources.highlights.map((s) => (
              <option key={s.source_id} value={`${s.source_kind}:${s.source_id}`}>{s.label}</option>
            ))}
          </optgroup>
        )}
        {sources.annotations.length > 0 && (
          <optgroup label="批注">
            {sources.annotations.map((s) => (
              <option key={s.source_id} value={`${s.source_kind}:${s.source_id}`}>{s.label}</option>
            ))}
          </optgroup>
        )}
        {sources.journals.length > 0 && (
          <optgroup label="手记">
            {sources.journals.map((s) => (
              <option key={s.source_id} value={`${s.source_kind}:${s.source_id}`}>{s.label}</option>
            ))}
          </optgroup>
        )}
      </select>
      <textarea className="rr-input" rows={2} value={body} onChange={(e) => setBody(e.target.value)} placeholder="写下你们明确说过或选定的内容…" />
      <div className="rr-row" style={{ justifyContent: "space-between", flexWrap: "wrap" }}>
        <label style={{ display: "inline-flex", flexDirection: "row", alignItems: "center", gap: 6, fontSize: 12, whiteSpace: "nowrap" }}>
          <input type="checkbox" checked={includeHidden} onChange={(e) => onToggleIncludeHidden(e.target.checked)} />
          显示已隐藏条目
        </label>
        <button type="button" className="rr-btn is-primary" disabled={busy || !body.trim()} onClick={() => void handleAdd()}>添加条目</button>
      </div>
    </section>
  );
}
