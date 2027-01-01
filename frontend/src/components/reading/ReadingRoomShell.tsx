import { useCallback, useEffect, useState } from "react";
import { listReadingBooks, type ReadingHighlight } from "../../api/reading";
import { openReadingNotification } from "../../api/readingCoread";
import { errorMessage } from "../../format";
import { useTheme } from "../../ui/useTheme";
import BookshopView from "./BookshopView";
import BookReaderView from "./BookReaderView";
import ExcerptNotebookView from "./ExcerptNotebookView";
import InvitationLedgerView from "./InvitationLedgerView";
import MemorialOverviewView from "./MemorialOverviewView";
import ReadingAutonomyPanel from "./ReadingAutonomyPanel";
import ReadingShelfView from "./ReadingShelfView";
import type { ReaderDrawerKind } from "./ReaderDrawers";
import "./ReadingRoom.css";

type Mode = "shelf" | "reader" | "excerpts" | "autonomy" | "invitations" | "memorial" | "bookshop";

export default function ReadingRoomShell({
  personaId,
  initialSpaceId,
  initialBookId,
  initialPara,
  initialHighlightId,
  initialBookmarkId,
  initialJournalId,
  initialNoticeId,
  initialView,
  initialInvitationId,
  onBack,
}: {
  personaId?: string;
  initialSpaceId?: string;
  initialBookId?: string;
  initialPara?: number;
  initialHighlightId?: string;
  initialBookmarkId?: string;
  initialJournalId?: string;
  initialNoticeId?: string;
  initialView?: "shelf" | "excerpts" | "autonomy" | "invitations" | "memorial" | "bookshop";
  initialInvitationId?: string;
  onBack: () => void;
}) {
  const [theme] = useTheme();
  const [mode, setMode] = useState<Mode>(initialView === "memorial" ? "memorial" : (initialSpaceId ? "reader" : (initialView || (initialInvitationId ? "invitations" : "shelf"))));
  const [spaceId, setSpaceId] = useState<string | null>(initialSpaceId ?? null);
  const [bookId, setBookId] = useState<string | undefined>(initialBookId);
  const [targetPara, setTargetPara] = useState<number | undefined>(initialPara);
  const [targetHl, setTargetHl] = useState<string | undefined>(initialHighlightId);
  const [targetJournalId, setTargetJournalId] = useState<string | undefined>(initialJournalId);
  const [initialDrawer, setInitialDrawer] = useState<ReaderDrawerKind>(initialJournalId ? "memory" : null);
  const [error, setError] = useState<string | null>(null);
  const [noticeBanner, setNoticeBanner] = useState<string | null>(null);

  useEffect(() => {
    if (initialNoticeId) {
      openReadingNotification(initialNoticeId)
        .then((res) => {
          if (!res.valid) {
            setNoticeBanner(res.message || "该通知已失效，预览已隐藏。");
            setMode("shelf");
            return;
          }
          if (res.space_id) {
            setSpaceId(res.space_id);
            setBookId(res.book_id);
            setTargetPara(res.para_index ?? initialPara);
            setTargetHl(res.highlight_id ?? initialHighlightId);
            setInitialDrawer(res.highlight_id ? "highlights" : (res.bookmark_id ? "bookmarks" : null));
            setMode("reader");
          }
        })
        .catch((e) => setError(errorMessage(e)));
      return;
    }
    if (initialJournalId && initialSpaceId) {
      setTargetJournalId(initialJournalId);
      setInitialDrawer("memory");
    } else if (initialBookmarkId && initialSpaceId) {
      setTargetJournalId(undefined);
      setInitialDrawer("bookmarks");
    }
    if (initialView === "bookshop") { setMode("bookshop"); return; }
    if (initialView === "memorial") { setMode("memorial"); return; }
    if (initialView === "invitations" || initialInvitationId) { setMode("invitations"); return; }
    if (initialSpaceId) {
      setSpaceId(initialSpaceId);
      setBookId(initialBookId);
      setTargetPara(initialPara);
      setTargetHl(initialHighlightId);
      setMode("reader");
      return;
    }
    if (initialBookId && !initialSpaceId) {
      listReadingBooks({ scope: "all" })
        .then((res) => {
          const found = res.books.find((b) => b.id === initialBookId);
          const sp = found?.spaces[0]?.id;
          if (sp) {
            setSpaceId(sp);
            setBookId(initialBookId);
            setMode("reader");
          }
        })
        .catch((e) => setError(errorMessage(e)));
    }
  }, [initialSpaceId, initialBookId, initialPara, initialHighlightId, initialBookmarkId, initialNoticeId, initialView, initialInvitationId]);

  const syncHash = useCallback((nextSpace?: string, nextBook?: string) => {
    const sp = new URLSearchParams();
    if (personaId) sp.set("persona", personaId);
    if (nextSpace) sp.set("space", nextSpace);
    if (nextBook) sp.set("book", nextBook);
    const qs = sp.toString();
    window.history.replaceState(null, "", `#/reading${qs ? `?${qs}` : ""}`);
  }, [personaId]);

  const openSpace = useCallback((nextSpaceId: string, nextBookId: string, opts?: { openDrawer?: "highlights"; para?: number; highlightId?: string }) => {
    setError(null);
    setSpaceId(nextSpaceId);
    setBookId(nextBookId);
    setTargetPara(opts?.para);
    setTargetHl(opts?.highlightId);
    setTargetJournalId(undefined);
    setInitialDrawer(opts?.openDrawer ?? null);
    setMode("reader");
    syncHash(nextSpaceId, nextBookId);
  }, [syncHash]);

  const openSection = (section: Exclude<Mode, "reader" | "shelf">) => {
    const params = new URLSearchParams({ view: section });
    if (personaId) params.set("persona", personaId);
    window.history.replaceState(null, "", `#/reading?${params}`);
    setMode(section);
  };

  const backToShelf = useCallback(() => {
    setMode("shelf");
    setSpaceId(null);
    setInitialDrawer(null);
    syncHash(undefined, undefined);
  }, [syncHash]);

  const jumpFromExcerpt = useCallback((item: ReadingHighlight) => {
    openSpace(item.space_id, item.book_id, { para: item.start_para_index, highlightId: item.id });
  }, [openSpace]);

  return (
    <main className={`rr-root${theme === "dark" ? " is-dark" : ""}`} aria-label="列车读书室">
      {mode !== "reader" && (
        <header className="rr-topbar">
          <button type="button" className="rr-btn is-icon" onClick={onBack} aria-label="返回">←</button>
          <div className="rr-topbar-title">
            <h1>列车读书室</h1>
            <small>{mode === "bookshop" ? "沿途书店" : mode === "excerpts" ? "摘抄本" : mode === "autonomy" ? "自主阅读与额度" : mode === "invitations" ? "共读邀请簿" : mode === "memorial" ? "我们读过的书" : "静读与共读车厢"}</small>
          </div>
          <button type="button" className={`rr-btn${mode === "shelf" ? " is-active" : ""}`} onClick={backToShelf}>书架</button>
          <button type="button" className={`rr-btn${mode === "bookshop" ? " is-active" : ""}`} onClick={() => openSection("bookshop")}>沿途书店</button>
          <button type="button" className={`rr-btn${mode === "excerpts" ? " is-active" : ""}`} onClick={() => openSection("excerpts")}>摘抄本</button>
          <button type="button" className={`rr-btn${mode === "invitations" ? " is-active" : ""}`} onClick={() => openSection("invitations")}>共读邀请簿</button>
          <button type="button" className={`rr-btn${mode === "memorial" ? " is-active" : ""}`} onClick={() => openSection("memorial")}>我们读过的书</button>
          <button type="button" className={`rr-btn${mode === "autonomy" ? " is-active" : ""}`} onClick={() => openSection("autonomy")}>自主阅读与额度</button>
        </header>
      )}

      {noticeBanner && (
        <div className="rr-banner" role="alert"><span>{noticeBanner}</span><button type="button" className="rr-btn" onClick={() => setNoticeBanner(null)}>知道了</button></div>
      )}
      {error && (
        <div className="rr-banner is-error" role="alert">
          <span>{error}</span>
          <button type="button" className="rr-btn" onClick={() => setError(null)}>关闭</button>
        </div>
      )}

      {mode === "bookshop" && (
        <BookshopView
          personaId={personaId}
          onPersonaChange={(id) => window.location.replace(`#/reading?${new URLSearchParams({ view: "bookshop", persona: id })}`)}
          onOpen={openSpace}
        />
      )}
      {mode === "shelf" && (
        <ReadingShelfView
          personaId={personaId}
          onOpenSpace={openSpace}
          onOpenExcerpts={() => openSection("excerpts")}
          onError={setError}
        />
      )}
      {mode === "excerpts" && (
        <ExcerptNotebookView onJump={jumpFromExcerpt} onError={setError} />
      )}
      {mode === "autonomy" && (
        <ReadingAutonomyPanel initialPersonaId={personaId} onError={setError} />
      )}
      {mode === "invitations" && (
        <InvitationLedgerView initialPersonaId={personaId} initialInvitationId={initialInvitationId} onOpenSpace={openSpace} onError={setError} />
      )}
      {mode === "memorial" && (
        <MemorialOverviewView initialPersonaId={personaId} initialSpaceId={spaceId || undefined} onOpenSpace={openSpace} onOpenInvitations={(pid, invId) => { const sp = new URLSearchParams({ persona: pid, view: "invitations" }); if (invId) sp.set("invitation", invId); window.location.hash = `/reading?${sp.toString()}`; }} onError={setError} />
      )}
      {mode === "reader" && spaceId && (
        <BookReaderView
          spaceId={spaceId}
          bookId={bookId}
          appTheme={theme}
          initialPara={targetPara}
          initialHighlightId={targetHl}
          initialJournalId={targetJournalId}
          initialDrawer={initialDrawer}
          onBackToShelf={backToShelf}
          onError={setError}
        />
      )}
    </main>
  );
}
