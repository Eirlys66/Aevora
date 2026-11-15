import { useCallback, useEffect, useState } from "react";
import * as api from "../api";
import type {
  TopicDigestDetail,
  TopicDigestsOverview,
  WorkerHeartbeatState,
} from "../api";

type Props = { personaId: string; onError: (message: string | null) => void };

const RUN_LABEL: Record<string, string> = {
  running: "正在综合",
  artifact_ready: "产物待发布",
  published: "已发布",
  declined: "判为暂不建摘要",
  failed: "调用失败",
  aborted: "已放弃（输入或容量原因）",
  expired_pending: "到期后才返回的产物",
  discarded: "已丢弃",
};

function formatTime(value: string | null): string {
  if (!value) return "—";
  const moment = new Date(value);
  if (Number.isNaN(moment.getTime())) return value;
  return moment.toLocaleString();
}

/**
 * 主题摘要与候选到期的只读面板。
 *
 * 这一步只做"候选到期建第一份摘要"和"到期释放"，所以面板只读：没有
 * 手动建摘要、没有人工合并/改判、没有触发更新的按钮。等这一整套跑稳了
 * 再谈干预入口——现在加按钮，等于让人对着未验证的机制做决定。
 */
/** 心跳结论 → 一句人话。没有证据就只说"没看到"，不说"正在运行"。 */
function workerStateText(worker?: WorkerHeartbeatState): string {
  if (!worker || !worker.seen) {
    return `没有看到 worker 心跳，不能确认它在运行${worker?.reason ? `（${worker.reason}）` : ""}`;
  }
  if (!worker.running) {
    return `没有在运行（${worker.reason ?? "心跳已超时"}）`;
  }
  const seconds = Math.max(Math.round(worker.age_seconds ?? 0), 0);
  const loop = worker.loops?.topic_digest
    ? "该进程已启用综合循环"
    : "但该进程未启用综合循环（AEVORA_TOPIC_DIGEST=0）";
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

  const digest = overview.digest;

  return (
    <div className="daily-form daily-topic-digest">
      <p className="daily-muted">
        这里是「新主题摘要创建与候选到期」的只读视图：候选按轮次攒材料，够阈值才送综合；
        {overview.candidate_ttl_days} 天到期后，没建摘要的候选会释放这一轮的材料，
        T1 与判定都会留着。已有摘要的更新过程和历史版本，可从下方主题记录继续查看。
      </p>

      <section className={`daily-material-judge ${digest.configured ? "" : "is-paused"}`}>
        <strong>
          {digest.configured ? `摘要模型：${digest.model || "已配置"}` : "摘要综合已暂停"}
        </strong>
        <span>
          {digest.configured
            ? `角色 ${digest.role}。以下三行是三件分开的事：模型配置、配置里的开关、进程是否真的在跑。`
            : `未配置「主题摘要模型」，不会静默改用别的模型。判定与 T1 仍照常。${digest.reason ?? ""}`}
        </span>
        {digest.configured && (
          <>
            <span>
              综合循环配置：{overview.digest_enabled_setting
                ? "已开启（AEVORA_TOPIC_DIGEST=1）"
                : "未开启（AEVORA_TOPIC_DIGEST=0）"}
            </span>
            <span>后台进程：{workerStateText(overview.worker)}</span>
          </>
        )}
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

      <h3>候选（{overview.candidates.length}）</h3>
      {overview.candidates.length === 0 && <p className="daily-muted">当前没有候选主题。</p>}
      {overview.candidates.map((item) => {
        const left = Math.max(overview.candidate_ttl_days - item.days_pending, 0);
        const run = item.last_run;
        return (
          <section className="daily-material-queue-card" key={item.id}>
            <div className="daily-material-head">
              <strong>{item.name}</strong>
              <span>
                第 {item.round_no} 轮 · 已等待 {item.days_pending} 天 / 上限 {overview.candidate_ttl_days} 天
                （还剩 {left} 天）
              </span>
            </div>
            <p className="daily-muted">
              本轮材料 {item.pending_materials} 份待处理 · 共 {item.total_materials} 份 ·
              阈值 {item.threshold.min_materials} 份 / {item.threshold.min_paragraphs} 段
              {item.decline_count > 0 && ` · 已判暂不建摘要 ${item.decline_count} 次`}
            </p>
            {item.last_declined_at && (
              <p className="daily-muted">最近一次判"暂不建"：{formatTime(item.last_declined_at)}</p>
            )}
            {run && (
              <p className="daily-muted">
                最近一次综合：{RUN_LABEL[run.status] ?? run.status} · 开始 {formatTime(run.started_at)}
                {run.finished_at && ` · 结束 ${formatTime(run.finished_at)}`}
              </p>
            )}
            {run?.reason && <p className="daily-material-reason">原因：{run.reason}</p>}
            {item.blocked_reason && (
              <p className="daily-material-blocked">
                已停在这里等人工处理：{item.blocked_reason}
                （{formatTime(item.blocked_at)}）。这不是"这个主题不值得建"，到期也不会
                因此释放材料。
              </p>
            )}
            {run?.error && <p className="daily-material-error" role="alert">{run.error}</p>}
          </section>
        );
      })}

      <h3>已建摘要（{overview.active.length}）</h3>
      {overview.active.length === 0 && <p className="daily-muted">还没有建立摘要的主题。</p>}
      {overview.active.map((item) => (
        <section className="daily-material-group" key={item.id}>
          <div className="daily-material-head">
            <strong>{item.name}</strong>
            <span>
              {item.digest_title ? `摘要：${item.digest_title}` : "（摘要标题缺失）"}
              {item.digest_chars > 0 && ` · ${item.digest_chars} 字`}
              {item.promoted_at && ` · 转正于 ${formatTime(item.promoted_at)}`}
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
              <h4>材料来源（{detail.sources.length}）</h4>
              <p className="daily-muted">
                引用段号是发布时冻结的：之后补判、改判都不会改写这份依据。
              </p>
              {detail.sources.length === 0 && <p className="daily-muted">这一版没有来源记录。</p>}
              {detail.sources.map((source) => (
                <article className="daily-material-judgement" key={source.material_id}>
                  <div className="daily-material-judgement-head">
                    <span className="daily-material-kind">
                      {source.memory_title || source.memory_id}
                    </span>
                    <span className="daily-material-topic">
                      共 {source.paragraph_count} 段 · 引用了第 {source.cited_paragraphs.join("、")} 段
                    </span>
                  </div>
                  <p className="daily-muted">
                    依据的 T1 版本：{source.material_revision_id}
                    {source.conversation_id
                      ? ` · 会话 ${source.conversation_id}`
                      : " · 无蒸馏记录（人工创建或修订）"}
                  </p>
                </article>
              ))}
            </>
          )}
        </section>
      ))}
    </div>
  );
}
