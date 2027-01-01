import { useCallback, useEffect, useState } from "react";
import { listDailyPersonas, type DailyPersona } from "../../api/personas";
import {
  getReadingDeletionImpact,
  getReadingHome,
  listReadingBooks,
  listReadingRecommendations,
  patchReadingSpace,
  reparseReadingBook,
  restoreReadingBook,
  trashReadingBook,
  type ReadingBook,
  type ReadingDeletionImpact,
  type ReadingHomeSummary,
  type ReadingRecommendation,
} from "../../api/reading";
import { errorMessage } from "../../format";
import { STATUS_LABELS } from "../../reading/themes";
import { ReadingCover } from "./AuthMedia";
import { getReadingDoor, type ReadingDoorState } from "../../api/readingCoread";
import BookImportDialog from "./BookImportDialog";
import DoorLockBar from "./DoorLockBar";

import ReadingRecommendationsSection from "./ReadingRecommendationsSection";
import ReadingShelfModals from "./ReadingShelfModals";
import SendInvitationModal from "./SendInvitationModal";

type ShelfScope = "all" | "mine" | "shared" | "persona" | "trash";

function pickSpaceId(book: ReadingBook, personaId?: string): string | null {
  if (personaId) {
    const found = book.spaces.find((s) => s.persona_id === personaId && s.status === "active");
    if (found) return found.id;
  }
  const solo = book.spaces.find((s) => s.space_kind === "solo");
  return solo?.id ?? book.spaces[0]?.id ?? null;
}

