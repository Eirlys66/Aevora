import BookMemoryTab from "./BookMemoryTab";
import { useEffect, useState } from "react";
import JournalTab from "./JournalTab";
import RereadHistoryTab from "./RereadHistoryTab";
import ResumeSummaryTab from "./ResumeSummaryTab";

type MemoryTab = "resume" | "journal" | "reread" | "inspect";

export default function ReadingMemoryDrawer({
  spaceId,
  spaceKind,
  currentChapter,
  totalChapters,
  initialJournalId,
  onJumpChapter,
  onRereadStarted,
  onClose,
  onError,
}: {
  spaceId: string;
  spaceKind?: string;
  currentChapter: number;
  totalChapters: number;
  initialJournalId?: string;
  onJumpChapter: (chapterIndex: number, paraIndex?: number) => void;
  onRereadStarted?: () => void;
  onClose: () => void;
  onError: (msg: string | null) => void;
}) {
  const [tab, setTab] = useState<MemoryTab>(initialJournalId ? "journal" : "resume");

  useEffect(() => {
    if (initialJournalId) setTab("journal");
  }, [initialJournalId]);

  return (
    <aside className="rr-side-panel" role="dialog" aria-label="续读与记忆">
      <header className="rr-side-head">
        <h3>续读与记忆</h3>
        <button type="button" className="rr-btn is-icon" onClick={onClose} aria-label="收起侧栏">×</button>
      </header>
      <div className="rr-mem-tabs" role="tablist">
        <button type="button" role="tab" aria-selected={tab === "resume"} className={`rr-btn${tab === "resume" ? " is-active" : ""}`} onClick={() => setTab("resume")}>续读与摘要</button>
        <button type="button" role="tab" aria-selected={tab === "inspect"} className={`rr-btn${tab === "inspect" ? " is-active" : ""}`} onClick={() => setTab("inspect")}>书籍记忆</button>
        <button type="button" role="tab" aria-selected={tab === "journal"} className={`rr-btn${tab === "journal" ? " is-active" : ""}`} onClick={() => setTab("journal")}>阅读手记</button>
        <button type="button" role="tab" aria-selected={tab === "reread"} className={`rr-btn${tab === "reread" ? " is-active" : ""}`} onClick={() => setTab("reread")}>重读与岁月</button>
      </div>
      <div className="rr-side-body">
        {tab === "resume" && <ResumeSummaryTab spaceId={spaceId} currentChapter={currentChapter} totalChapters={totalChapters} onJumpChapter={onJumpChapter} onError={onError} />}
        {tab === "inspect" && <BookMemoryTab key={spaceId} spaceId={spaceId} />}
        {tab === "journal" && <JournalTab spaceId={spaceId} spaceKind={spaceKind} highlightJournalId={initialJournalId} onError={onError} />}
        {tab === "reread" && <RereadHistoryTab spaceId={spaceId} onJumpChapter={onJumpChapter} onRereadStarted={onRereadStarted} onError={onError} />}
      </div>
    </aside>
  );
}
