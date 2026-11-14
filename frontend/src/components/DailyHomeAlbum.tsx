import { useEffect, useState } from "react";
import * as api from "../api";
import type { DailyConversation, DailyHomeCard } from "../api";
import AlbumPanel from "./AlbumPanel";
import { DAILY_CARDS, DailyHomeShell, HomeLoadState, useDailyHomeData } from "./DailyHomeShared";

function PersonaAlbum({ personaId, onJump }: { personaId: string; onJump: (conversationId: string, messageId: string) => void }) {
  const [conversations, setConversations] = useState<DailyConversation[]>([]);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    let current = true;
    api.listDailyConversations(personaId).then((items) => { if (current) setConversations(items); }).catch((err) => { if (current) setError(err instanceof Error ? err.message : "读取会话失败"); });
    return () => { current = false; };
  }, [personaId]);
  return <>{error && <p className="daily-home-form-error" role="alert">{error}</p>}<AlbumPanel personaId={personaId} conversations={conversations} onError={setError} onJumpToMessage={onJump} /></>;
}

export default function DailyHomeAlbum({ onOpenMessage }: { onOpenMessage: (personaId: string, conversationId: string, messageId: string) => void }) {
  const data = useDailyHomeData();
  const [selected, setSelected] = useState<DailyHomeCard>("soren");
  const personaId = data.bindings[selected];
  return <DailyHomeShell album>
    <p className="daily-home-album-intro">把相处的片刻，慢慢珍藏。</p><HomeLoadState {...data} />
    <div className="daily-home-album-tabs" role="tablist" aria-label="选择人格相册">
      {DAILY_CARDS.map((card, i) => <button key={card.key} id={`album-tab-${card.key}`} role="tab" aria-selected={selected === card.key} aria-controls="daily-home-album-panel" tabIndex={selected === card.key ? 0 : -1} onClick={() => setSelected(card.key)} onKeyDown={(e) => {
        if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(e.key)) return;
        e.preventDefault(); const next = e.key === "Home" ? DAILY_CARDS[0] : e.key === "End" ? DAILY_CARDS[1] : DAILY_CARDS[1 - i];
        setSelected(next.key); document.getElementById(`album-tab-${next.key}`)?.focus();
      }}><img src={`/daily-home/${card.key}-character.webp`} alt="" /><span>{card.name}<small lang="en">{card.english}</small></span></button>)}
    </div>
    <section id="daily-home-album-panel" role="tabpanel" aria-labelledby={`album-tab-${selected}`} className="daily-home-album-panel">
      {!data.loading && !data.error && (personaId ? <PersonaAlbum key={personaId} personaId={personaId} onJump={(conversationId, messageId) => onOpenMessage(personaId, conversationId, messageId)} /> : <div className="daily-home-album-empty"><span aria-hidden="true">✧</span><h2>相遇，从这里开始</h2><p>先在日常区创建或绑定{DAILY_CARDS.find((c) => c.key === selected)!.name}的人格，再收藏你们的照片。</p><a href="#/daily">返回日常区</a></div>)}
    </section>
  </DailyHomeShell>;
}
