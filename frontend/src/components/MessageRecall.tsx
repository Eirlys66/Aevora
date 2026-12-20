import { useEffect, useId, useState } from "react";
import { getDailyMessageRecall, type DailyMessageRecall } from "../api";
import { ChatIcon } from "./ChatChrome";

const STAGE_LABELS: Record<string, string> = {
  direct: "最新组直注",
  router: "路由",
  embedding: "查询向量",
  retrieval: "四路提名",
  rerank_pool: "精排池",
  rerank_scores: "精排",
  rank_result: "融合结果",
  surface: "背景浮现",
  t0: "原文回捞",
  injection: "注入",
  sent: "实际发送",
  failed: "召回失败",
};

const PATH_LABELS: Record<string, string> = {
  keyword: "关键词", vector: "向量", cue: "线索", entity: "实体",
};

const SOURCE_LABELS: Record<string, string> = {
  batch: "批次 T1", topic_digest: "主题摘要", atomic_memory: "原子记忆",
};

/** 候选身份：来源类型 + 记忆标识/标题 + 段号。
 * 只给分数不给身份，面板就没法把某一行的分数对回具体候选（P2-5）。 */
function identity(key: unknown[], title: string | null): { text: string; full: string } {
  const kind = String(key[0] ?? "");
  const entity = String(key[1] ?? "");
  const paragraph = Number(key[3] ?? 0);
  const label = SOURCE_LABELS[kind] ?? (kind || "未知来源");
  const short = entity.length > 16 ? `…${entity.slice(-10)}` : entity;
  return {
    text: `${label} ${title || short}${paragraph > 0 ? ` #${paragraph}` : ""}`,
    full: `${kind}:${entity}@${String(key[2] ?? "")}#${paragraph}`,
  };
}

/** 候选去向：既要能看出"被哪几路提名"，也要能看出"卡在哪一步"。 */
const DECISION_LABELS: Record<string, string> = {
  injected: "已注入",
  below_threshold: "低于阈值",
  unscored: "未获评分",
  over_budget: "预算不足",
  over_units: "名额已满",
  cooldown: "近 5 轮刚发过",
  already_visible: "本轮已可见",
  duplicate_position: "同段重复",
  duplicate_position_pre_rerank: "精排前同段重复",
  redundant: "语义重复",
  reserved_by_other_turn: "他轮占用",
  stale: "版本已失效",
  private: "已转私密",
  missing: "当前不可读",
  vanished: "已不存在",
  not_active: "非活动状态",
  read_failed: "读取失败",
};

const LAYER_LABELS: Record<string, string> = {
  surface: "背景浮现",
  t0: "原文回捞",
  recall: "精准召回",
};

const num = (value: unknown): number | null => (typeof value === "number" ? value : null);
const text = (value: unknown): string | null => (typeof value === "string" ? value : null);
const rows = (value: unknown): unknown[] => (Array.isArray(value) ? value : []);

/** 丢弃原因按出现次数聚合，例如 `below_threshold×3 · cooldown×1`。 */
function reasonSummary(value: unknown): string {
  const counts = new Map<string, number>();
  for (const row of rows(value)) {
    if (!row || typeof row !== "object") continue;
    const reason = text((row as Record<string, unknown>).reason);
    if (reason) counts.set(reason, (counts.get(reason) ?? 0) + 1);
  }
  return [...counts].map(([reason, count]) => `${reason}×${count}`).join(" · ");
}

/** 分数显示：诊断里的分数都是 0–1，固定三位够看，也便于两轮之间对照。 */
const score = (value: unknown): string | null =>
  typeof value === "number" ? value.toFixed(3) : null;

/** 一条候选的四路分数：只显示真正有值的通道，避免一排 0 看着像坏了。 */
function pathScores(row: Record<string, unknown>): string {
  const parts: string[] = [];
  for (const path of ["keyword", "vector", "cue", "entity"]) {
    const value = score(row[`${path}_score`]);
    if (value !== null) parts.push(`${PATH_LABELS[path]} ${value}`);
  }
  return parts.join(" · ");
}

