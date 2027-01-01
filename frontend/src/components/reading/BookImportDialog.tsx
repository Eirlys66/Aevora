import type { DailyPersona } from "../../api/personas";
import type { BookWish } from "../../api/readingBookshop";
import { useState } from "react";
import {
  importReadingBook,
  previewReadingTxt,
  type ReadingBook,
  type TxtPreviewResult,
} from "../../api/reading";
import { errorMessage } from "../../format";

export default function BookImportDialog({
  onClose,
  onImported,
  personas = [],
  recipient,
  wish,
}: {
  personas?: DailyPersona[];
  recipient?: DailyPersona;
  wish?: BookWish;
  onClose: () => void;
  onImported: (book: ReadingBook, status?: string) => void;
}) {
  const [target, setTarget] = useState(recipient?.id || "");
  const [file, setFile] = useState<File | null>(null);
  const [title, setTitle] = useState("");
  const [author, setAuthor] = useState(wish?.author || "");
  const [category, setCategory] = useState("");
  const [tagsText, setTagsText] = useState("");
  const [encoding, setEncoding] = useState("");
  const [chapterPattern, setChapterPattern] = useState("");
  const [preview, setPreview] = useState<TxtPreviewResult | null>(null);
  const [duplicateBook, setDuplicateBook] = useState<ReadingBook | null>(null);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);

  const isTxt = file ? file.name.toLowerCase().endsWith(".txt") : false;

  async function runPreview(targetFile: File, enc?: string, pat?: string) {
    setErr(null);
    setBusy(true);
    try {
      const res = await previewReadingTxt(targetFile, enc || undefined, pat || undefined);
      setPreview(res);
      if (!enc) setEncoding(res.encoding);
    } catch (e) {
      setErr(errorMessage(e));
    } finally {
      setBusy(false);
    }
  }

  function onPickFile(picked: File | null) {
    setFile(picked);
    setPreview(null);
    setDuplicateBook(null);
    setErr(null);
    if (picked) {
      setTitle(wish?.title || picked.name.replace(/\.(epub|txt)$/i, ""));
      if (picked.name.toLowerCase().endsWith(".txt")) {
        void runPreview(picked);
      }
    }
  }

  async function submit(action: "check" | "reuse" | "new_version" | "create_new" = "check") {
    if (!file) return;
    setErr(null);
    setBusy(true);
    try {
      const tags = tagsText.split(/[,，]/).map((s) => s.trim()).filter(Boolean);
      const res = await importReadingBook({
        file,
        title: title.trim() || undefined,
        author: author.trim() || undefined,
        category: category.trim() || undefined,
        tags,
        encoding: isTxt ? encoding || undefined : undefined,
        chapterPattern: isTxt ? chapterPattern.trim() || undefined : undefined,
        shelfPersonaId: target || undefined,
        wishId: wish?.id,
        duplicateAction: action,
        targetBookId: action === "new_version" ? duplicateBook?.id : undefined,
      });
      if (res.status === "duplicate" && res.existing_book) {
        setDuplicateBook(res.existing_book);
        return;
      }
      if (res.status === "failed") {
        setErr(res.error || "解析失败，已保留源文件，可调整参数后重试");
        if (res.book) onImported(res.book);
        return;
      }
      if (res.book) onImported(res.book, res.status);
      onClose();
    } catch (e) {
      setErr(errorMessage(e));
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="rr-modal-scrim" onMouseDown={(e) => { if (e.target === e.currentTarget) onClose(); }}>
      <section className="rr-modal" role="dialog" aria-modal="true" aria-label="导入书籍">
        <header className="rr-modal-head">
          <h2>{wish ? "替他带回来" : "导入书籍"}</h2>
          <button type="button" className="rr-btn is-icon" onClick={onClose} aria-label="关闭">×</button>
        </header>
        {wish && (
          <div className="shop-wish-echo">
            <strong>回应心愿{wish.title ? `：《${wish.title}》` : ""}</strong>
            {wish.reason && <p>{wish.reason}</p>}
          </div>
        )}
        {recipient ? <p className="rr-muted">放到{recipient.label}的书架 · {wish?.title || wish?.reason || "从本地选书"}</p> : (
          <label className="rr-field">放到哪个书架
            <select className="rr-select" disabled={busy} value={target} onChange={(e) => { setTarget(e.target.value); setDuplicateBook(null); }}>
              <option value="">我的书架（仅自己可见）</option>
              {personas.map((p) => <option key={p.id} value={p.id}>{p.label}的书架</option>)}
            </select>
          </label>
        )}
        {target && <small className="rr-muted">对方可以阅读这本书。不会自动开读或发送邀请。</small>}
        <label className="rr-field">
          选择文件（.epub / .txt）
          <input
            type="file"
            accept=".epub,.txt,application/epub+zip,text/plain"
            onChange={(e) => onPickFile(e.target.files?.[0] ?? null)}
          />
        </label>
        <div className="rr-row">
          <label className="rr-field" style={{ flex: 1 }}>
            书名
            <input className="rr-input" value={title} onChange={(e) => setTitle(e.target.value)} placeholder="留空则使用文件名或书内元数据" />
          </label>
          <label className="rr-field" style={{ flex: 1 }}>
            作者
            <input className="rr-input" value={author} onChange={(e) => setAuthor(e.target.value)} placeholder="可选" />
          </label>
        </div>
        <div className="rr-row">
          <label className="rr-field" style={{ flex: 1 }}>
            分类
            <input className="rr-input" value={category} onChange={(e) => setCategory(e.target.value)} placeholder="如：文学 / 随笔" />
          </label>
          <label className="rr-field" style={{ flex: 1 }}>
            标签（逗号分隔）
            <input className="rr-input" value={tagsText} onChange={(e) => setTagsText(e.target.value)} placeholder="夜读, 慢车" />
          </label>
        </div>

        {isTxt && file && (
          <div className="rr-panel-card">
            <div className="rr-row">
              <label className="rr-field">
                TXT 编码
                <select className="rr-select" value={encoding} onChange={(e) => setEncoding(e.target.value)}>
                  <option value="">自动检测</option>
                  <option value="utf-8-sig">UTF-8 (BOM)</option>
                  <option value="utf-8">UTF-8</option>
                  <option value="gb18030">GB18030</option>
                  <option value="gbk">GBK</option>
                  <option value="big5">Big5</option>
                  <option value="shift_jis">Shift-JIS</option>
                  <option value="utf-16">UTF-16</option>
                </select>
              </label>
              <label className="rr-field" style={{ flex: 1 }}>
                分章正则（留空使用默认）
                <input className="rr-input" value={chapterPattern} onChange={(e) => setChapterPattern(e.target.value)} placeholder="^第[零一二三四五六七八九十0-9]+章.*" />
              </label>
              <button type="button" className="rr-btn" disabled={busy} onClick={() => void runPreview(file, encoding, chapterPattern)}>预览分章</button>
            </div>
            {preview && (
              <div>
                <p className="rr-muted">检测到编码：{preview.encoding} · 共 {preview.chapter_count} 章 · {preview.paragraph_count} 段</p>
                <div style={{ maxHeight: 150, overflowY: "auto", display: "flex", flexDirection: "column", gap: 4 }}>
                  {preview.chapters.slice(0, 12).map((ch) => (
                    <div key={ch.chapter_index} className="rr-muted" style={{ fontSize: 12 }}>
                      <strong>{ch.title}</strong> ({ch.paragraph_count} 段) — {ch.preview}
                    </div>
                  ))}
                </div>
              </div>
            )}
          </div>
        )}

        {duplicateBook && (
          <div className="rr-panel-card">
            <p style={{ margin: 0, fontSize: 13 }}>书架上已存在相同内容的文件：《{duplicateBook.title}》。</p>
            <div className="rr-actions">
              <button type="button" className="rr-btn" disabled={busy} onClick={() => void submit("reuse")}>复用已有</button>
              <button type="button" className="rr-btn" disabled={busy} onClick={() => void submit("new_version")}>新建版本</button>
              <button type="button" className="rr-btn is-primary" disabled={busy} onClick={() => void submit("create_new")}>另建新书</button>
            </div>
          </div>
        )}

        {err && <div className="rr-banner is-error" style={{ margin: 0 }}>{err}</div>}
        <div className="rr-actions" style={{ justifyContent: "flex-end" }}>
          <button type="button" className="rr-btn" onClick={onClose}>取消</button>
          <button type="button" className="rr-btn is-primary" disabled={!file || busy} onClick={() => void submit("check")}>
            {busy ? "处理中…" : target ? "放到他的书架" : "导入书籍"}
          </button>
        </div>
      </section>
    </div>
  );
}
