import { useCallback, useEffect, useState } from "react";
import * as api from "../api";
import type { TopicDigestActive, TopicLink } from "../api";

type Props = { personaId: string; onError: (message: string | null) => void };

/**
 * 主题跨域连线管理：查看 / 创建 / 解绑。
 *
 * 连线表示两个主题「确实有关联但各自独立」，由模型在夜间巩固时主动创建，
 * 或在此由人工创建。私密域主题不参与连线（后端已强制）。
 */
export default function TopicLinksPanel({ personaId, onError }: Props) {
  const [topics, setTopics] = useState<{ id: string; name: string }[]>([]);
  const [links, setLinks] = useState<TopicLink[]>([]);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [source, setSource] = useState("");
  const [target, setTarget] = useState("");
  const [note, setNote] = useState("");

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const c = new AbortController();
      const [overview, linkData] = await Promise.all([
        api.getTopicDigests(personaId),
        api.listTopicLinks(personaId, c.signal),
      ]);
      setTopics(overview.active.map((t: TopicDigestActive) => ({ id: t.id, name: t.name })));
      setLinks(linkData.links);
    } catch (error) {
      onError(error instanceof Error ? error.message : "读取主题连线失败");
    } finally {
      setLoading(false);
    }
  }, [onError, personaId]);

  useEffect(() => { void load(); }, [load]);

  const nameOf = (id: string) => topics.find((t) => t.id === id)?.name ?? id;

  async function createLink() {
    if (!source || !target || source === target) {
      onError("请选择两个不同的主题");
      return;
    }
    setBusy(true);
    try {
      await api.createTopicLink(personaId, source, target, note);
      setNote("");
      setSource("");
      setTarget("");
      await load();
    } catch (error) {
      onError(error instanceof Error ? error.message : "创建连线失败");
    } finally {
      setBusy(false);
    }
  }

  async function removeLink(linkId: string) {
    if (!window.confirm("确认解除这条连线？")) return;
    setBusy(true);
    try {
      await api.removeTopicLink(personaId, linkId);
      await load();
    } catch (error) {
      onError(error instanceof Error ? error.message : "解除连线失败");
    } finally {
      setBusy(false);
    }
  }

  if (loading && !topics.length) return <p className="daily-muted">正在读取主题连线…</p>;

  return (
    <div className="daily-form daily-topic-links">
      <p className="daily-muted">
        连线表示两个主题有关联但各自独立，不会合并内容。私密域主题不参与连线。
      </p>

      <section className="daily-material-judge">
        <strong>新建连线</strong>
        <div className="daily-topic-link-form">
          <label>
            源主题
            <select aria-label="源主题" value={source} onChange={(e) => setSource(e.target.value)}>
              <option value="">选择主题</option>
              {topics.map((t) => <option key={t.id} value={t.id}>{t.name}</option>)}
            </select>
          </label>
          <label>
            目标主题
            <select aria-label="目标主题" value={target} onChange={(e) => setTarget(e.target.value)}>
              <option value="">选择主题</option>
              {topics.map((t) => <option key={t.id} value={t.id}>{t.name}</option>)}
            </select>
          </label>
          <label>
            关系说明（可选）
            <input value={note} maxLength={200} placeholder="例如：同一个项目的两个侧面"
                   onChange={(e) => setNote(e.target.value)} />
          </label>
          <button className="daily-secondary" disabled={busy || !source || !target || source === target}
                  onClick={() => void createLink()}>
            {busy ? "处理中…" : "建立连线"}
          </button>
        </div>
      </section>

      <h4>已有连线（{links.length}）</h4>
      {links.length === 0 && <p className="daily-muted">还没有主题连线。</p>}
      {links.map((link) => (
        <section className="daily-material-queue-card" key={link.id}>
          <div className="daily-material-head">
            <strong>{nameOf(link.source_topic_id)} ↔ {nameOf(link.target_topic_id)}</strong>
            <span>{link.created_by === "model" ? "模型创建" : "人工创建"}</span>
          </div>
          {link.relation_note && <p className="daily-muted">{link.relation_note}</p>}
          <button className="daily-secondary" disabled={busy} onClick={() => void removeLink(link.id)}>
            解除连线
          </button>
        </section>
      ))}
    </div>
  );
}
