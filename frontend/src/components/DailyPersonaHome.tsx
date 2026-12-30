import { useTheme } from "../ui/useTheme";
import { TrainArtwork, TrainEntryIcon } from "./TrainLandingArt";
import { FormEvent, useEffect, useRef, useState } from "react";
import * as api from "../api";
import type { DailyHomeCard } from "../api";
import { DAILY_CARDS, DailyHomeShell, HomeArrow, HomeLoadState, useDailyHomeData } from "./DailyHomeShared";

export default function DailyPersonaHome({ onOpenPersona }: { onOpenPersona: (personaId: string) => void }) {
  const data = useDailyHomeData();
  const [theme] = useTheme();
  const [selected, setSelected] = useState<DailyHomeCard | null>(null);
  const [construction, setConstruction] = useState(false);
  const [label, setLabel] = useState("");
  const [description, setDescription] = useState("");
  const [existingId, setExistingId] = useState("");
  const [mode, setMode] = useState<"create" | "bind">("create");
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const dialog = useRef<HTMLDialogElement>(null);
  const pending = useRef(false);
  const mounted = useRef(true);
  const card = DAILY_CARDS.find((item) => item.key === selected);
  const available = data.personas.filter((p) => !Object.values(data.bindings).includes(p.id));
  useEffect(() => { mounted.current = true; return () => { mounted.current = false; }; }, []);
  useEffect(() => {
    if (selected || construction) { if (!dialog.current?.open) dialog.current?.showModal(); }
    else dialog.current?.close();
  }, [selected, construction]);

  function close() { if (!pending.current) { setSelected(null); setConstruction(false); } }
  function open(key: DailyHomeCard) {
    const id = data.bindings[key];
    if (id) { onOpenPersona(id); return; }
    setLabel(DAILY_CARDS.find((item) => item.key === key)!.name);
    setDescription(""); setExistingId(""); setMode("create"); setError(null); setSelected(key);
  }
  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!selected || pending.current || (mode === "create" ? !label.trim() : !existingId)) return;
    pending.current = true; setSaving(true); setError(null);
    try {
      let id = existingId;
      if (mode === "create") id = (await api.createDailyPersona({ label: label.trim(), ai_persona: description.trim(), home_card: selected })).id;
      else await api.bindDailyHomeCard(selected, existingId);
      if (mounted.current) { setSelected(null); onOpenPersona(id); }
    } catch (err) {
      if (mounted.current) { setError(err instanceof Error ? err.message : "保存失败，请重试"); void data.reload(); }
    } finally { pending.current = false; if (mounted.current) setSaving(false); }
  }

  function entryLabel(key: typeof DAILY_CARDS[number]["key"], unbound: string) {
    const id = data.bindings[key];
    if (!id) return unbound;
    return data.personas.find(p => p.id === id)?.activity_enabled === false ? "已暂停 · 查看记录" : "进入对话";
  }

  return <DailyHomeShell paused={!!selected || construction}>
    <div className="daily-home-greeting daily-home-enter"><h2>今天也欢迎回来</h2><p>和谁聊聊天吧</p></div>
    <HomeLoadState {...data} />
    <section className="daily-home-cards" aria-label="人格入口" aria-busy={data.loading}>
      {DAILY_CARDS.map((item, index) => <div className="daily-home-card-wrap daily-home-enter" style={{ animationDelay: `${100 + index * 120}ms` }} key={item.key}>
        <button className={`daily-home-card daily-home-card-${item.key}`} disabled={data.loading || !!data.error} onClick={() => open(item.key)} aria-label={`${item.name} ${item.english}，${entryLabel(item.key, "创建或绑定人格")}`}>
          <TrainArtwork name={`${item.key}-carriage`} theme={theme} className="daily-train-scene" priority={index === 0} />
          <span className="daily-home-card-copy">
            <img className="daily-home-emblem" src={`/daily-home/${item.emblem}`} alt="" />
            <span className="daily-home-card-name"><span>{item.name}</span><span lang="en">{item.english}</span></span>
            <span className="daily-home-card-line" aria-hidden="true" /><span className="daily-home-card-motif">{item.motif}</span>
            <span className="daily-home-card-action">{entryLabel(item.key, "初次相遇")}<HomeArrow /></span>
          </span>
        </button>
      </div>)}
    </section>
    <section className="daily-home-functions daily-home-enter" style={{ animationDelay: "340ms" }} aria-labelledby="daily-functions-title">
      <h2 id="daily-functions-title"><span />日常小功能<span /></h2>
      <div className="daily-home-function-grid">
        <a className="daily-home-function" href="#/daily/album"><TrainEntryIcon name="album" /><span>相册</span></a>
        {[1, 2].map((n) => <button key={n} className="daily-home-function" aria-label={`预留功能 ${n}，施工中`} onClick={() => setConstruction(true)}><TrainEntryIcon name="reserved" /><span>预留</span><small className="train-unavailable">施工中</small></button>)}
      </div>
    </section>
    {!data.loading && !data.error && available.length > 0 && <details className="daily-home-existing"><summary>已有的人格</summary><div>{available.map((p) => <button key={p.id} onClick={() => onOpenPersona(p.id)}>{p.label}<HomeArrow /></button>)}</div></details>}
    <dialog ref={dialog} className="daily-home-dialog" aria-labelledby="daily-home-dialog-title" onCancel={(e) => { e.preventDefault(); close(); }} onClose={() => { if (!pending.current) { setSelected(null); setConstruction(false); } }} onClick={(e) => { if (e.target === e.currentTarget) close(); }}>
      <div className="daily-home-dialog-inner">
        <button className="daily-home-dialog-close" onClick={close} disabled={saving} aria-label="关闭">×</button>
        {construction ? <><span className="daily-home-dialog-star" aria-hidden="true">✧</span><h2 id="daily-home-dialog-title">施工中</h2><p>这里还在慢慢准备，敬请期待。</p><button className="daily-home-primary" onClick={close} autoFocus>知道了</button></> : card && <>
          <p className="daily-home-dialog-kicker">{card.english} · {card.name}</p><h2 id="daily-home-dialog-title">初次相遇</h2><p>创建一次人格，以后就可以从这张卡片进入对话。</p>
          {available.length > 0 && <div className="daily-home-choice"><button type="button" aria-pressed={mode === "create"} disabled={saving} onClick={() => setMode("create")}>创建人格</button><button type="button" aria-pressed={mode === "bind"} disabled={saving} onClick={() => setMode("bind")}>绑定已有</button></div>}
          <form onSubmit={(e) => void submit(e)}>
            {mode === "create" ? <><label htmlFor="daily-home-label">人格名称</label><input id="daily-home-label" maxLength={120} value={label} onChange={(e) => setLabel(e.target.value)} disabled={saving} required autoFocus /><label htmlFor="daily-home-description">人格设定 <small>可稍后在世界书中完善</small></label><textarea id="daily-home-description" maxLength={12000} rows={4} value={description} onChange={(e) => setDescription(e.target.value)} disabled={saving} placeholder="写下他的性格、说话方式，或你们的相处约定…" /></> : <><label htmlFor="daily-home-existing-persona">选择要绑定的人格</label><select id="daily-home-existing-persona" value={existingId} onChange={(e) => setExistingId(e.target.value)} disabled={saving} required><option value="">请选择</option>{available.map((p) => <option key={p.id} value={p.id}>{p.label}</option>)}</select></>}
            {error && <p className="daily-home-form-error" role="alert">{error}</p>}
            <button className="daily-home-primary" disabled={saving || (mode === "create" ? !label.trim() : !existingId)}>{saving ? "正在保存…" : mode === "create" ? "创建并进入对话" : "绑定并进入对话"}</button>
          </form>
        </>}
      </div>
    </dialog>
  </DailyHomeShell>;
}