/** 逐条候选去向：四路命中 → 精排分/阈值 → 结论。 */
function DecisionTable({ decisions }: { decisions: unknown[] }) {
  const items = decisions.filter((row): row is Record<string, unknown> => Boolean(row) && typeof row === "object");
  if (!items.length) return null;
  return <div className="chat-recall-decisions">
    <p className="chat-recall-note">候选去向 · {items.length} 条</p>
    <ul>
      {items.map((row, index) => {
        const key = rows(row.key);
        const paths = rows(row.paths).map((path) => PATH_LABELS[String(path)] ?? String(path));
        const rerank = score(row.score);
        const threshold = score(row.threshold);
        const verdict = DECISION_LABELS[String(row.decision)] ?? String(row.decision ?? "未知");
        const who = identity(key, text(row.title));
        return <li key={`${key.join(":")}-${index}`}>
          <span className="chat-recall-who" title={who.full}>{who.text}</span>
          <span className="chat-recall-paths">{paths.length ? paths.join("+") : "未提名"}</span>
          <span className="chat-recall-scores">{pathScores(row) || "无通道分"}</span>
          <span className="chat-recall-verdict">
            {rerank === null ? "" : `精排 ${rerank}`}
            {rerank !== null && threshold !== null ? " / " : ""}
            {threshold === null ? "" : `阈值 ${threshold}`}
            <em className={String(row.decision) === "injected" ? "chat-recall-kept" : ""}>{verdict}</em>
          </span>
        </li>;
      })}
    </ul>
  </div>;
}

/** 把一个诊断阶段翻译成一行人话；认不出的阶段直接不显示，不留空行。 */
function describeStage(stage: Record<string, unknown>): string | null {
  switch (stage.stage) {
    case "router": {
      if (text(stage.status) === "failed") return "判定失败，本轮跳过召回";
      return stage.recall === true ? "判定需要参考过去" : "判定无需翻旧账";
    }
    case "embedding": {
      const model = text(stage.model) || "未配置";
      const status = text(stage.status) || "unknown";
      const chars = num(stage.input_chars);
      const turns = num(stage.context_turns);
      const context = turns === null || turns <= 0 ? "仅当前消息" : `含上文 ${turns} 轮`;
      return `${status} · ${model}${stage.shared === true ? " · 两层共享" : ""}${
        chars === null ? "" : ` · 输入 ${chars} 字（${context}）`}`;
    }
    case "direct": {
      // memory_count 是旧架构的历史 T1 直注计数（新链路恒为空），大于零才展示；
      // 原子计数为零是真实状态，如实显示。
      const memory = num(stage.memory_count);
      const atomic = num(stage.atomic_count) ?? 0;
      return (memory !== null && memory > 0 ? `T1 ${memory} 条 · ` : "") + `原子记忆 ${atomic} 条`;
    }
    case "retrieval": {
      const parts = [
        `关键词 ${rows(stage.keyword).length}`,
        `向量 ${rows(stage.vector).length}`,
        `线索 ${rows(stage.cue).length}`,
        `实体 ${rows(stage.entity).length}`,
      ];
      const mode = text(stage.vector_mode);
      return parts.join(" · ") + (mode ? `（向量路 ${mode}）` : "");
    }
    case "rerank_pool":
      return `${rows(stage.candidates).length} 条进入精排`;
    case "rerank_scores": {
      const threshold = num(stage.threshold);
      return `${text(stage.role) ?? "未知档案"}${threshold === null ? "" : ` · 阈值 ${threshold}`}`;
    }
    case "rank_result": {
      const reasons = reasonSummary(stage.dropped);
      return `${text(stage.mode) ?? "未知模式"}${reasons ? ` · 丢弃 ${reasons}` : ""}`;
    }
    case "surface": {
      const surfaced = rows(stage.surfaced).length;
      return `${surfaced} 条（${text(stage.mode) ?? "empty"}）`;
    }
    case "t0": {
      const tokens = num(stage.tokens);
      const budget = num(stage.budget);
      const dropped = reasonSummary(stage.dropped);
      const head = `${rows(stage.items).length} 条${tokens === null ? "" : ` · ${tokens}`}${
        budget === null ? "" : `/${budget}`} tokens`;
      return dropped ? `${head} · 未装入 ${dropped}` : head;
    }
    case "injection": {
      const reasons = reasonSummary(stage.dropped);
      return `直注 ${rows(stage.injected).length} 条${reasons ? ` · 丢弃 ${reasons}` : ""}`;
    }
    case "sent": {
      const parts = [
        `浮现 ${num(stage.surface_count) ?? 0}`,
        `回捞 ${num(stage.t0_count) ?? 0}`,
        `精准 ${num(stage.recall_count) ?? 0}`,
      ];
      const total = num(stage.total_chars);
      return `${parts.join(" · ")} 条${total === null ? "" : ` · 合计 ${total} 字`}`;
    }
    case "failed":
      return text(stage.error_type) ? `${text(stage.error_type)}` : "未知错误";
    default:
      return null;
  }
}

