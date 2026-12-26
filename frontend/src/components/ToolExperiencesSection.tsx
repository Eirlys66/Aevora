import { useEffect, useRef, useState } from "react";
import {
  createToolExperience,
  getToolExperienceDetail,
  listToolExperiences,
  publishSharedToolExperience,
  restoreToolExperience,
  retireToolExperience,
  reviewToolExperience,
  reviseToolExperience,
  rollbackToolExperience,
  unshareToolExperience,
  type ToolExperienceItem,
  type ToolExperienceTabCounts,
} from "../api/toolExperiences";

type ExpTab = "personal" | "shared" | "proposed" | "inactive";

interface Props {
  personaId: string;
  packageId: string;
  packageLabel: string;
  tools: Array<{ name: string; title?: string }>;
  initialOpen?: boolean;
  initialTab?: ExpTab;
}

const PAGE_LIMIT = 20;

const EVIDENCE_LABELS: Record<ToolExperienceItem["evidence_source"], string> = {
  execution_verified: "执行已验证",
  execution_failed: "失败观察",
  user_correction: "用户纠正",
  unverified: "未验证",
};

export function ToolExperiencesSection({
  personaId,
  packageId,
  packageLabel,
  tools,
  initialOpen = false,
  initialTab = "personal",
}: Props) {
  const [open, setOpen] = useState(initialOpen);
  const [tab, setTab] = useState<ExpTab>(initialTab);
  const [items, setItems] = useState<ToolExperienceItem[]>([]);
  const [total, setTotal] = useState(0);
  const [nextCursor, setNextCursor] = useState<number | null>(null);
  const [hasMore, setHasMore] = useState(false);
  const [counts, setCounts] = useState<ToolExperienceTabCounts | null>(null);
  const [loading, setLoading] = useState(false);
  const [loadingMore, setLoadingMore] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [busyId, setBusyId] = useState<string | null>(null);

  const requestSeqRef = useRef(0);
  const abortRef = useRef<AbortController | null>(null);

  // Add form state
  const [showAdd, setShowAdd] = useState(false);
  const [newScope, setNewScope] = useState<"personal" | "shared">("personal");
  const [newTool, setNewTool] = useState<string>("");
  const [newBody, setNewBody] = useState("");

  // Edit / Share / Previous / Detail inline states
  const [editingId, setEditingId] = useState<string | null>(null);
  const [editBody, setEditBody] = useState("");
  const [sharingId, setSharingId] = useState<string | null>(null);
  const [shareBody, setShareBody] = useState("");
  const [shareTool, setShareTool] = useState<string>("");
  const [prevVisibleId, setPrevVisibleId] = useState<string | null>(null);
  const [detailById, setDetailById] = useState<Record<string, ToolExperienceItem>>({});

  function resetListState() {
    abortRef.current?.abort();
    abortRef.current = null;
    requestSeqRef.current += 1;
    setItems([]);
    setTotal(0);
    setNextCursor(null);
    setHasMore(false);
    setError(null);
  }

  // Reset all persona/package-scoped experience state when persona or package changes
  useEffect(() => {
    resetListState();
    setCounts(null);
    setEditingId(null);
    setSharingId(null);
    setPrevVisibleId(null);
    setDetailById({});
    setShowAdd(false);
  }, [personaId, packageId]);

  useEffect(() => {
    if (initialOpen) setOpen(true);
  }, [initialOpen]);

  useEffect(() => {
    setTab(initialTab);
  }, [initialTab]);

  async function fetchPage(activeTab: ExpTab, cursor: number, append: boolean) {
    abortRef.current?.abort();
    const controller = new AbortController();
    abortRef.current = controller;
    const seq = ++requestSeqRef.current;

    if (append) {
      setLoadingMore(true);
    } else {
      setLoading(true);
      setItems([]);
      setNextCursor(null);
      setHasMore(false);
    }
    setError(null);

    try {
      const params: Parameters<typeof listToolExperiences>[1] = {
        persona_id: personaId,
        limit: PAGE_LIMIT,
        cursor,
      };
      if (activeTab === "personal") {
        params.scope = "personal";
        params.status = "active";
      } else if (activeTab === "shared") {
        params.scope = "shared";
        params.status = "active";
      } else if (activeTab === "proposed") {
        params.status = "proposed";
      } else {
        params.status = "inactive";
      }
      const res = await listToolExperiences(packageId, params, { signal: controller.signal });
      if (seq !== requestSeqRef.current || controller.signal.aborted) return;

      setItems((prev) => {
        if (!append) return res.experiences;
        const seen = new Set(prev.map((x) => x.id));
        const merged = [...prev];
        for (const it of res.experiences) {
          if (!seen.has(it.id)) {
            seen.add(it.id);
            merged.push(it);
          }
        }
        return merged;
      });
      setTotal(res.total);
      setNextCursor(res.next_cursor ?? null);
      setHasMore(Boolean(res.has_more && res.next_cursor != null));
      if (res.counts) {
        setCounts(res.counts);
      }
    } catch (err) {
      if (seq !== requestSeqRef.current || controller.signal.aborted) return;
      if (err instanceof DOMException && err.name === "AbortError") return;
      setError(err instanceof Error ? err.message : "读取使用经验失败");
    } finally {
      if (seq === requestSeqRef.current) {
        setLoading(false);
        setLoadingMore(false);
      }
    }
  }

  useEffect(() => {
    if (open) {
      void fetchPage(tab, 0, false);
    }
    return () => {
      abortRef.current?.abort();
    };
  }, [open, tab, personaId, packageId]);

  async function refresh(activeTab: ExpTab = tab) {
    await fetchPage(activeTab, 0, false);
  }

  async function handleAdd(e: React.FormEvent) {
    e.preventDefault();
    if (!newBody.trim()) return;
    setBusyId("add");
    setError(null);
    try {
      await createToolExperience(packageId, {
        body: newBody.trim(),
        tool_key: newTool || null,
        scope: newScope,
        persona_id: newScope === "personal" ? personaId : null,
        publish_now: true,
      });
      setNewBody("");
      setNewTool("");
      setShowAdd(false);
      setTab(newScope);
      await refresh(newScope);
    } catch (err) {
      setError(err instanceof Error ? err.message : "新增经验失败");
    } finally {
      setBusyId(null);
    }
  }

  async function handleSaveEdit(item: ToolExperienceItem) {
    if (!editBody.trim()) return;
    setBusyId(item.id);
    setError(null);
    try {
      await reviseToolExperience(item.id, {
        body: editBody.trim(),
        expected_revision: item.revision,
      });
      setEditingId(null);
      await refresh();
    } catch (err) {
      setError(err instanceof Error ? err.message : "保存修订失败");
    } finally {
      setBusyId(null);
    }
  }

  async function handleRetire(item: ToolExperienceItem) {
    setBusyId(item.id);
    setError(null);
    try {
      await retireToolExperience(item.id, {
        expected_revision: item.revision,
        reason: "用户手动停用",
      });
      await refresh();
    } catch (err) {
      setError(err instanceof Error ? err.message : "停用失败");
    } finally {
      setBusyId(null);
    }
  }

  async function handleRestore(item: ToolExperienceItem) {
    setBusyId(item.id);
    setError(null);
    try {
      await restoreToolExperience(item.id);
      await refresh();
    } catch (err) {
      setError(err instanceof Error ? err.message : "恢复失败");
    } finally {
      setBusyId(null);
    }
  }

  async function handleRollback(item: ToolExperienceItem) {
    setBusyId(item.id);
    setError(null);
    try {
      await rollbackToolExperience(item.id, item.revision);
      setPrevVisibleId(null);
      await refresh();
    } catch (err) {
      setError(err instanceof Error ? err.message : "回退上一版失败");
    } finally {
      setBusyId(null);
    }
  }

  async function handlePublishShared(item: ToolExperienceItem) {
    if (!shareBody.trim()) return;
    setBusyId(item.id);
    setError(null);
    try {
      await publishSharedToolExperience(item.id, {
        body: shareBody.trim(),
        tool_key: shareTool || null,
        package_level: shareTool === "",
      });
      setSharingId(null);
      setTab("shared");
      await refresh("shared");
    } catch (err) {
      setError(err instanceof Error ? err.message : "发布共享经验失败");
    } finally {
      setBusyId(null);
    }
  }

  async function handleUnshare(item: ToolExperienceItem) {
    setBusyId(item.id);
    setError(null);
    try {
      await unshareToolExperience(item.id);
      await refresh();
    } catch (err) {
      setError(err instanceof Error ? err.message : "撤销共享失败");
    } finally {
      setBusyId(null);
    }
  }

  async function handleReview(item: ToolExperienceItem, publish: boolean) {
    setBusyId(item.id);
    setError(null);
    try {
      await reviewToolExperience(item.id, {
        publish,
        expected_sha256: item.body_sha256,
      });
      await refresh();
    } catch (err) {
      setError(err instanceof Error ? err.message : "审核操作失败");
    } finally {
      setBusyId(null);
    }
  }

  async function handleToggleEvidence(item: ToolExperienceItem) {
    if (detailById[item.id]) {
      setDetailById((prev) => {
        const next = { ...prev };
        delete next[item.id];
        return next;
      });
      return;
    }
    setBusyId(item.id);
    try {
      const detail = await getToolExperienceDetail(item.id);
      setDetailById((prev) => ({ ...prev, [item.id]: detail }));
    } catch (err) {
      setError(err instanceof Error ? err.message : "读取来源依据失败");
    } finally {
      setBusyId(null);
    }
  }

  return (
    <div className="tp-exp-box" data-package-id={packageId}>
      <div className="tp-tools-head">
        <h4>使用经验</h4>
        <div className="tp-batch-btns">
          {open && (
            <button
              type="button"
              className="tp-mini-btn"
              onClick={() => setShowAdd((v) => !v)}
            >
              {showAdd ? "取消新增" : "+ 新增经验"}
            </button>
          )}
          <button
            type="button"
            className="tp-toggle-btn"
            aria-expanded={open}
            onClick={() => setOpen((v) => !v)}
          >
            {open ? "收起经验" : "管理经验"}
          </button>
        </div>
      </div>

      {open && (
        <div className="tp-exp-body">
          <div className="tp-exp-tabs" role="tablist" aria-label={`${packageLabel} 使用经验分类`}>
            {([
              ["personal", "个人经验"],
              ["shared", "共享经验"],
              ["proposed", "待审核"],
              ["inactive", "已失效 / 停用"],
            ] as Array<[ExpTab, string]>).map(([key, label]) => (
              <button
                key={key}
                type="button"
                role="tab"
                aria-selected={tab === key}
                className={`tp-exp-tab${tab === key ? " tp-exp-tab--active" : ""}`}
                onClick={() => setTab(key)}
              >
                {counts ? `${label} (${counts[key]})` : label}
              </button>
            ))}
          </div>

          {error && <p className="daily-model-error tp-alert" role="alert">{error}</p>}

          {showAdd && (
            <form className="tp-exp-form" onSubmit={handleAdd}>
              <div className="tp-exp-form-row">
                <select
                  value={newScope}
                  onChange={(e) => setNewScope(e.target.value as "personal" | "shared")}
                  aria-label="经验范围"
                >
                  <option value="personal">个人经验（仅当前人格）</option>
                  <option value="shared">共享经验（已授权人格共用）</option>
                </select>
                <select
                  value={newTool}
                  onChange={(e) => setNewTool(e.target.value)}
                  aria-label="适用工具"
                >
                  <option value="">工具包通用</option>
                  {tools.map((t) => (
                    <option key={t.name} value={t.name}>
                      {t.title ? `${t.title} (${t.name})` : t.name}
                    </option>
                  ))}
                </select>
              </div>
              <textarea
                rows={2}
                maxLength={600}
                placeholder="输入简短可复用的工具操作经验（≤600字，不要包含密钥或原始载荷）"
                value={newBody}
                onChange={(e) => setNewBody(e.target.value)}
                required
              />
              <div className="tp-exp-actions">
                <button type="submit" className="tp-mini-btn" disabled={busyId === "add"}>
                  {busyId === "add" ? "保存中…" : "保存经验"}
                </button>
              </div>
            </form>
          )}

          {loading ? (
            <p className="tp-exp-empty">加载使用经验中…</p>
          ) : items.length === 0 ? (
            <p className="tp-exp-empty">当前分类下暂无经验记录。</p>
          ) : (
            <>
              <ul className="tp-exp-list">
                {items.map((item) => {
                  const isEditing = editingId === item.id;
                  const isSharing = sharingId === item.id;
                  const detail = detailById[item.id];
                  return (
                    <li key={item.id} className="tp-exp-item">
                      <div className="tp-exp-meta">
                        <span className="tp-pill tp-pill--count">
                          {item.tool_name || "工具包通用"}
                        </span>
                        <span className={`tp-pill ${item.scope === "shared" ? "tp-pill--on" : "tp-pill--off"}`}>
                          {item.scope === "shared" ? "共享" : "个人"}
                        </span>
                        <span className="tp-pill tp-pill--off">
                          {EVIDENCE_LABELS[item.evidence_source] || item.evidence_source}
                        </span>
                        {item.is_stale && (
                          <span className="tp-pill tp-pill--warn">版本已失效</span>
                        )}
                        {item.status === "retired" && (
                          <span className="tp-pill tp-pill--off">已停用</span>
                        )}
                        <span className="tp-exp-rev">
                          v{item.revision} · {item.author_kind === "ai" ? "人格" : "用户"} · {(item.updated_at || item.created_at).slice(0, 16).replace("T", " ")}
                        </span>
                      </div>

                      {isEditing ? (
                        <div className="tp-exp-edit">
                          <textarea
                            rows={2}
                            maxLength={600}
                            value={editBody}
                            onChange={(e) => setEditBody(e.target.value)}
                          />
                          <div className="tp-exp-actions">
                            <button type="button" className="tp-mini-btn" disabled={busyId === item.id} onClick={() => void handleSaveEdit(item)}>
                              保存修订
                            </button>
                            <button type="button" className="tp-mini-btn" onClick={() => setEditingId(null)}>
                              取消
                            </button>
                          </div>
                        </div>
                      ) : (
                        <p className="tp-exp-text">{item.body}</p>
                      )}

                      {item.retired_reason && (
                        <p className="tp-exp-note">停用原因：{item.retired_reason}</p>
                      )}

                      {prevVisibleId === item.id && item.previous_body && (
                        <div className="tp-exp-prev">
                          <small>上一版（v{item.previous_revision}）：{item.previous_body}</small>
                          <button
                            type="button"
                            className="tp-mini-btn"
                            disabled={busyId === item.id}
                            onClick={() => void handleRollback(item)}
                          >
                            回退到此版本
                          </button>
                        </div>
                      )}

                      {detail && (
                        <div className="tp-exp-prev">
                          <small>
                            {detail.evidence_summary
                              ? `执行依据：${detail.evidence_summary.tool_name} · ${detail.evidence_summary.status} · ${detail.evidence_summary.created_at.slice(0, 19).replace("T", " ")}`
                              : `来源标记：${EVIDENCE_LABELS[detail.evidence_source] || detail.evidence_source}（无关联远端执行记录）`}
                          </small>
                        </div>
                      )}

                      {isSharing && (
                        <div className="tp-exp-edit">
                          <small>编辑待共享正文（将创建独立共享版本，不影响原个人经验）：</small>
                          <select
                            value={shareTool}
                            onChange={(e) => setShareTool(e.target.value)}
                            aria-label="共享适用工具范围"
                          >
                            <option value="">工具包通用</option>
                            {tools.map((t) => (
                              <option key={t.name} value={t.name}>
                                {t.title ? `${t.title} (${t.name})` : t.name}
                              </option>
                            ))}
                          </select>
                          <textarea
                            rows={2}
                            maxLength={600}
                            value={shareBody}
                            onChange={(e) => setShareBody(e.target.value)}
                          />
                          <div className="tp-exp-actions">
                            <button type="button" className="tp-mini-btn" disabled={busyId === item.id} onClick={() => void handlePublishShared(item)}>
                              确认发布共享
                            </button>
                            <button type="button" className="tp-mini-btn" onClick={() => setSharingId(null)}>
                              取消
                            </button>
                          </div>
                        </div>
                      )}

                      <div className="tp-exp-actions">
                        {item.status === "proposed" && (
                          <>
                            <button type="button" className="tp-mini-btn" disabled={busyId === item.id} onClick={() => void handleReview(item, true)}>
                              批准共享
                            </button>
                            <button type="button" className="tp-mini-btn" disabled={busyId === item.id} onClick={() => void handleReview(item, false)}>
                              拒绝
                            </button>
                          </>
                        )}
                        {item.status !== "retired" && !isEditing && (
                          <button
                            type="button"
                            className="tp-mini-btn"
                            onClick={() => {
                              setEditingId(item.id);
                              setEditBody(item.body);
                            }}
                          >
                            编辑
                          </button>
                        )}
                        {item.scope === "personal" && item.status === "published" && !isSharing && (
                          <button
                            type="button"
                            className="tp-mini-btn"
                            onClick={() => {
                              setSharingId(item.id);
                              setShareBody(item.body);
                              setShareTool(item.tool_name || "");
                            }}
                          >
                            发布共享
                          </button>
                        )}
                        {item.scope === "shared" && item.status === "published" && (
                          <button type="button" className="tp-mini-btn" disabled={busyId === item.id} onClick={() => void handleUnshare(item)}>
                            撤销共享
                          </button>
                        )}
                        {item.status !== "retired" && item.scope === "personal" && (
                          <button type="button" className="tp-mini-btn" disabled={busyId === item.id} onClick={() => void handleRetire(item)}>
                            停用
                          </button>
                        )}
                        {item.status === "retired" && (
                          <button type="button" className="tp-mini-btn" disabled={busyId === item.id} onClick={() => void handleRestore(item)}>
                            恢复
                          </button>
                        )}
                        {item.has_previous && (
                          <button
                            type="button"
                            className="tp-mini-btn"
                            onClick={() => setPrevVisibleId((cur) => (cur === item.id ? null : item.id))}
                          >
                            {prevVisibleId === item.id ? "隐藏上一版" : "上一版"}
                          </button>
                        )}
                        <button
                          type="button"
                          className="tp-mini-btn"
                          disabled={busyId === item.id}
                          onClick={() => void handleToggleEvidence(item)}
                        >
                          {detail ? "收起依据" : "来源依据"}
                        </button>
                      </div>
                    </li>
                  );
                })}
              </ul>
              {hasMore && nextCursor != null && (
                <div className="tp-exp-actions">
                  <button
                    type="button"
                    className="tp-mini-btn"
                    disabled={loadingMore}
                    onClick={() => void fetchPage(tab, nextCursor, true)}
                  >
                    {loadingMore ? "加载中…" : `加载更多（已显示 ${items.length} / ${total}）`}
                  </button>
                </div>
              )}
            </>
          )}
        </div>
      )}
    </div>
  );
}
