import { useCallback, useEffect, useState } from "react";
import * as api from "../api";
import type {
  MaterialJudgementItem,
  MaterialPoolOverview,
  MaterialQueueItem,
} from "../api";

type Props = { personaId: string; onError: (message: string | null) => void };

const STATE_LABEL: Record<string, string> = {
  pending: "待判定",
  judging: "判定中",
  judged: "已判定",
  stalled: "已停止补判",
};

const JUDGEMENT_LABEL: Record<string, string> = {
  assign: "归入已有主题",
  propose: "归入候选主题",
  defer: "暂缓",
  no_need: "无需长期整理",
  reject: "明确否决",
};

const TOPIC_STATUS_LABEL: Record<string, string> = {
  candidate: "候选",
  active: "正式",
  archived: "已归档",
};

function formatTime(value: string | null): string {
  if (!value) return "—";
  const moment = new Date(value);
  if (Number.isNaN(moment.getTime())) return value;
  return moment.toLocaleString();
}

function countsToText(counts: Partial<Record<string, number>>, labels: Record<string, string>): string {
  const parts = Object.entries(counts)
    .filter(([, count]) => Number(count) > 0)
    .map(([key, count]) => `${labels[key] ?? key} ${count}`);
  return parts.length > 0 ? parts.join(" · ") : "无";
}

type JudgementGroup = { materialId: string; items: MaterialJudgementItem[] };

function groupByMaterial(items: MaterialJudgementItem[]): JudgementGroup[] {
  const groups: JudgementGroup[] = [];
  const index = new Map<string, JudgementGroup>();
  for (const item of items) {
    let group = index.get(item.material_id);
    if (!group) {
      group = { materialId: item.material_id, items: [] };
      index.set(item.material_id, group);
      groups.push(group);
    }
    group.items.push(item);
  }
  return groups;
}

/**
 * 材料池只读面板。
 *
 * 这一步只有"登记、段落编号、小模型判定"三件事，所以面板**只读**：没有改判、
 * 没有合并主题、没有触发综合的按钮。等后台真的能产出摘要之后再谈干预入口。
 */
