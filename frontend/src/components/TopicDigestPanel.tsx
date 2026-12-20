import { useCallback, useEffect, useState } from "react";
import * as api from "../api";
import type {
  TopicDigestDetail,
  TopicDigestsOverview,
  WorkerHeartbeatState,
} from "../api";

type Props = { personaId: string; onError: (message: string | null) => void };

function formatTime(value: string | null): string {
  if (!value) return "—";
  const moment = new Date(value);
  if (Number.isNaN(moment.getTime())) return value;
  return moment.toLocaleString();
}

/** 配置与实际心跳分别展示。 */
function workerStateText(worker?: WorkerHeartbeatState): string {
  if (!worker || !worker.seen) {
    return `没有看到 worker 心跳，不能确认它在运行${worker?.reason ? `（${worker.reason}）` : ""}`;
  }
  if (!worker.running) {
    return `没有在运行（${worker.reason ?? "心跳已超时"}）`;
  }
  const seconds = Math.max(Math.round(worker.age_seconds ?? 0), 0);
  const loop = worker.loops?.nightly_consolidation
    ? "该进程已启用夜间巩固"
    : "但该进程未启用夜间巩固";
  return `运行中：${seconds} 秒前有一次心跳（pid ${worker.pid ?? "未知"}），${loop}`;
}

export default function TopicDigestPanel({ personaId, onError }: Props) {
  const [overview, setOverview] = useState<TopicDigestsOverview | null>(null);
  const [loading, setLoading] = useState(true);
  const [storage, setStorage] = useState<api.DatabaseMaintenance | null>(null);
  const [openTopicId, setOpenTopicId] = useState<string | null>(null);
  const [detail, setDetail] = useState<TopicDigestDetail | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const [topics, maintenance] = await Promise.all([
        api.getTopicDigests(personaId), api.getDatabaseMaintenance(),
      ]);
      setOverview(topics);
      setStorage(maintenance);
    } catch (error) {
      onError(error instanceof Error ? error.message : "读取主题摘要失败");
    } finally {
      setLoading(false);
    }
  }, [onError, personaId]);

  useEffect(() => { void load(); }, [load]);

  const openDigest = useCallback(async (topicId: string) => {
    if (openTopicId === topicId) {
      setOpenTopicId(null);
      setDetail(null);
      return;
    }
    setOpenTopicId(topicId);
    setDetail(null);
    setDetailLoading(true);
    try {
      setDetail(await api.getTopicDigest(personaId, topicId));
    } catch (error) {
      onError(error instanceof Error ? error.message : "读取摘要正文失败");
      setOpenTopicId(null);
    } finally {
      setDetailLoading(false);
    }
  }, [onError, openTopicId, personaId]);

  if (loading && !overview) return <p className="daily-muted">正在读取主题摘要…</p>;
  if (!overview) return <p className="daily-muted">没有读到主题摘要数据。</p>;


  return (
    <div className="daily-form daily-topic-digest">
      <p className="daily-muted">
        主题摘要由夜间巩固生成。这里可查看当前正文、版本与发布时冻结的原子记忆来源。
      </p>
      <section className="daily-material-judge">
        <strong>夜间巩固配置：{overview.nightly_enabled_setting ? "已开启" : "未开启"}</strong>
        <span>后台进程：{workerStateText(overview.worker)}</span>
      </section>

      {storage && (
        <p className="daily-muted" aria-label="数据库维护状态">
          数据库临时日志（WAL）：{(storage.wal_bytes / 1024 / 1024).toFixed(2)} MiB。
          后台进程在空闲时每 {storage.idle_interval_seconds} 秒尝试压缩；忙碌时留待下次。
        </p>
      )}

      <button className="daily-secondary" disabled={loading} onClick={() => void load()}>
        {loading ? "读取中…" : "刷新（只读）"}
      </button>

      <h3>已建摘要（{overview.active.length}）</h3>
      {overview.active.length === 0 && <p className="daily-muted">还没有建立摘要的主题。</p>}
      {overview.active.map((item) => (
        <section className="daily-material-group" key={item.id}>
          <div className="daily-material-head">
            <strong>{item.name}</strong>
            <span>
              {item.nightly_locked ? "外部记忆 · 夜间锁定 · " : ""}
              {item.digest_title ? `摘要：${item.digest_title}` : "（摘要标题缺失）"}
              {item.digest_chars > 0 && ` · ${item.digest_chars} 字`}
              {item.created_at && ` · 建于 ${formatTime(item.created_at)}`}
            </span>
          </div>
          <div>
            <button className="daily-secondary" onClick={() => void openDigest(item.id)}>
              {openTopicId === item.id ? "收起" : "查看摘要正文与来源"}
            </button>
          </div>
          {openTopicId === item.id && detailLoading && <p className="daily-muted">正在读取正文…</p>}
          {openTopicId === item.id && detail && (
            <>
              {detail.body
                ? <p className="daily-topic-digest-body">{detail.body}</p>
                : <p className="daily-muted">这一版没有正文。</p>}
              <p className="daily-muted">
                {detail.revision
                  ? `版本 ${detail.revision.revision_no} · ${detail.revision.body_chars} 字 · 写于 ${formatTime(detail.revision.created_at)}`
                  : "版本信息缺失"}
              </p>
              {!!detail.file_sources?.length&&<section className="memory-import-evidence"><h4>冻结文件证据（{detail.file_sources.length}）</h4>{detail.file_sources.map(source=><details key={source.id}><summary>{source.file_path} · {source.source_time} · {source.source_label}</summary><p className="daily-muted">SHA-256：{source.sha256}</p><pre className="memory-source">{source.excerpt}</pre><p className="daily-muted">在主题详情的“来源与关联”中可分段查看完整冻结文件。</p></details>)}</section>}
              <h4>原子记忆来源（{detail.sources.length}）</h4>
              <p className="daily-muted">
                来源版本在发布时冻结，后续修订不会改写这份依据。
              </p>
              {detail.sources.length === 0 && !detail.file_sources?.length && <p className="daily-muted">这一版没有来源记录。</p>}
              {detail.sources.map((source) => (
                <article className="daily-material-judgement" key={`${source.atomic_memory_id}:${source.atomic_revision_id}`}>
                  <div className="daily-material-judgement-head">
                    <span className="daily-material-kind">
                      {source.content || source.atomic_memory_id}
                    </span>
                  </div>
                  <p className="daily-muted">来源版本：{source.atomic_revision_id}</p>
                  {source.coverage_basis && <p className="daily-muted">{source.coverage_basis}</p>}
                </article>
              ))}
            </>
          )}
        </section>
      ))}
    </div>
  );
}