export default function ReadingShelfView({
  personaId,
  onOpenSpace,
  onOpenExcerpts,
  onError,
}: {
  personaId?: string;
  onOpenSpace: (spaceId: string, bookId: string, opts?: { openDrawer?: "highlights" }) => void;
  onOpenExcerpts: () => void;
  onError: (msg: string | null) => void;
}) {
  const [scope, setScope] = useState<ShelfScope>("all");
  const [statusFilter, setStatusFilter] = useState("");
  const [q, setQ] = useState("");
  const [categoryFilter, setCategoryFilter] = useState("");
  const [home, setHome] = useState<ReadingHomeSummary | null>(null);
  const [books, setBooks] = useState<ReadingBook[]>([]);
  const [recs, setRecs] = useState<ReadingRecommendation[]>([]);
  const [personas, setPersonas] = useState<DailyPersona[]>([]);
  const [importOpen, setImportOpen] = useState(false);
  const [inviteTarget, setInviteTarget] = useState<ReadingBook | null>(null);
  const [letterBook, setLetterBook] = useState<ReadingBook | null>(null);
  const [editTarget, setEditTarget] = useState<ReadingBook | null>(null);
  const [deleteImpact, setDeleteImpact] = useState<ReadingDeletionImpact | null>(null);
  const [loading, setLoading] = useState(true);
  const [door, setDoor] = useState<ReadingDoorState | null>(null);

  const loadAll = useCallback(async () => {
    setLoading(true);
    try {
      const [h, b, r, ps] = await Promise.all([
        getReadingHome(personaId),
        listReadingBooks({ scope, personaId, status: statusFilter || undefined, q: q.trim() || undefined, category: categoryFilter.trim() || undefined }),
        listReadingRecommendations(),
        listDailyPersonas().catch(() => [] as DailyPersona[]),
      ]);
      setHome(h);
      setBooks(b.books);
      setRecs(r.recommendations);
      setPersonas(ps);
      getReadingDoor().then((d) => setDoor(d.door)).catch(() => {});
    } catch (e) {
      onError(errorMessage(e));
    } finally {
      setLoading(false);
    }
  }, [scope, statusFilter, q, categoryFilter, personaId, onError]);

  useEffect(() => { void loadAll(); }, [loadAll]);

  function openEdit(book: ReadingBook) { setEditTarget(book); }

  const featured = home?.featured ?? null;
  const featuredSpaceId = featured ? (featured.active_space_id || pickSpaceId(featured, personaId)) : null;

  return (
    <div className="rr-scroll">
      <div className="rr-shelf-inner">
        <DoorLockBar door={door} onChange={setDoor} onError={onError} />
        {featured && featuredSpaceId && (
          <section className="rr-featured" aria-label="最近共读">
            <ReadingCover bookId={featured.id} hasCover={featured.has_cover} title={featured.title} />
            <div className="rr-featured-body">
              <div>
                <div className="rr-eyebrow">最近共读 / 阅读车厢</div>
                <h2>{featured.title}</h2>
                <div className="rr-meta-row">
                  <span>{featured.author || "佚名"}</span>
                  <span>{featured.version ? `${featured.version.chapter_count} 章 · ${featured.version.total_chars.toLocaleString()} 字` : ""}</span>
                  <span>等待书签：{featured.waiting_bookmarks_count ?? 0}</span>
                  <span>未读回复：{featured.unread_replies_count ?? 0}</span>
                </div>
              </div>
              <div className="rr-actions">
                <button type="button" className="rr-btn is-primary" onClick={() => onOpenSpace(featuredSpaceId, featured.id)}>继续阅读</button>
                <button type="button" className="rr-btn" onClick={() => onOpenSpace(featuredSpaceId, featured.id, { openDrawer: "highlights" })}>看看他的批注</button>
                <button type="button" className="rr-btn" onClick={onOpenExcerpts}>摘抄本 ({home?.counts.excerpts ?? 0})</button>
                <button type="button" className="rr-btn" onClick={() => setImportOpen(true)}>导入书籍</button>
              </div>
            </div>
          </section>
        )}

        {!featured && (
          <section className="rr-panel-card">
            <h3>欢迎来到列车读书室</h3>
            <p className="rr-muted" style={{ margin: 0 }}>这里还没有书。先导入一本 EPUB 或 TXT，安静开始第一页；想一起读时再邀请人格加入独立共读空间。</p>
            <div className="rr-actions">
              <button type="button" className="rr-btn is-primary" onClick={() => setImportOpen(true)}>导入第一本书</button>
              <button type="button" className="rr-btn" onClick={onOpenExcerpts}>摘抄本 ({home?.counts.excerpts ?? 0})</button>
            </div>
          </section>
        )}

        <div className="rr-filter-bar">
          <div className="rr-tabs" role="tablist" aria-label="书架分类">
            {([
              ["all", `全部 (${home?.counts.mine ?? 0})`],
              ["coread", `共读中 (${home?.counts.coread ?? 0})`],
              ["mine", "我的书"],
              ["persona", `他的书 (${home?.counts.persona ?? 0})`],
              ["trash", `回收站 (${home?.counts.trash ?? 0})`],
            ] as Array<[ShelfScope, string]>).map(([key, label]) => (
              <button key={key} type="button" role="tab" aria-selected={scope === key} className={`rr-tab${scope === key ? " is-active" : ""}`} onClick={() => setScope(key)}>
                {label}
              </button>
            ))}
          </div>
          <select className="rr-select" aria-label="阅读状态筛选" value={statusFilter} onChange={(e) => setStatusFilter(e.target.value)}>
            <option value="">全部状态</option>
            <option value="want_to_read">想读</option>
            <option value="reading">在读</option>
            <option value="paused">搁置</option>
            <option value="finished">已读完</option>
          </select>
          <input className="rr-input" style={{ flex: 1, minWidth: 140 }} value={q} onChange={(e) => setQ(e.target.value)} placeholder="搜索书名或作者…" />
          <input className="rr-input" style={{ width: 120 }} value={categoryFilter} onChange={(e) => setCategoryFilter(e.target.value)} placeholder="分类" />
        </div>

        {loading && <p className="rr-muted">正在整理书架…</p>}
        {!loading && books.length === 0 && (
          <div className="rr-panel-card"><p className="rr-muted" style={{ margin: 0 }}>当前筛选下没有书籍。</p></div>
        )}

        <div className="rr-grid">
          {books.map((book) => {
            const spId = pickSpaceId(book, personaId);
            const coreadSpaces = book.spaces.filter((s) => s.space_kind === "coread" && s.status === "active");
            return (
              <article key={book.id} className="rr-book-card">
                <div className="rr-book-top">
                  <ReadingCover bookId={book.id} hasCover={book.has_cover} title={book.title} />
                  <div className="rr-book-info">
                    <h3 title={book.title}>{book.title}</h3>
                    <small>{book.author || "佚名"} · {book.format.toUpperCase()}</small>
                    <div className="rr-badges">
                      <span className="rr-badge">{STATUS_LABELS[book.owner_status] ?? book.owner_status}</span>
                      {book.import_status === "failed" && <span className="rr-badge is-danger">解析失败</span>}
                      {coreadSpaces.length > 0 ? (
                        coreadSpaces.map((cs) => (
                          <span key={cs.id} className="rr-badge is-brass">共读·{cs.persona_label || "人格"}</span>
                        ))
                      ) : (
                        <span className="rr-badge">{book.arrival ? book.arrival.persona_label + "的书" : "仅自己可见"}</span>
                      )}
                      {book.tags.slice(0, 2).map((t) => <span key={t} className="rr-badge">#{t}</span>)}
                    </div>
                  </div>
                </div>
                {book.arrival && (
                  <details className="rr-muted" style={{ overflowWrap: "anywhere" }}>
                    <summary>来源 · {[book.arrival.source === "local" ? "你从本地带回" : `${book.arrival.persona_label}从${book.arrival.source_name || (book.arrival.source === "en_wikisource" ? "英文维基文库" : book.arrival.source === "thoth_oa" ? "Thoth 开放专著" : "中文维基文库")}带回`, book.arrival.edition].filter(Boolean).join(" · ")}</summary>
                    {book.description && <p style={{ whiteSpace: "pre-line" }}>{book.description}</p>}
                  </details>
                )}
                {book.import_status === "failed" && book.import_error && (
                  <p className="rr-muted" style={{ color: "var(--rr-danger)", margin: 0 }}>{book.import_error}</p>
                )}
                <div className="rr-actions">
                  {scope !== "trash" && book.import_status === "ready" && spId && (
                    <button type="button" className="rr-btn is-primary" onClick={() => onOpenSpace(spId, book.id)}>阅读</button>
                  )}
                  {scope !== "trash" && book.import_status === "failed" && (
                    <button type="button" className="rr-btn" onClick={() => void reparseReadingBook(book.id).then(loadAll).catch((e) => onError(errorMessage(e)))}>重试解析</button>
                  )}
                  {scope !== "trash" && (
                    <>
                      <button type="button" className="rr-btn" onClick={() => openEdit(book)}>信息</button>
                      <button type="button" className="rr-btn" onClick={() => setLetterBook(book)}>邀请共读</button>
                      <button type="button" className="rr-btn" onClick={() => setInviteTarget(book)}>共读空间设置</button>
                      <button type="button" className="rr-btn" onClick={() => void trashReadingBook(book.id).then(loadAll).catch((e) => onError(errorMessage(e)))}>移入回收站</button>
                    </>
                  )}
                  {scope === "trash" && (
                    <>
                      <button type="button" className="rr-btn is-primary" onClick={() => void restoreReadingBook(book.id).then(loadAll).catch((e) => onError(errorMessage(e)))}>恢复</button>
                      <button type="button" className="rr-btn is-danger" onClick={() => void getReadingDeletionImpact(book.id).then(setDeleteImpact).catch((e) => onError(errorMessage(e)))}>永久删除</button>
                    </>
                  )}
                </div>
                {scope !== "trash" && coreadSpaces.length > 0 && (
                  <div className="rr-muted" style={{ fontSize: 11 }}>
                    {coreadSpaces.map((cs) => (
                      <div key={cs.id} className="rr-row" style={{ justifyContent: "space-between", marginTop: 4 }}>
                        <span>{cs.persona_label || "人格"} · 独立空间</span>
                        <button type="button" className="rr-btn" style={{ padding: "2px 8px", fontSize: 11 }} onClick={() => void patchReadingSpace(cs.id, { status: "revoked" }).then(loadAll).catch((e) => onError(errorMessage(e)))}>撤权</button>
                      </div>
                    ))}
                  </div>
                )}
              </article>
            );
          })}
        </div>

        <ReadingRecommendationsSection
          books={books}
          recs={recs}
          personas={personas}
          defaultPersonaId={personaId || personas[0]?.id || ""}
          onReload={loadAll}
          onError={onError}
        />
      </div>

      {importOpen && <BookImportDialog personas={personas} onClose={() => setImportOpen(false)} onImported={() => void loadAll()} />}
      {letterBook && <SendInvitationModal fixedBookId={letterBook.id} fixedPersonaId={personaId || undefined} onClose={() => setLetterBook(null)} onSent={() => void loadAll()} />}


      <ReadingShelfModals
        personas={personas}
        defaultPersonaId={personaId || personas[0]?.id || ""}
        inviteTarget={inviteTarget}
        onCloseInvite={() => setInviteTarget(null)}
        editTarget={editTarget}
        onCloseEdit={() => setEditTarget(null)}
        deleteImpact={deleteImpact}
        onCloseDelete={() => setDeleteImpact(null)}
        onReload={loadAll}
        onError={onError}
      />
    </div>
  );
}