export default function MaterialPoolPanel({ personaId, onError }: Props) {
  const [overview, setOverview] = useState<MaterialPoolOverview | null>(null);
  const [queue, setQueue] = useState<MaterialQueueItem[]>([]);
  const [judgements, setJudgements] = useState<MaterialJudgementItem[]>([]);
  const [judgementTotal, setJudgementTotal] = useState(0);
  const [loading, setLoading] = useState(true);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const [pool, pending, judged] = await Promise.all([
        api.getMaterialPool(personaId),
        api.getMaterialPoolQueue(personaId, 20),
        api.listMaterialPoolJudgements(personaId, 50, 0),
      ]);
      setOverview(pool);
      setQueue(pending.items);
      setJudgements(judged.items);
      setJudgementTotal(judged.total);
    } catch (error) {
      onError(error instanceof Error ? error.message : "读取材料池失败");
    } finally {
      setLoading(false);
    }
  }, [onError, personaId]);

  useEffect(() => { void load(); }, [load]);

  if (loading && !overview) return <p className="daily-muted">正在读取材料池…</p>;
  if (!overview) return <p className="daily-muted">没有读到材料池数据。</p>;

  const groups = groupByMaterial(judgements);
  const judge = overview.judge;

  return (
    <div className="daily-form daily-material-pool">
      <p className="daily-muted">
        这里是「材料判定试验」的只读视图：T1 发布后登记进来，由判定模型挑出相关段落并指定归属。
        现在还没有到期释放、没有覆盖检查、也没有摘要产出。
      </p>

      <section className={`daily-material-judge ${judge.configured ? "" : "is-paused"}`}>
        <strong>
          {judge.configured ? `判定模型：${judge.model || "已配置"}` : "判定已暂停"}
        </strong>
        <span>
          {judge.configured
            ? `角色 ${judge.role}；${overview.judge_enabled_setting
              ? "本实例已启用后台判定循环"
              : "本实例未启用后台判定循环，只能手动跑一轮"}`
            : `未配置「材料判定模型」，不会静默改用别的模型。T1 仍照常保存。${judge.reason ?? ""}`}
        </span>
      </section>

      <section className="daily-material-stats">
        <div><span>材料</span><strong>{overview.total}</strong></div>
        <div><span>状态</span><strong>{countsToText(overview.by_state, STATE_LABEL)}</strong></div>
        <div><span>遗留段落</span><strong>{overview.with_unresolved}</strong></div>
        {/* 容量阻塞要单独列：它和"还在分批"看着都是未判，但只有这一种不会自己好。 */}
        <div><span>容量阻塞</span><strong>{overview.capacity_blocked}</strong></div>
        {/* 旧版本材料留档不参与判定：不算待判欠账，但也不该从总数里凭空消失。 */}
        <div><span>已失效（留档）</span><strong>{overview.not_current}</strong></div>
        <div><span>主题</span><strong>{countsToText(overview.topics, TOPIC_STATUS_LABEL)}</strong></div>
        <div><span>最近活动</span><strong>{formatTime(overview.last_activity_at)}</strong></div>
      </section>

      <p className="daily-muted">
        滞留：1 小时内 {overview.age_buckets.lt_1h} · 24 小时内 {overview.age_buckets.lt_24h} ·
        7 天内 {overview.age_buckets.lt_7d} · 7 天以上 {overview.age_buckets.gte_7d}
      </p>

      <button className="daily-secondary" disabled={loading} onClick={() => void load()}>
        {loading ? "读取中…" : "刷新（只读）"}
      </button>

      <h3>等待判定</h3>
      {queue.length === 0 && <p className="daily-muted">没有待判材料。</p>}
      {queue.map((item) => (
        <section className="daily-material-queue-card" key={item.id}>
          <div className="daily-material-head">
            <strong>{STATE_LABEL[item.state] ?? item.state}</strong>
            <span>{item.paragraph_count} 段 · 登记于 {formatTime(item.registered_at)}</span>
          </div>
          <p className="daily-muted">
            已尝试 {item.judge_attempts} 次 · 失败 {item.judge_failures} 次
            {item.unresolved_refs.length > 0 && ` · 尚未判定段落 ${item.unresolved_refs.join("、")}`}
          </p>
          {item.blocked_refs.length > 0 && (
            <p className="daily-material-blocked">
              容量阻塞：第 {item.blocked_refs.join("、")} 段单独送出也超过单次输入上限。
              材料保留、不记为失败、不冒充已判；调大判定模型的输入容量后会继续。
            </p>
          )}
          {item.last_error && <p className="daily-material-error" role="alert">{item.last_error}</p>}
        </section>
      ))}

      <h3>判定结果{judgementTotal > judgements.length && `（显示最近 ${judgements.length} 条，共 ${judgementTotal} 条）`}</h3>
      {groups.length === 0 && <p className="daily-muted">还没有判定结果。</p>}
      {groups.map((group) => {
        const head = group.items[0];
        return (
          <section className="daily-material-group" key={group.materialId}>
            <div className="daily-material-head">
              <strong>{head.memory_title || head.memory_id}</strong>
              <span>
                {head.paragraph_count} 段 · {STATE_LABEL[head.material_state] ?? head.material_state}
                {head.unresolved_refs.length > 0 && ` · 遗留 ${head.unresolved_refs.join("、")}`}
                {head.blocked_refs.length > 0 && ` · 容量阻塞 ${head.blocked_refs.join("、")}`}
              </span>
            </div>
            {group.items.map((item) => (
              <article
                className={`daily-material-judgement ${item.is_current ? "" : "is-stale"}`}
                key={item.id}
              >
                <div className="daily-material-judgement-head">
                  <span className="daily-material-kind">{JUDGEMENT_LABEL[item.judgement] ?? item.judgement}</span>
                  <span className="daily-material-topic">
                    {item.topic_name
                      ? `${item.topic_name}${item.topic_status ? `（${TOPIC_STATUS_LABEL[item.topic_status] ?? item.topic_status}）` : ""}`
                      : "（无目标主题）"}
                  </span>
                  {!item.is_current && <em className="daily-material-tag">旧判定</em>}
                </div>
                <ol className="daily-material-excerpts">
                  {item.excerpts.map((excerpt) => (
                    <li key={excerpt.ref}>
                      <span className="daily-material-ref">第 {excerpt.ref} 段</span>
                      <p>{excerpt.text || "（正文已随版本失效，取不到原文）"}</p>
                    </li>
                  ))}
                </ol>
                {item.reason && <p className="daily-material-reason">理由：{item.reason}</p>}
                <p className="daily-muted">
                  判定于 {formatTime(item.created_at)} · 由 {item.decided_by} 判定
                </p>
              </article>
            ))}
          </section>
        );
      })}
    </div>
  );
}
