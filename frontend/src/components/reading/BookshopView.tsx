import { useEffect, useState } from "react";
import { listDailyPersonas, type DailyPersona } from "../../api/personas";
import { getBookshop, type BookshopSnapshot, type BookWish } from "../../api/readingBookshop";
import { errorMessage } from "../../format";
import BookImportDialog from "./BookImportDialog";
import { FulfilledWishSlip, WishSlip } from "./BookshopWishCards";
import "./Bookshop.css";

type OpenBook = (spaceId: string, bookId: string) => void;

export default function BookshopView({ personaId, onPersonaChange, onOpen }: {
  personaId?: string;
  onPersonaChange: (id: string) => void;
  onOpen: OpenBook;
}) {
  const [people, setPeople] = useState<DailyPersona[]>([]);
  const [message, setMessage] = useState("正在打开书店…");
  useEffect(() => {
    let live = true;
    listDailyPersonas().then((items) => {
      if (!live) return;
      setPeople(items);
      setMessage("先添加一位伙伴，再来看看书单。");
    }).catch((e) => { if (live) setMessage(errorMessage(e)); });
    return () => { live = false; };
  }, []);
  const person = personaId ? people.find((p) => p.id === personaId) : people[0];
  return (
    <div className="rr-scroll">
      <div className="shop-page">
        <header className="shop-sign">
          <svg viewBox="0 0 48 54" width="41" height="46" aria-hidden="true" fill="none" stroke="currentColor" strokeWidth="1.6">
            <path d="M10 4h30v42H10a4 4 0 0 0 0 8h30M6 50V8a4 4 0 0 1 4-4M12 4v42M21 36l11-19M24 31Q16 27 21 21Q26 24 24 31M27 26Q32 20 37 25Q34 31 27 26M30 20Q27 14 35 11Q36 17 30 20"/>
          </svg>
          <div><h2>沿途书店</h2><p>旅途中遇见的书，先记在这里。</p></div>
          {people.length > 0 && <select className="rr-select" aria-label="选择书单主人" value={person?.id ?? ""} onChange={(e) => onPersonaChange(e.target.value)}>
            {!person && <option value="" disabled>请选择伙伴</option>}
            {people.map((p) => <option key={p.id} value={p.id}>{p.label}</option>)}
          </select>}
        </header>
        {person ? <ShopShelf key={person.id} person={person} onOpen={onOpen} /> : (
          <p role="status">{people.length ? "找不到这位伙伴，请重新选择。" : message}</p>
        )}
      </div>
    </div>
  );
}

function ShopShelf({ person, onOpen }: { person: DailyPersona; onOpen: OpenBook }) {
  const [data, setData] = useState<BookshopSnapshot>();
  const [wish, setWish] = useState<BookWish>();
  const [error, setError] = useState("");
  const [revision, setRevision] = useState(0);
  const [notice, setNotice] = useState("");
  useEffect(() => {
    let live = true;
    setError("");
    getBookshop(person.id).then((res) => {
      if (live) setData(res);
    }).catch((e) => { if (live) setError(errorMessage(e)); });
    return () => { live = false; };
  }, [person.id, revision]);
  if (error) return <p role="alert">{error} <button className="rr-btn" onClick={() => setRevision(revision + 1)}>重新打开</button></p>;
  if (!data) return <p role="status">正在翻开书单…</p>;
  const fulfilled = data.fulfilled_wishes ?? [];
  return <>
    {notice && <p className="rr-banner" role="status">{notice}</p>}
    <div className="shop-columns">
      <section>
        <h3>他想看的书 <small>{data.wishes.length}</small></h3>
        {!data.wishes.length && <p className="shop-empty">还没有留单。遇到想读的书，他可以在这里给你留句话。</p>}
        {data.wishes.map((item) => <WishSlip key={item.id} item={item} onPick={() => setWish(item)} />)}
        {fulfilled.length > 0 && (
          <section aria-label="已带回的心愿">
            <h3>已带回的心愿 <small>{fulfilled.length}</small></h3>
            {fulfilled.map((item) => <FulfilledWishSlip key={item.id} item={item} onOpen={onOpen} />)}
          </section>
        )}
        {data.recommendations?.length > 0 && (
          <section aria-label="推荐给你的书">
            <h3>{person.label}推荐给你</h3>
            {data.recommendations.map((rec, index) => (
              <article className="shop-rec" key={index}>
                <h4>{rec.title}</h4>
                {rec.author && <small>{rec.author}</small>}
                {rec.reason && <p>{rec.reason}</p>}
              </article>
            ))}
            <small>可以在书架的「推荐书单」收下、忽略或给他荐书。</small>
          </section>
        )}
      </section>
      <section>
        <h3>最近带回来</h3>
        {!data.recent.length && <p className="shop-empty">从开放书源取回、或你帮他带回的书，会放在这里。</p>}
        {data.recent.map((book) => (
          <div key={book.book_id} className="shop-arrival">
            <button type="button" className="shop-book" onClick={() => onOpen(book.space_id, book.book_id)}>
              <span><strong>{book.title}</strong>
                <small>{[
                  book.author,
                  book.source === "local" ? "你从本地带回" : `${person.label}从${book.source_name || data.sources?.find((s) => s.source === book.source)?.name || book.source}带回`,
                  book.edition,
                ].filter(Boolean).join(" · ")}</small>
              </span>
              <span aria-hidden="true">→</span>
            </button>
            <BookJourney book={book} />
          </div>
        ))}
        <details className="shop-catalog">
          <summary>已接入的开放书源 · {data.sources?.length ?? 1} 个</summary>
          {(data.sources ?? []).map((src) => (
            <div key={src.source} className="shop-source-item">
              <p><strong>{src.name}</strong> · {src.formats.map((f) => f.toUpperCase()).join(" / ")}</p>
              <p>{src.scope}</p>
              <small>{src.license}</small>
              {src.samples.length > 0 && (
                <p>推荐样本：{src.samples.map((s) => `《${s.title}》${s.author ? `（${s.author}）` : ""}`).join("、")}</p>
              )}
            </div>
          ))}
        </details>
      </section>
    </div>
    {wish && <BookImportDialog recipient={person} wish={wish} onClose={() => setWish(undefined)}
      onImported={(book, status) => {
        setNotice(status === "reused"
          ? `《${book.title}》已在${person.label}的书架上，已关联这张心愿`
          : `《${book.title}》已替${person.label}带回书架`);
        setRevision(revision + 1);
      }} />}
  </>;
}

function BookJourney({ book }: { book: BookshopSnapshot["recent"][number] }) {
  const events = [
    { at: book.journey?.wished_at, label: "他留下书单" },
    { at: book.received_at, label: "带回书架" },
    { at: book.journey?.accepted_at, label: "接受共读邀请" },
    { at: book.journey?.opened_at, label: "首次开放共读章节" },
  ].filter((event): event is { at: string; label: string } => !!event.at)
    .sort((a, b) => a.at.localeCompare(b.at));
  return (
    <details className="shop-journey">
      <summary>一本书的旅程</summary>
      <ol>
        {events.map(({ at, label }) => (
          <li key={label}><time dateTime={at}>{new Date(at).toLocaleDateString("zh-CN")}</time>{label}</li>
        ))}
      </ol>
    </details>
  );
}
