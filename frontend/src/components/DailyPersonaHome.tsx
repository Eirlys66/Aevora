import { FormEvent, useEffect, useState } from "react";
import * as api from "../api";
import type { DailyPersona } from "../api";

type Props = {
  onOpenPersona: (personaId: string) => void;
  onError: (message: string | null) => void;
};

export default function DailyPersonaHome({ onOpenPersona, onError }: Props) {
  const [personas, setPersonas] = useState<DailyPersona[]>([]);
  const [label, setLabel] = useState("");
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    let current = true;
    api.listDailyPersonas()
      .then((items) => { if (current) setPersonas(items); })
      .catch((error) => {
        if (current) onError(error instanceof Error ? error.message : "读取人格列表失败");
      })
      .finally(() => { if (current) setLoading(false); });
    return () => { current = false; };
  }, [onError]);

  async function createPersona(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const name = label.trim();
    if (!name || saving) return;
    setSaving(true);
    onError(null);
    try {
      const created = await api.createDailyPersona({ label: name });
      setPersonas((items) => [created, ...items]);
      setLabel("");
      onOpenPersona(created.id);
    } catch (error) {
      onError(error instanceof Error ? error.message : "创建人格失败");
    } finally {
      setSaving(false);
    }
  }

  return (
    <main className="daily-persona-home">
      <header className="daily-persona-home-head">
        <div>
          <div className="daily-eyebrow">DAILY</div>
          <h1>选择人格</h1>
          <p>每个人格都有独立的会话、世界书和记忆入口。</p>
        </div>
      </header>

      {loading ? <p className="daily-muted">正在读取人格…</p> : personas.length ? (
        <section className="daily-persona-grid" aria-label="人格入口">
          {personas.map((persona) => (
            <button className="daily-persona-card" key={persona.id} onClick={() => onOpenPersona(persona.id)}>
              <span className="daily-persona-card-mark">✦</span>
              <strong>{persona.label}</strong>
              <span className="daily-muted">打开独立日常入口</span>
            </button>
          ))}
        </section>
      ) : (
        <section className="daily-persona-empty">
          <span className="daily-persona-card-mark">✦</span>
          <h2>还没有人格入口</h2>
          <p>创建人格后，它会出现在这里。以后可以从不同入口分别进入。</p>
        </section>
      )}

      <form className="daily-persona-create" onSubmit={(event) => void createPersona(event)}>
        <label htmlFor="daily-persona-name">新增人格入口</label>
        <div>
          <input
            id="daily-persona-name"
            value={label}
            maxLength={120}
            placeholder="输入人格名称"
            onChange={(event) => setLabel(event.target.value)}
          />
          <button className="daily-primary" disabled={saving || !label.trim()}>
            {saving ? "创建中…" : "创建人格"}
          </button>
        </div>
      </form>
    </main>
  );
}
