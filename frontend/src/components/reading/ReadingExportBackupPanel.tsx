import { useRef, useState } from "react";
import {
  downloadReadingBackupZip,
  exportReadingData,
  previewReadingBackup,
  restoreReadingBackup,
  type ReadingBackupPreviewResponse,
} from "../../api/readingMemorial";
import { errorMessage } from "../../format";

function triggerBlobDownload(blob: Blob, filename: string) {
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  a.click();
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
}

export default function ReadingExportBackupPanel({
  personaId,
  onError,
}: {
  personaId: string;
  onError: (msg: string | null) => void;
}) {
  const [fmt, setFmt] = useState<"json" | "markdown">("markdown");
  const [includePrivate, setIncludePrivate] = useState(false);
  const [exportPreview, setExportPreview] = useState("");
  const [exportFilename, setExportFilename] = useState("aevora-reading-export.md");
  const [exportKey, setExportKey] = useState("");
  const previewSeq = useRef(0);
  const [backupPreview, setBackupPreview] = useState<(ReadingBackupPreviewResponse & { file: File }) | null>(null);
  const [restoreMsg, setRestoreMsg] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const curKey = `${personaId}|${fmt}|${includePrivate}`;

  async function fetchExport() {
    const res = await exportReadingData({ persona_id: personaId || undefined, fmt, include_private: includePrivate });
    const content = fmt === "markdown" ? String(res.content || "") : JSON.stringify(res.data, null, 2);
    const fname = res.filename || (fmt === "markdown" ? "aevora-reading-export.md" : "aevora-reading-export.json");
    setExportPreview(content);
    setExportFilename(fname);
    setExportKey(curKey);
    return { content, fname };
  }

  async function handleExportPreview() {
    setBusy(true);
    try {
      await fetchExport();
    } catch (e) {
      onError(errorMessage(e));
    } finally {
      setBusy(false);
    }
  }

  async function handleDownloadExport() {
    setBusy(true);
    try {
      const { content, fname } = exportPreview && exportKey === curKey
        ? { content: exportPreview, fname: exportFilename }
        : await fetchExport();
      const mime = fmt === "markdown" ? "text/markdown;charset=utf-8" : "application/json;charset=utf-8";
      triggerBlobDownload(new Blob([content], { type: mime }), fname);
    } catch (e) {
      onError(errorMessage(e));
    } finally {
      setBusy(false);
    }
  }

  async function handleDownloadBackup() {
    setBusy(true);
    try {
      triggerBlobDownload(await downloadReadingBackupZip(), "aevora-reading-backup.zip");
    } catch (e) {
      onError(errorMessage(e));
    } finally {
      setBusy(false);
    }
  }

  async function handlePreviewBackup(file: File | null) {
    const seq = ++previewSeq.current;
    onError(null);
    setBackupPreview(null);
    setRestoreMsg(null);
    if (!file) return;
    try {
      const result = await previewReadingBackup(file);
      if (seq === previewSeq.current) setBackupPreview({ ...result, file });
    } catch (e) {
      if (seq === previewSeq.current) onError(errorMessage(e));
    }
  }

  async function handleRestoreBackup() {
    if (!backupPreview) return;
    onError(null);
    setRestoreMsg(null);
    setBusy(true);
    try {
      const res = await restoreReadingBackup(backupPreview.file, true);
      setRestoreMsg(`已恢复 ${res.restored_files} 个资源文件；锚点校验 ${res.anchor_check.highlights_verified}/${res.anchor_check.highlights_total}。`);
    } catch (e) {
      onError(errorMessage(e));
    } finally {
      setBusy(false);
    }
  }

  const missingPersonas = backupPreview?.conflicts.missing_personas || [];

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 14 }}>
      <section className="rr-panel-card">
        <h3 style={{ margin: 0 }}>导出摘抄、批注、手记、邀请与阅读记录</h3>
        <div className="rr-row" style={{ flexWrap: "wrap", gap: 10 }}>
          <select className="rr-select" aria-label="导出格式" value={fmt} onChange={(e) => setFmt(e.target.value as "json" | "markdown")}>
            <option value="markdown">Markdown</option>
            <option value="json">JSON</option>
          </select>
          <label className="rr-row" style={{ fontSize: 13 }}>
            <input type="checkbox" checked={includePrivate} onChange={(e) => setIncludePrivate(e.target.checked)} />
            包含我本人的私密划线与手记
          </label>
          <button type="button" className="rr-btn" disabled={busy} onClick={() => void handleExportPreview()}>生成导出预览</button>
          <button type="button" className="rr-btn is-primary" disabled={busy} onClick={() => void handleDownloadExport()}>下载导出文件</button>
        </div>
        {exportKey === curKey && exportPreview && <pre className="mem-export-pre">{exportPreview}</pre>}
      </section>

      <section className="rr-panel-card">
        <h3 style={{ margin: 0 }}>便携读书室备份与恢复预览（.zip）</h3>
        <p className="rr-muted" style={{ margin: 0, fontSize: 12 }}>
          注意：完整备份包涵盖全部人格的书目、进度、私密内容、划线讨论、摘要、手记、邀请往来与纪念页，请妥善保管。恢复前必须预览冲突并显式确认。
        </p>
        <div className="rr-row" style={{ flexWrap: "wrap", gap: 10 }}>
          <button type="button" className="rr-btn" disabled={busy} onClick={() => void handleDownloadBackup()}>导出完整备份包</button>
          <label className="rr-btn" style={{ cursor: "pointer" }}>
            选择备份包预览
            <input type="file" disabled={busy} accept=".zip,application/zip" hidden onChange={(e) => void handlePreviewBackup(e.target.files?.[0] || null)} />
          </label>
        </div>
        {backupPreview && (
          <div className="mem-entry">
            <div><strong>预览结果（未修改数据库）：</strong>{backupPreview.file.name} · Schema v{backupPreview.schema_version} · 资源文件 {backupPreview.file_count} 个</div>
            <div className="rr-muted" style={{ fontSize: 12 }}>
              冲突书籍 {backupPreview.conflicts.existing_books.length} 本 · 冲突空间 {backupPreview.conflicts.existing_spaces.length} 个 · 缺失人格 {missingPersonas.length} 位
            </div>
            {Boolean(backupPreview.conflicts.missing_conversations?.length) && (
              <div className="rr-muted">缺少原聊天会话，相关邀请与回应会保留，但无法跳回原聊天。</div>
            )}
            {missingPersonas.length > 0 && (
              <div style={{ fontSize: 12, color: "var(--rr-danger, #c44)" }}>
                存在缺失人格（{missingPersonas.join("、")}），请先在目标库创建对应人格后再恢复。
              </div>
            )}
            <button
              type="button"
              className="rr-btn is-primary"
              style={{ alignSelf: "flex-start" }}
              disabled={busy || missingPersonas.length > 0}
              onClick={() => void handleRestoreBackup()}
            >
              确认恢复不冲突记录
            </button>
          </div>
        )}
        {restoreMsg && <p className="rr-muted" style={{ margin: 0 }}>{restoreMsg}</p>}
      </section>
    </div>
  );
}
