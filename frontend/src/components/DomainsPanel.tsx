import { useCallback, useEffect, useState } from "react";
import * as api from "../api";
import type { DailyDomain } from "../api";

type Props = { personaId: string; onError: (message: string | null) => void };

type Draft = { name: string; scope: string };

function toDraft(domain: DailyDomain): Draft {
  return { name: domain.name, scope: domain.scope ?? "" };
}

/** 域的清单维护：人工维护的固定分类，改名/改范围。 */
export default function DomainsPanel({ personaId, onError }: Props) {
  const [domains, setDomains] = useState<DailyDomain[]>([]);
  const [drafts, setDrafts] = useState<Record<string, Draft>>({});
  const [editing, setEditing] = useState("");
  const [saving, setSaving] = useState("");
  const [newName, setNewName] = useState("");
  const [newScope, setNewScope] = useState("");
  const [notice, setNotice] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const list = await api.listDailyDomains(personaId);
      setDomains(list);
      setDrafts(Object.fromEntries(list.map((domain) => [domain.id, toDraft(domain)])));
    } catch (error) {
      onError(error instanceof Error ? error.message : "读取域失败");
    } finally {
      setLoading(false);
    }
  }, [onError, personaId]);

  useEffect(() => { void load(); }, [load]);

  async function save(domain: DailyDomain) {
    const draft = drafts[domain.id];
    if (!draft) return;
    setSaving(domain.id);
    try {
      const updated = await api.updateDailyDomain(personaId, domain.id, {
        name: draft.name.trim(),
        scope: draft.scope.trim() || null,
      });
      setDomains((items) => items.map((item) => (item.id === updated.id ? updated : item)));
      setDrafts((old) => ({ ...old, [updated.id]: toDraft(updated) }));
      setEditing("");
      setNotice(`已更新「${updated.name}」；ID 不变，卡片归属不受影响。`);
    } catch (error) {
      onError(error instanceof Error ? error.message : "保存域失败");
    } finally {
      setSaving("");
    }
  }

  async function create() {
    if (!newName.trim()) return;
    setSaving("new");
    setNotice(null);
    try {
      const created = await api.createDailyDomain(personaId, {
        name: newName.trim(),
        scope: newScope.trim() || null,
      });
      setNewName("");
      setNewScope("");
      setEditing(created.id);
      await load();
      setNotice(`已新建「${created.name}」。`);
    } catch (error) {
      onError(error instanceof Error ? error.message : "新建域失败");
    } finally {
      setSaving("");
    }
  }

  if (loading) return <p className="daily-muted">正在读取域…</p>;

  return (
    <div className="daily-form daily-domain-form">
      <p className="daily-muted">
        域是人工维护的固定分类，模型只能从这份清单里挑一个。改名不会改变卡片归属——挂靠按稳定 ID，不按名称。
      </p>
      {notice && <p className="daily-domain-notice" role="status">{notice}</p>}

      <section className="daily-domain-create">
        <input
          value={newName}
          maxLength={24}
          placeholder="新域名称，例如：出行票务"
          onChange={(event) => setNewName(event.target.value)}
        />
        <input
          value={newScope}
          maxLength={200}
          placeholder="范围说明（可选）：这个域收什么、不收什么"
          onChange={(event) => setNewScope(event.target.value)}
        />
        <button className="daily-secondary" disabled={!newName.trim() || saving === "new"} onClick={() => void create()}>
          {saving === "new" ? "创建中…" : "新建域"}
        </button>
      </section>

      {domains.length === 0 && <p className="daily-muted">还没有域。新建人格会自动补上 7 个内置系统域（work / life / play / social / mood / bond / private）。</p>}

      {domains.map((domain) => {
        const draft = drafts[domain.id] ?? toDraft(domain);
        const isEditing = editing === domain.id;
        return (
          <section className="daily-domain-card" key={domain.id}>
            <div className="daily-domain-head">
              <strong>{domain.name}{domain.system_key ? <em className="daily-domain-tag">内置 · {domain.system_key}</em> : <em className="daily-domain-tag">自定义</em>}</strong>
              <span>
                {domain.origin === "human" ? "人工维护" : ""}
              </span>
            </div>
            {isEditing ? (
              <div className="daily-domain-edit">
                <label>名称
                  <input
                    value={draft.name}
                    maxLength={24}
                    onChange={(event) => setDrafts((old) => ({
                      ...old, [domain.id]: { ...draft, name: event.target.value },
                    }))}
                  />
                </label>
                <label>范围说明
                  <input
                    value={draft.scope}
                    maxLength={200}
                    placeholder="这个域收什么、不收什么"
                    onChange={(event) => setDrafts((old) => ({
                      ...old, [domain.id]: { ...draft, scope: event.target.value },
                    }))}
                  />
                </label>
                <div className="daily-profile-actions">
                  <button className="daily-secondary" disabled={saving === domain.id} onClick={() => void save(domain)}>
                    {saving === domain.id ? "保存中…" : "保存"}
                  </button>
                  <button
                    className="daily-secondary"
                    onClick={() => {
                      setDrafts((old) => ({ ...old, [domain.id]: toDraft(domain) }));
                      setEditing("");
                    }}
                  >
                    取消
                  </button>
                </div>
              </div>
            ) : (
              <div className="daily-domain-view">
                <p>{domain.scope || "（还没有范围说明）"}</p>
                {domain.is_fallback && (
                  <p className="daily-muted">
                    「{domain.name}」是兜底域：收现有分类都不合适的条目。改名不会改变这个身份。
                  </p>
                )}
                <div className="daily-profile-actions">
                  <button className="daily-secondary" onClick={() => setEditing(domain.id)}>改名称/范围</button>
                </div>
              </div>
            )}
          </section>
        );
      })}
    </div>
  );
}
