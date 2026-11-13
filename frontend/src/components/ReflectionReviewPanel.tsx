import { useCallback, useEffect, useState } from "react";
import * as api from "../api";
import type { ReflectionCard, ReflectionOverview, ReflectionReviewResult } from "../api";

type Props = { personaId: string; onError: (message: string | null) => void };

/** 用户整理动作 → 徽标文字。 */
const ACTION_LABEL: Record<string, string> = {
  new: "新建认知",
  merge: "并入已有",
  skip: "不形成认知",
};

function formatTime(value: string | null | undefined): string {
  if (!value) return "—";
  const moment = new Date(value);
  if (Number.isNaN(moment.getTime())) return value;
  return moment.toLocaleString();
}

/**
 * 用户整理面板：从待整理池选反思卡 → 一次模型判断 → 就地看结论。
 *
 * 与月度整理不同，这条链路只调一次模型、同步返回，所以提交放在请求里；
 * 失败整轮作废，不会有半成品，也不需要轮询。
 */
export default function ReflectionReviewPanel({ personaId, onError }: Props) {
  const [overview, setOverview] = useState<ReflectionOverview | null>(null);
  const [pending, setPending] = useState<ReflectionCard[]>([]);
  const [reviewed, setReviewed] = useState<ReflectionCard[]>([]);
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [tab, setTab] = useState<"pending" | "reviewed">("pending");
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [result, setResult] = useState<ReflectionReviewResult | null>(null);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const [ov, pendingList, reviewedList] = await Promise.all([
        api.getReflectionOverview(personaId),
        api.getReflectionCards(personaId, "pending"),
        api.getReflectionCards(personaId, "reviewed"),
      ]);
      setOverview(ov);
      setPending(pendingList.cards);
      setReviewed(reviewedList.cards);
      setSelected((old) => new Set(
        [...old].filter((id) => pendingList.cards.some((card) => card.id === id)),
      ));
    } catch (error) {
      onError(error instanceof Error ? error.message : "读取反思卡失败");
    } finally {
      setLoading(false);
    }
  }, [onError, personaId]);

  useEffect(() => { void load(); }, [load]);

  const toggle = (cardId: string) => {
    setSelected((old) => {
      const next = new Set(old);
      if (next.has(cardId)) next.delete(cardId);
      else next.add(cardId);
      return next;
    });
  };

  const submit = async () => {
    if (selected.size === 0 || busy) return;
    setBusy(true);
    onError(null);
    try {
      const value = await api.runReflectionReview(personaId, [...selected]);
      setResult(value);
      setSelected(new Set());
      await load();
    } catch (error) {
      onError(error instanceof Error ? error.message : "整理失败；这一轮已整体作废，卡片仍待整理");
    } finally {
      setBusy(false);
    }
  };

  if (loading && !overview) return <p className="daily-muted">正在读取反思卡…</p>;
  if (!overview) return <p className="daily-muted">没有读到反思卡数据。</p>;

  const max = overview.max_batch_cards;

  return (
    <div className="daily-form daily-reflection-review">
      <p className="daily-muted">
        反思卡是你在心语卡里写下的反思与自省。攒到这里，由你挑一批交给模型判断：
        值得沉淀的会新建或并入「认知条目」，不值得的就跳过。多数卡不值得沉淀，这是正常的；
        整理过的卡会记下结论，改过一版会重新回到待整理。
      </p>

      <section className={`daily-material-judge ${overview.should_remind ? "" : "is-idle"}`}>
        <strong>
          待整理 {overview.pending_count} 张
          {overview.should_remind && ` · 已到提醒线（${overview.remind_threshold} 张）`}
        </strong>
        <span>一次最多送 {max} 张；选中的卡合起来判断，相关的卡会落进同一个结论。</span>
      </section>

      {result && (
        <section className="daily-material-group">
          <div className="daily-material-head">
            <strong>最近一轮结论（{result.status === "done" ? "已完成" : result.status}）</strong>
            <span>{formatTime(result.finished_at)}</span>
          </div>
          {result.status === "aborted" && (
            <p className="daily-material-error" role="alert">{result.error ?? "这一轮失败了"}</p>
          )}
          {result.items.map((item) => (
            <article className="daily-material-judgement" key={item.card_id}>
              <div className="daily-material-judgement-head">
                <span className={`daily-material-kind refl-action-${item.action}`}>
                  {ACTION_LABEL[item.action] ?? item.action}
                </span>
                <span className="daily-material-topic">{item.card_title ?? item.card_id}</span>
              </div>
              {item.produced_t3_title && (
                <p className="daily-muted">
                  {item.action === "new" ? "形成认知：" : "并入认知："}
                  {item.produced_t3_title}
                </p>
              )}
              {item.reason && <p className="daily-material-reason">{item.reason}</p>}
            </article>
          ))}
        </section>
      )}

      <div className="daily-material-head">
        <div>
          <button className={tab === "pending" ? "daily-secondary is-active" : "daily-secondary"}
                  onClick={() => setTab("pending")}>待整理（{pending.length}）</button>
          <button className={tab === "reviewed" ? "daily-secondary is-active" : "daily-secondary"}
                  onClick={() => setTab("reviewed")}>已整理（{reviewed.length}）</button>
        </div>
        {tab === "pending" && (
          <span className="daily-muted">
            已选 {selected.size} / {max}
            <button className="daily-secondary" disabled={pending.length === 0}
                    onClick={() => setSelected(new Set(pending.slice(0, max).map((card) => card.id)))}>
              全选
            </button>
            <button className="daily-secondary" disabled={selected.size === 0}
                    onClick={() => setSelected(new Set())}>清空</button>
            <button className="daily-primary" disabled={selected.size === 0 || busy}
                    onClick={() => void submit()}>
              {busy ? "整理中（约十几秒）…" : `整理选中的 ${selected.size} 张`}
            </button>
          </span>
        )}
      </div>

      {tab === "pending" && pending.length === 0 && (
        <p className="daily-muted">待整理池是空的：新的反思卡会自动出现在这里。</p>
      )}
      {tab === "pending" && pending.map((card) => (
        <label className="daily-material-queue-card daily-reflection-row" key={card.id}>
          <span className="daily-reflection-pick">
            <input type="checkbox" checked={selected.has(card.id)} onChange={() => toggle(card.id)} />
          </span>
          <span>
            <strong>{card.title}</strong>
            <span className="daily-muted"> · 写于 {formatTime(card.created_at)}</span>
          </span>
        </label>
      ))}

      {tab === "reviewed" && reviewed.length === 0 && (
        <p className="daily-muted">还没有整理过的反思卡。</p>
      )}
      {tab === "reviewed" && reviewed.map((card) => (
        <section className="daily-material-queue-card" key={card.id}>
          <div className="daily-material-judgement-head">
            <span className={`daily-material-kind refl-action-${card.action ?? "skip"}`}>
              {ACTION_LABEL[card.action ?? "skip"]}
            </span>
            <span className="daily-material-topic">{card.title}</span>
            <span className="daily-muted"> · {formatTime(card.reviewed_at)}</span>
          </div>
          {card.produced_t3_title && (
            <p className="daily-muted">
              {card.action === "new" ? "形成认知：" : "并入认知："}
              {card.produced_t3_title}
            </p>
          )}
          {card.reason && <p className="daily-material-reason">{card.reason}</p>}
        </section>
      ))}
    </div>
  );
}
