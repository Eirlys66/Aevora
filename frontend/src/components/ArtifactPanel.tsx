import { useRef, useState, type ChangeEvent } from "react";
import type { Artifact } from "../types";
import { errorMessage, formatBytes, formatTime } from "../format";

interface Props {
  artifacts: Artifact[];
  maxBytes: number;
  busy: boolean;
  onUpload: (files: File[]) => Promise<void>;
}

/**
 * 任务的文件与产物面板。
 *
 * 只做三件事：列出来、传上去、点下载。没有在线预览——产物是同源内容，
 * 内联渲染 HTML 等于给自己开一个存储型 XSS 的口子，后端也强制按附件返回。
 */
export default function ArtifactPanel({ artifacts, maxBytes, busy, onUpload }: Props) {
  const inputRef = useRef<HTMLInputElement>(null);
  const [uploading, setUploading] = useState(false);
  const [localError, setLocalError] = useState<string | null>(null);

  async function handlePick(event: ChangeEvent<HTMLInputElement>) {
    const picked = Array.from(event.target.files ?? []);
    // 先清空 input，否则再次选同一个文件不会触发 change
    event.target.value = "";
    if (picked.length === 0) return;

    // 客户端先挡一次，省掉一次上行；服务端仍会按实际字节数再挡一次。
    const oversize = picked.filter((file) => file.size > maxBytes);
    if (oversize.length > 0) {
      setLocalError(
        `超过单文件上限 ${formatBytes(maxBytes)}：${oversize.map((f) => f.name).join("、")}`,
      );
      return;
    }

    setUploading(true);
    setLocalError(null);
    try {
      await onUpload(picked);
    } catch (error) {
      setLocalError(errorMessage(error));
    } finally {
      setUploading(false);
    }
  }

  const disabled = uploading || busy;

  return (
    <section className="artifacts">
      <div className="section-head">
        <span>文件与产物 · {artifacts.length}</span>
        <span className="artifact-head-actions">
          <span className="muted small">上限 {formatBytes(maxBytes)}/个</span>
          <button
            type="button"
            className="btn tiny"
            onClick={() => inputRef.current?.click()}
            disabled={disabled}
          >
            {uploading ? "上传中…" : "上传文件"}
          </button>
          <input
            ref={inputRef}
            type="file"
            multiple
            className="artifact-input"
            onChange={(event) => void handlePick(event)}
          />
        </span>
      </div>

      {localError && <p className="artifact-error">{localError}</p>}

      <ul className="artifact-list">
        {artifacts.map((artifact) => (
          <li key={artifact.id} className="artifact-item">
            <div className="artifact-main">
              <span className="artifact-name" title={artifact.filename}>
                {artifact.filename}
              </span>
              <span className="artifact-meta">
                {formatBytes(artifact.size_bytes)} · {formatTime(artifact.created_at)} ·{" "}
                {artifact.kind === "job_output" ? "作业产物" : "上传"}
              </span>
              <span className="artifact-path mono" title={artifact.rel_path}>
                {artifact.rel_path}
              </span>
            </div>
            <a className="btn tiny" href={artifact.download_url} download>
              下载
            </a>
          </li>
        ))}
        {artifacts.length === 0 && (
          <li className="empty small">
            这个任务还没有文件。上传的文件会存到 Aevora 自己的产物目录，不进项目工作目录。
          </li>
        )}
      </ul>
    </section>
  );
}
