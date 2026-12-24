import { useEffect, useRef, useState } from "react";
import * as api from "../api";
import type {
  DailyPersona,
  DailyPersonaCore,
  WorldbookBlockListResponse,
  WorldbookBlockSummary,
  WorldbookMode,
} from "../api";
import "./WorldbookPanel.css";

type Props = {
  personaId: string;
  onCoreUpdated: (persona: DailyPersona) => void;
  onCloseGuard: (guard: () => boolean) => void;
  onError: (msg: string | null) => void;
};

type Tab = "core" | "blocks";
type ExpandableField = "ai" | "user" | "block" | null;

const MODE_LABELS: Record<WorldbookMode, string> = {
  active: "常驻启用",
  on_demand: "按需读取",
  disabled: "已停用",
};

function newIdemKey(): string {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    return crypto.randomUUID();
  }
  return `wb_${Date.now()}_${Math.random().toString(36).slice(2, 10)}`;
}

export default function WorldbookPanel({ personaId, onCoreUpdated, onCloseGuard, onError }: Props) {
  const [tab, setTab] = useState<Tab>("core");
  const [notice, setNotice] = useState<{ type: "ok" | "err"; text: string } | null>(null);
  const [expandedField, setExpandedField] = useState<ExpandableField>(null);

  // ── Core persona state ───────────────────────────────────────
  const [core, setCore] = useState<DailyPersonaCore | null>(null);
  const [labelDraft, setLabelDraft] = useState("");
  const [aiDraft, setAiDraft] = useState("");
  const [userDraft, setUserDraft] = useState("");
  const [savingCore, setSavingCore] = useState(false);

  // ── Custom blocks state ──────────────────────────────────────
  const [modeFilter, setModeFilter] = useState<WorldbookMode | "all">("all");
  const [offset, setOffset] = useState(0);
  const [listData, setListData] = useState<WorldbookBlockListResponse | null>(null);
  const [loadingBlocks, setLoadingBlocks] = useState(false);
  const [busyBlockId, setBusyBlockId] = useState<string | null>(null);

  // ── Single block editor state ────────────────────────────────
  const [editing, setEditing] = useState<{
    isNew: boolean;
    id?: string;
    revision?: number;
    idempotencyKey?: string;
    title: string;
    content: string;
    mode: WorldbookMode;
    origTitle: string;
    origContent: string;
    origMode: WorldbookMode;
    confirmDelete?: boolean;
  } | null>(null);
  const [savingBlock, setSavingBlock] = useState(false);

  const coreSeq = useRef(0);
  const blocksSeq = useRef(0);

  const coreDirty =
    core !== null &&
    (labelDraft !== core.label || aiDraft !== core.ai_persona || userDraft !== core.user_persona);
  const editorDirty =
    editing !== null &&
    (editing.title !== editing.origTitle ||
      editing.content !== editing.origContent ||
      editing.mode !== editing.origMode);
  const hasUnsaved = coreDirty || editorDirty;

  useEffect(() => {
    onCloseGuard(() => {
      if (!hasUnsaved) return true;
      return window.confirm("还有未保存的世界书修改，确定放弃并关闭吗？");
    });
    return () => onCloseGuard(() => true);
  }, [hasUnsaved, onCloseGuard]);

  async function loadCore(targetPersonaId: string, seq: number) {
    try {
      const data = await api.getDailyPersonaCore(targetPersonaId);
      if (coreSeq.current !== seq) return;
      setCore(data);
      setLabelDraft(data.label);
      setAiDraft(data.ai_persona);
      setUserDraft(data.user_persona);
    } catch (err) {
      if (coreSeq.current !== seq) return;
      onError(err instanceof Error ? err.message : "加载核心人格失败");
    }
  }

  async function loadBlocks(
    targetPersonaId: string,
    filter: WorldbookMode | "all",
    nextOffset: number,
    seq: number,
  ) {
    setLoadingBlocks(true);
    try {
      const data = await api.listWorldbookBlocks(targetPersonaId, {
        mode: filter === "all" ? undefined : filter,
        offset: nextOffset,
        limit: 20,
      });
      if (blocksSeq.current !== seq) return;
      setListData(data);
    } catch (err) {
      if (blocksSeq.current !== seq) return;
      onError(err instanceof Error ? err.message : "加载自定义提示词失败");
    } finally {
      if (blocksSeq.current === seq) setLoadingBlocks(false);
    }
  }

  useEffect(() => {
    const cSeq = ++coreSeq.current;
    setNotice(null);
    setEditing(null);
    setExpandedField(null);
    setOffset(0);
    void loadCore(personaId, cSeq);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [personaId]);

  useEffect(() => {
    const bSeq = ++blocksSeq.current;
    void loadBlocks(personaId, modeFilter, offset, bSeq);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [personaId, modeFilter, offset]);

  function confirmDiscardIfNeeded(): boolean {
    if (!hasUnsaved) return true;
    return window.confirm("当前有未保存的修改，确定放弃吗？");
  }

  function handleSwitchTab(next: Tab) {
    if (next === tab) return;
    if (!confirmDiscardIfNeeded()) return;
    if (core) {
      setLabelDraft(core.label);
      setAiDraft(core.ai_persona);
      setUserDraft(core.user_persona);
    }
    setEditing(null);
    setExpandedField(null);
    setNotice(null);
    setTab(next);
  }

  async function handleSaveCore() {
    if (!core || savingCore) return;
    if (!labelDraft.trim()) {
      setNotice({ type: "err", text: "人格名称不能为空" });
      return;
    }
    setSavingCore(true);
    setNotice(null);
    try {
      const updated = await api.updateDailyPersonaCore(personaId, {
        label: labelDraft.trim(),
        ai_persona: aiDraft,
        user_persona: userDraft,
        expected_revision: core.core_revision,
      });
      setCore(updated);
      setLabelDraft(updated.label);
      setAiDraft(updated.ai_persona);
      setUserDraft(updated.user_persona);
      onCoreUpdated(updated);
      setNotice({ type: "ok", text: "已保存，下一轮回复生效" });
    } catch (err) {
      const msg = err instanceof Error ? err.message : "保存核心人格失败";
      setNotice({ type: "err", text: msg });
    } finally {
      setSavingCore(false);
    }
  }

  function handleDiscardCore() {
    if (!core) return;
    setLabelDraft(core.label);
    setAiDraft(core.ai_persona);
    setUserDraft(core.user_persona);
    setNotice(null);
  }

  async function openEditBlock(summary: WorldbookBlockSummary) {
    setNotice(null);
    setExpandedField(null);
    const seq = blocksSeq.current;
    try {
      const detail = await api.getWorldbookBlock(personaId, summary.id);
      if (blocksSeq.current !== seq) return;
      setEditing({
        isNew: false,
        id: detail.id,
        revision: detail.revision,
        title: detail.title,
        content: detail.content,
        mode: detail.mode,
        origTitle: detail.title,
        origContent: detail.content,
        origMode: detail.mode,
      });
    } catch (err) {
      setNotice({ type: "err", text: err instanceof Error ? err.message : "读取提示词块失败" });
    }
  }

  function openNewBlock() {
    setNotice(null);
    setExpandedField(null);
    setEditing({
      isNew: true,
      idempotencyKey: newIdemKey(),
      title: "",
      content: "",
      mode: "active",
      origTitle: "",
      origContent: "",
      origMode: "active",
    });
  }

  async function handleSaveBlock() {
    if (!editing || savingBlock) return;
    if (!editing.title.trim()) {
      setNotice({ type: "err", text: "标题不能为空" });
      return;
    }
    if (!editing.content.trim()) {
      setNotice({ type: "err", text: "正文不能为空" });
      return;
    }
    setSavingBlock(true);
    setNotice(null);
    try {
      if (editing.isNew) {
        await api.createWorldbookBlock(personaId, {
          title: editing.title.trim(),
          content: editing.content,
          mode: editing.mode,
          idempotency_key: editing.idempotencyKey,
        });
      } else if (editing.id && editing.revision !== undefined) {
        await api.updateWorldbookBlock(personaId, editing.id, {
          title: editing.title.trim(),
          content: editing.content,
          mode: editing.mode,
          expected_revision: editing.revision,
        });
      }
      setEditing(null);
      setExpandedField(null);
      setNotice({ type: "ok", text: "已保存，下一轮回复生效" });
      await loadBlocks(personaId, modeFilter, offset, blocksSeq.current);
    } catch (err) {
      const msg = err instanceof Error ? err.message : "保存失败，请核对后重试";
      setNotice({ type: "err", text: msg });
    } finally {
      setSavingBlock(false);
    }
  }

  async function handleQuickModeChange(item: WorldbookBlockSummary, nextMode: WorldbookMode) {
    if (nextMode === item.mode || busyBlockId) return;
    setBusyBlockId(item.id);
    setNotice(null);
    try {
      await api.updateWorldbookBlock(personaId, item.id, {
        mode: nextMode,
        expected_revision: item.revision,
      });
      setNotice({ type: "ok", text: "已切换生效方式，下一轮回复生效" });
      await loadBlocks(personaId, modeFilter, offset, blocksSeq.current);
    } catch (err) {
      setNotice({ type: "err", text: err instanceof Error ? err.message : "切换失败，已保留原状态" });
      await loadBlocks(personaId, modeFilter, offset, blocksSeq.current);
    } finally {
      setBusyBlockId(null);
    }
  }

  async function handleMove(item: WorldbookBlockSummary, direction: "up" | "down") {
    if (busyBlockId) return;
    setBusyBlockId(item.id);
    setNotice(null);
    try {
      await api.moveWorldbookBlock(personaId, item.id, {
        direction,
        expected_revision: item.revision,
      });
      await loadBlocks(personaId, modeFilter, offset, blocksSeq.current);
    } catch (err) {
      setNotice({ type: "err", text: err instanceof Error ? err.message : "调整顺序失败，请核对列表" });
      await loadBlocks(personaId, modeFilter, offset, blocksSeq.current);
    } finally {
      setBusyBlockId(null);
    }
  }

  async function handleDeleteBlock() {
    if (!editing || editing.isNew || !editing.id || editing.revision === undefined || savingBlock) return;
    if (!editing.confirmDelete) {
      setEditing({ ...editing, confirmDelete: true });
      return;
    }
    setSavingBlock(true);
    setNotice(null);
    try {
      await api.deleteWorldbookBlock(personaId, editing.id, editing.revision);
      setEditing(null);
      setExpandedField(null);
      setNotice({ type: "ok", text: "已删除，下一轮回复生效" });
      const nextOffset = listData && listData.blocks.length === 1 && offset > 0 ? Math.max(0, offset - 20) : offset;
      setOffset(nextOffset);
      await loadBlocks(personaId, modeFilter, nextOffset, blocksSeq.current);
    } catch (err) {
      setNotice({ type: "err", text: err instanceof Error ? err.message : "删除失败，请刷新核对" });
    } finally {
      setSavingBlock(false);
    }
  }

  if (editing) {
    const blockExpanded = expandedField === "block";
    return (
      <div className="wb-panel">
        <div className="wb-editor-head">
          <button
            type="button"
            className="wb-btn wb-btn--ghost"
            disabled={savingBlock}
            onClick={() => {
              if (confirmDiscardIfNeeded()) {
                setEditing(null);
                setExpandedField(null);
                setNotice(null);
              }
            }}
          >
            取消
          </button>
          <strong className="wb-editor-title">{editing.isNew ? "新建提示词块" : "编辑提示词块"}</strong>
          <button
            type="button"
            className="wb-btn wb-btn--primary"
            disabled={savingBlock}
            onClick={() => void handleSaveBlock()}
          >
            {savingBlock ? "保存中…" : "保存"}
          </button>
        </div>

        {notice && (
          <div className={`wb-notice wb-notice--${notice.type}`}>{notice.text}</div>
        )}

        <div className="wb-scroll">
          <div className="wb-section-card">
            <div className="wb-field">
              <div className="wb-field-head">
                <label htmlFor="wb-block-title">标题</label>
                <span className="wb-count">{editing.title.length} / 80</span>
              </div>
              <input
                id="wb-block-title"
                className="wb-input"
                maxLength={80}
                value={editing.title}
                onChange={(e) => setEditing({ ...editing, title: e.target.value })}
                placeholder="例如：说话习惯与称呼约定"
              />
            </div>

            <div className="wb-field">
              <div className="wb-field-head">
                <label htmlFor="wb-block-mode">生效方式</label>
              </div>
              <select
                id="wb-block-mode"
                className="wb-select"
                value={editing.mode}
                onChange={(e) => setEditing({ ...editing, mode: e.target.value as WorldbookMode })}
              >
                <option value="active">常驻启用（每轮自动注入稳定前缀）</option>
                <option value="on_demand">按需读取（仅模型主动查询目录后读取）</option>
                <option value="disabled">已停用（不注入、模型不可见）</option>
              </select>
            </div>
          </div>

          <div className="wb-section-card">
            <div className="wb-field">
              <div className="wb-field-head">
                <label htmlFor="wb-block-content">正文</label>
                <div className="wb-field-tools">
                  <span className="wb-count">{editing.content.length} / 5000</span>
                  <button
                    type="button"
                    className="wb-expand-btn"
                    onClick={() => setExpandedField(blockExpanded ? null : "block")}
                  >
                    {blockExpanded ? "收起" : "展开阅读"}
                  </button>
                </div>
              </div>
              <textarea
                id="wb-block-content"
                className={`wb-textarea${blockExpanded ? " wb-textarea--expanded" : ""}`}
                rows={blockExpanded ? 16 : 9}
                maxLength={5000}
                value={editing.content}
                onChange={(e) => setEditing({ ...editing, content: e.target.value })}
                placeholder="输入补充提示词或背景设定…"
              />
            </div>
          </div>

          {!editing.isNew && (
            <div className="wb-danger-zone">
              <button
                type="button"
                className="wb-btn wb-btn--danger"
                disabled={savingBlock}
                onClick={() => void handleDeleteBlock()}
              >
                {editing.confirmDelete ? "再次点击确认删除此提示词块" : "删除此块"}
              </button>
            </div>
          )}
        </div>
      </div>
    );
  }

  return (
    <div className="wb-panel">
      <div className="wb-top-bar">
        <div className="wb-tabs" role="tablist" aria-label="世界书分区">
          <button
            type="button"
            role="tab"
            className="wb-tab"
            aria-selected={tab === "core"}
            onClick={() => handleSwitchTab("core")}
          >
            核心人格
          </button>
          <button
            type="button"
            role="tab"
            className="wb-tab"
            aria-selected={tab === "blocks"}
            onClick={() => handleSwitchTab("blocks")}
          >
            自定义提示词
            <span className="wb-badge">{listData?.active_count ?? 0}</span>
          </button>
        </div>

        {tab === "blocks" && (
          <button
            type="button"
            className="wb-btn wb-btn--primary wb-new-btn"
            onClick={openNewBlock}
          >
            <span className="wb-new-label-full">+ 新建提示词块</span>
            <span className="wb-new-label-short">+ 新建</span>
          </button>
        )}
      </div>

      {notice && (
        <div className={`wb-notice wb-notice--${notice.type}`}>{notice.text}</div>
      )}

      {tab === "core" && (
        <>
          <div className="wb-scroll">
            <div className="wb-section-card">
              <div className="wb-field">
                <div className="wb-field-head">
                  <label htmlFor="wb-core-label">人格名称</label>
                  <span className="wb-count">{labelDraft.length} / 120</span>
                </div>
                <input
                  id="wb-core-label"
                  className="wb-input"
                  maxLength={120}
                  value={labelDraft}
                  onChange={(e) => setLabelDraft(e.target.value)}
                />
              </div>
            </div>

            <div className="wb-section-card">
              <div className="wb-field">
                <div className="wb-field-head">
                  <label htmlFor="wb-core-ai">AI 核心人设</label>
                  <div className="wb-field-tools">
                    <span className="wb-count">{aiDraft.length} / 12000</span>
                    <button
                      type="button"
                      className="wb-expand-btn"
                      onClick={() => setExpandedField(expandedField === "ai" ? null : "ai")}
                    >
                      {expandedField === "ai" ? "收起" : "展开阅读"}
                    </button>
                  </div>
                </div>
                <textarea
                  id="wb-core-ai"
                  className={`wb-textarea wb-textarea--core${expandedField === "ai" ? " wb-textarea--expanded" : ""}`}
                  rows={expandedField === "ai" ? 18 : 9}
                  maxLength={12000}
                  value={aiDraft}
                  onChange={(e) => setAiDraft(e.target.value)}
                  placeholder="描述 TA 的身份、性格、说话方式与关系底色…"
                />
              </div>
            </div>

            <div className="wb-section-card">
              <div className="wb-field">
                <div className="wb-field-head">
                  <label htmlFor="wb-core-user">用户资料</label>
                  <div className="wb-field-tools">
                    <span className="wb-count">{userDraft.length} / 6000</span>
                    <button
                      type="button"
                      className="wb-expand-btn"
                      onClick={() => setExpandedField(expandedField === "user" ? null : "user")}
                    >
                      {expandedField === "user" ? "收起" : "展开阅读"}
                    </button>
                  </div>
                </div>
                <textarea
                  id="wb-core-user"
                  className={`wb-textarea${expandedField === "user" ? " wb-textarea--expanded" : ""}`}
                  rows={expandedField === "user" ? 14 : 6}
                  maxLength={6000}
                  value={userDraft}
                  onChange={(e) => setUserDraft(e.target.value)}
                  placeholder="你的称呼、基本背景与相处习惯…"
                />
              </div>
            </div>
          </div>

          {coreDirty && (
            <div className="wb-sticky-bar">
              <span>有未保存修改</span>
              <div className="wb-bar-actions">
                <button type="button" className="wb-btn" disabled={savingCore} onClick={handleDiscardCore}>
                  放弃
                </button>
                <button
                  type="button"
                  className="wb-btn wb-btn--primary"
                  disabled={savingCore}
                  onClick={() => void handleSaveCore()}
                >
                  {savingCore ? "保存中…" : "保存"}
                </button>
              </div>
            </div>
          )}
        </>
      )}

      {tab === "blocks" && (
        <>
          <div className="wb-toolbar">
            <div className="wb-filters" role="group" aria-label="按生效方式筛选">
              {([
                ["all", `全部 (${listData?.total_all ?? 0})`],
                ["active", `常驻启用 (${listData?.active_count ?? 0})`],
                ["on_demand", `按需读取 (${listData?.on_demand_count ?? 0})`],
                ["disabled", `已停用 (${listData?.disabled_count ?? 0})`],
              ] as const).map(([key, label]) => (
                <button
                  key={key}
                  type="button"
                  className="wb-filter-pill"
                  aria-pressed={modeFilter === key}
                  onClick={() => {
                    setModeFilter(key);
                    setOffset(0);
                  }}
                >
                  {label}
                </button>
              ))}
            </div>
          </div>

          <div className="wb-scroll">
            {modeFilter !== "all" && (
              <p className="wb-hint">当前处于筛选视图，请切换到「全部」后调整全局顺序。</p>
            )}
            {listData && listData.total_all > 0 && listData.active_count === 0 && (
              <p className="wb-hint">当前没有常驻启用（active）的自定义提示词块。</p>
            )}
            {loadingBlocks && !listData ? (
              <div className="wb-empty">加载中…</div>
            ) : !listData || listData.blocks.length === 0 ? (
              <div className="wb-empty">
                {listData?.total_all === 0
                  ? "还没有自定义提示词块，点击右上角「+ 新建」添加。"
                  : "当前筛选下没有匹配的条目。"}
              </div>
            ) : (
              <div className="wb-cards">
                {listData.blocks.map((item) => (
                  <div
                    key={item.id}
                    className={`wb-card wb-card--${item.mode}`}
                    role="button"
                    tabIndex={0}
                    onClick={() => void openEditBlock(item)}
                    onKeyDown={(e) => {
                      if (e.key === "Enter" || e.key === " ") {
                        e.preventDefault();
                        void openEditBlock(item);
                      }
                    }}
                  >
                    <div className="wb-card-top">
                      <span className="wb-card-title">{item.title}</span>
                      <div className="wb-card-meta">
                        <span className={`wb-mode-tag wb-mode-tag--${item.mode}`}>
                          {MODE_LABELS[item.mode]}
                        </span>
                        <span className="wb-count">{item.char_count} 字</span>
                      </div>
                    </div>
                    <p className="wb-card-preview">{item.preview}</p>
                    <div
                      className="wb-card-controls"
                      onClick={(e) => e.stopPropagation()}
                    >
                      <select
                        aria-label={`${item.title} 生效方式`}
                        className="wb-select"
                        value={item.mode}
                        disabled={busyBlockId === item.id}
                        onChange={(e) =>
                          void handleQuickModeChange(item, e.target.value as WorldbookMode)
                        }
                      >
                        <option value="active">{MODE_LABELS.active}</option>
                        <option value="on_demand">{MODE_LABELS.on_demand}</option>
                        <option value="disabled">{MODE_LABELS.disabled}</option>
                      </select>

                      <div className="wb-move-group">
                        <button
                          type="button"
                          className="wb-move-btn"
                          aria-label={`上移 ${item.title}`}
                          title={modeFilter === "all" ? "上移" : "切换到全部后调整顺序"}
                          disabled={modeFilter !== "all" || !item.can_move_up || busyBlockId === item.id}
                          onClick={() => void handleMove(item, "up")}
                        >
                          ↑
                        </button>
                        <button
                          type="button"
                          className="wb-move-btn"
                          aria-label={`下移 ${item.title}`}
                          title={modeFilter === "all" ? "下移" : "切换到全部后调整顺序"}
                          disabled={modeFilter !== "all" || !item.can_move_down || busyBlockId === item.id}
                          onClick={() => void handleMove(item, "down")}
                        >
                          ↓
                        </button>
                      </div>
                    </div>
                  </div>
                ))}
              </div>
            )}

            {listData && listData.total > listData.limit && (
              <div className="wb-pagination">
                <button
                  type="button"
                  className="wb-btn"
                  disabled={offset === 0 || loadingBlocks}
                  onClick={() => setOffset(Math.max(0, offset - listData.limit))}
                >
                  上一页
                </button>
                <span>
                  第 {Math.floor(offset / listData.limit) + 1} /{" "}
                  {Math.ceil(listData.total / listData.limit)} 页
                </span>
                <button
                  type="button"
                  className="wb-btn"
                  disabled={!listData.has_more || loadingBlocks}
                  onClick={() => setOffset(listData.next_offset)}
                >
                  下一页
                </button>
              </div>
            )}
          </div>
        </>
      )}
    </div>
  );
}