/** One lazy, read-only request per opened formal reply; the bubble stays untouched. */
export default function MessageRecall({ conversationId, messageId }: { conversationId: string; messageId: string }) {
  const [open, setOpen] = useState(false);
  const [data, setData] = useState<DailyMessageRecall | null>(null);
  const [error, setError] = useState(false);
  const [retry, setRetry] = useState(0);
  const panelId = useId();
  useEffect(() => {
    if (!open || data) return;
    const controller = new AbortController();
    setError(false);
    getDailyMessageRecall(conversationId, messageId, controller.signal)
      .then((result) => { if (!controller.signal.aborted) setData(result); })
      .catch(() => { if (!controller.signal.aborted) setError(true); });
    return () => controller.abort();
  }, [conversationId, messageId, open, data, retry]);
  const injectionStage = data?.trace?.stages.find((stage) => stage.stage === "injection");
  const decisions = injectionStage ? rows(injectionStage.decisions) : [];
  const caption = data?.state === "empty" ? "本条未召回记忆" : data?.state === "unavailable" ? "本条暂无召回记录" : "点击查看本条召回了什么……";
  return <div className="chat-message-recall">
    <button className="chat-recall-toggle" aria-expanded={open} aria-controls={panelId} onClick={() => setOpen(!open)}>
      <ChatIcon name="recall" /><span>{caption}</span><ChatIcon name="chevron" />
    </button>
    {open && <section className="chat-recall-panel" id={panelId} aria-label="本条召回的记忆">
      {!data && !error && <p className="chat-recall-note" role="status">正在读取当次召回记录…</p>}
      {error && <div className="chat-recall-note" role="status"><p>暂时无法读取召回记录。</p><button className="chat-recall-retry" onClick={() => setRetry(retry + 1)}>重新读取</button></div>}
      {data?.state === "empty" && <p className="chat-recall-note">本条回复没有新召回并注入的记忆。</p>}
      {data?.state === "unavailable" && <p className="chat-recall-note">{data.reason === "integrity" ? "本条召回记录暂时无法完整读取。" : "本条暂无可确认的召回记录，不能据此判断当时没有召回。"}</p>}
      {data?.state === "partial" && <p className="chat-recall-note">{data.reason === "legacy" ? "以下是保存下来的历史片段，当时的完整确认信息不可用。" : "部分召回记录无法完整读取，以下仅展示校验通过的片段。"}</p>}
      {data && data.items.length > 0 && <>
        <p className="chat-recall-note">当次保存的召回原文片段 · {data.items.length} 条</p>
        {data.items.map((item) => <article className="chat-recall-item" key={item.id}>
          <header><h4>{item.title}</h4><small>{LAYER_LABELS[item.layer] ?? (item.source_kind === "topic_digest" ? "主题摘要片段" : "记忆片段")}{item.paragraph_no ? ` · 第 ${item.paragraph_no} 段` : ""}</small></header>
          {item.preceding_content && <div className="chat-recall-preceding"><small>随片段注入的前文</small><div className="chat-recall-text">{item.preceding_content}</div></div>}
          <div className="chat-recall-text">{item.content}</div>
        </article>)}
      </>}
      {data?.trace && data.trace.stages.length > 0 && <section className="chat-recall-trace" aria-label="召回路由诊断">
        <p className="chat-recall-note">
          路由诊断 · {data.trace.engine ?? "未知引擎"}
          {data.trace.version === null ? "" : ` · 契约 v${data.trace.version}`}
        </p>
        <ul>
          {data.trace.stages.map((stage, index) => {
            const detail = describeStage(stage);
            if (!detail) return null;
            return <li key={`${stage.stage}-${index}`}>
              <strong>{STAGE_LABELS[stage.stage] ?? stage.stage}</strong>
              <span>{detail}</span>
            </li>;
          })}
        </ul>
        {decisions.length > 0 && <DecisionTable decisions={decisions} />}
      </section>}
    </section>}
  </div>;
}
