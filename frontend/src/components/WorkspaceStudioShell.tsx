import { useCallback, useEffect, useRef, useState } from "react";
import { listDailyPersonas } from "../api/personas";
import type { DailyPersona } from "../api/personas";
import {
  getPersonaStudioControls,
  getStudioCodexCatalog,
  getStudioCreation,
  issueVersionViewTicket,
  listStudioCreations,
  listStudioFiles,
  interruptStudioCodex,
  previewStudioCreation,
  readStudioCodexChat,
  readStudioFile,
  setStudioVisibility,
  updatePersonaStudioControls,
} from "../api/studio";
import type { PersonaStudioControls, StudioCodexCatalog, StudioCodexChat, StudioCreation, ViewTicket } from "../api/studio";
import { errorMessage } from "../format";
import { invalidateStudioShareCard } from "./StudioShareCard";
import "./WorkspaceShells.css";

type StudioTab = "preview" | "codex" | "files" | "versions";

const TAB_LABELS: { id: StudioTab; label: string }[] = [
  { id: "preview", label: "预览" },
  { id: "codex", label: "Codex 对话" },
  { id: "files", label: "文件" },
  { id: "versions", label: "版本" },
];

function formatLocalTime(iso: string | null | undefined): string {
  if (!iso) return "";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleString("zh-CN", { hour12: false });
}

export default function WorkspaceStudioShell({
  initialPersonaId,
  initialCreationId,
}: {
  initialPersonaId?: string;
  initialCreationId?: string;
} = {}) {
  const [personas, setPersonas] = useState<DailyPersona[]>([]);
  const [personaId, setPersonaId] = useState<string>(initialPersonaId || "");
  const [controls, setControls] = useState<PersonaStudioControls | null>(null);
  const [controlsError, setControlsError] = useState<string | null>(null);
  const [togglingEnabled, setTogglingEnabled] = useState<"pausing" | "resuming" | null>(null);
  const [savingLimit, setSavingLimit] = useState(false);
  const [limitDraft, setLimitDraft] = useState<string>("3");
  const [catalog, setCatalog] = useState<StudioCodexCatalog | null>(null);
  const [loadingCatalog, setLoadingCatalog] = useState(false);
  const [modelDraft, setModelDraft] = useState<string>("");
  const [effortDraft, setEffortDraft] = useState<string>("");
  const [savingModelConfig, setSavingModelConfig] = useState(false);
  const [interruptingTurnId, setInterruptingTurnId] = useState<string | null>(null);
  const [creations, setCreations] = useState<StudioCreation[]>([]);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [detail, setDetail] = useState<StudioCreation | null>(null);
  const [files, setFiles] = useState<{ path: string; size: number }[]>([]);
  const [activeFile, setActiveFile] = useState<{ path: string; content: string; encoding: string } | null>(null);
  const [ticket, setTicket] = useState<ViewTicket | null>(null);
  const [codexChat, setCodexChat] = useState<StudioCodexChat | null>(null);
  const [codexQuery, setCodexQuery] = useState("");
  const [previewMode, setPreviewMode] = useState<"desktop" | "mobile">("desktop");
  const [collapsed, setCollapsed] = useState(false);
  const [mobileDetail, setMobileDetail] = useState(false);
  const [activeTab, setActiveTab] = useState<StudioTab>("preview");
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);

  const personaIdRef = useRef(personaId);
  personaIdRef.current = personaId;
  const selectedIdRef = useRef(selectedId);
  selectedIdRef.current = selectedId;
  const listSeqRef = useRef(0);
  const detailSeqRef = useRef(0);
  const fileSeqRef = useRef(0);
  const chatSeqRef = useRef(0);
  const controlsSeqRef = useRef(0);
  const controlsInFlightRef = useRef(false);
  const controlsInitializedRef = useRef(false);
  const limitDirtyRef = useRef(false);
  const modelDirtyRef = useRef(false);
  const pendingCreationRef = useRef<string | undefined>(initialCreationId);

  const detailMatched = Boolean(selectedId && detail && detail.id === selectedId);

  useEffect(() => {
    if (initialPersonaId) {
      setPersonaId(initialPersonaId);
    }
    if (initialCreationId) {
      pendingCreationRef.current = initialCreationId;
    }
  }, [initialPersonaId, initialCreationId]);

  useEffect(() => {
    let active = true;
    listDailyPersonas()
      .then((items) => {
        if (!active) return;
        setPersonas(items);
        if (items.length > 0) {
          setPersonaId((prev) => {
            if (prev && items.some((p) => p.id === prev)) return prev;
            if (initialPersonaId && items.some((p) => p.id === initialPersonaId)) return initialPersonaId;
            return items[0].id;
          });
        }
      })
      .catch(() => {});
    return () => { active = false; };
  }, [initialPersonaId]);

  const loadControls = useCallback(async (pid: string, opts?: { resetDrafts?: boolean; background?: boolean }) => {
    if (!pid) { setControls(null); setControlsError(null); return; }
    if (opts?.background && controlsInFlightRef.current) return;
    const seq = ++controlsSeqRef.current;
    controlsInFlightRef.current = true;
    try {
      const res = await getPersonaStudioControls(pid);
      if (personaIdRef.current !== pid || controlsSeqRef.current !== seq) return;
      const shouldReset = Boolean(opts?.resetDrafts) || !controlsInitializedRef.current;
      controlsInitializedRef.current = true;
      setControls(res);
      setControlsError(null);
      if (shouldReset || !limitDirtyRef.current) {
        setLimitDraft(String(res.daily_limit));
        limitDirtyRef.current = false;
      }
      if (shouldReset || !modelDirtyRef.current) {
        setModelDraft(res.codex_model || "");
        setEffortDraft(res.codex_reasoning_effort || "");
        modelDirtyRef.current = false;
      }
    } catch (err) {
      if (personaIdRef.current !== pid || controlsSeqRef.current !== seq) return;
      setControls(null);
      setControlsError(errorMessage(err));
    } finally {
      if (controlsSeqRef.current === seq) controlsInFlightRef.current = false;
    }
  }, []);

  const loadCreations = useCallback(async (pid: string) => {
    const seq = ++listSeqRef.current;
    if (!pid) { setCreations([]); return; }
    try {
      const res = await listStudioCreations(pid);
      if (personaIdRef.current !== pid || listSeqRef.current !== seq) return;
      setCreations(res.creations);
      if (pendingCreationRef.current && res.creations.some((c) => c.id === pendingCreationRef.current)) {
        const targetCid = pendingCreationRef.current;
        pendingCreationRef.current = undefined;
        setSelectedId(targetCid);
        setMobileDetail(true);
      }
    } catch (err) {
      if (personaIdRef.current !== pid || listSeqRef.current !== seq) return;
      setNotice(errorMessage(err));
    }
  }, []);

  useEffect(() => {
    setCreations([]);
    setSelectedId(null);
    setDetail(null);
    setFiles([]);
    setActiveFile(null);
    setTicket(null);
    setCodexChat(null);
    loadedVersionRef.current = null;
    if (settleTimerRef.current !== null) {
      window.clearTimeout(settleTimerRef.current);
      settleTimerRef.current = null;
    }
    controlsSeqRef.current += 1;
    controlsInFlightRef.current = false;
    controlsInitializedRef.current = false;
    limitDirtyRef.current = false;
    modelDirtyRef.current = false;
    setControls(null);
    setControlsError(null);
    setTogglingEnabled(null);
    setSavingLimit(false);
    setModelDraft("");
    setEffortDraft("");
    setSavingModelConfig(false);
    setInterruptingTurnId(null);
    void loadCreations(personaId);
    void loadControls(personaId, { resetDrafts: true });
  }, [personaId, loadCreations, loadControls]);

  const loadDetail = useCallback(async (cid: string) => {
    const seq = ++detailSeqRef.current;
    const pid = personaIdRef.current;
    try {
      const [d, f, chat] = await Promise.all([getStudioCreation(cid), listStudioFiles(cid), readStudioCodexChat(cid)]);
      if (selectedIdRef.current !== cid || personaIdRef.current !== pid || detailSeqRef.current !== seq) return;
      setDetail(d);
      setFiles(f.files);
      setCodexChat(chat);
      setActiveFile(null);
      const vid = d.latest_version_id || d.published_version_id;
      if (vid) {
        try {
          const nextTicket = await issueVersionViewTicket(cid, vid);
          if (selectedIdRef.current !== cid || personaIdRef.current !== pid || detailSeqRef.current !== seq) return;
          setTicket(nextTicket);
          loadedVersionRef.current = vid;
        } catch {
          if (selectedIdRef.current !== cid || personaIdRef.current !== pid || detailSeqRef.current !== seq) return;
          setTicket(null);
          loadedVersionRef.current = null;
        }
      } else {
        setTicket(null);
        loadedVersionRef.current = null;
      }
    } catch (err) {
      if (selectedIdRef.current !== cid || personaIdRef.current !== pid || detailSeqRef.current !== seq) return;
      setNotice(errorMessage(err));
    }
  }, []);

  useEffect(() => {
    // Invalidate stale detail immediately on selection change so actions can never target wrong creation
    setDetail(null);
    setFiles([]);
    setActiveFile(null);
    setTicket(null);
    setCodexChat(null);
    if (selectedId) {
      void loadDetail(selectedId);
    } else {
      detailSeqRef.current += 1;
      fileSeqRef.current += 1;
      chatSeqRef.current += 1;
    }
  }, [selectedId, loadDetail]);

  const loadCodexChat = useCallback(async (cid: string, query: string, beforeSeq?: number) => {
    const seq = ++chatSeqRef.current;
    try {
      const chat = await readStudioCodexChat(cid, beforeSeq ? { q: query, before_seq: beforeSeq } : { q: query });
      if (selectedIdRef.current !== cid || chatSeqRef.current !== seq) return;
      if (beforeSeq) {
        setCodexChat((prev) => {
          if (!prev || prev.creation_id !== cid) return chat;
          const existingIds = new Set(prev.turns.map((t) => t.id));
          const prepended = chat.turns.filter((t) => !existingIds.has(t.id));
          return {
            ...chat,
            turns: [...prepended, ...prev.turns],
            newest_seq: prev.newest_seq ?? chat.newest_seq,
          };
        });
      } else {
        setCodexChat(chat);
      }
    } catch (err) {
      if (selectedIdRef.current !== cid || chatSeqRef.current !== seq) return;
      setNotice(errorMessage(err));
    }
  }, []);

  const detailRef = useRef(detail);
  detailRef.current = detail;
  const codexChatRef = useRef(codexChat);
  codexChatRef.current = codexChat;
  const codexQueryRef = useRef(codexQuery);
  codexQueryRef.current = codexQuery;
  const loadedVersionRef = useRef<string | null>(null);
  const settleTimerRef = useRef<number | null>(null);

  // R8 + #7: Lightweight incremental poll while running — decouples chat vs files/ticket and
  // schedules bounded settle retries (up to 3x) if a terminal refresh partially fails!
  const pollRunningState = useCallback(async (cid: string, retryAttempt = 0) => {
    let nextDetail: StudioCreation | null = null;
    try {
      nextDetail = await getStudioCreation(cid);
      if (selectedIdRef.current !== cid) return;
      setDetail(nextDetail);
    } catch {
      // Detail fetch failed transiently; if we were in a settle retry, keep bounded retry going
      if (retryAttempt > 0 && retryAttempt < 3 && selectedIdRef.current === cid) {
        settleTimerRef.current = window.setTimeout(() => {
          if (selectedIdRef.current === cid) void pollRunningState(cid, retryAttempt + 1);
        }, 1500 * (retryAttempt + 1));
      }
      return;
    }

    let needsSettleRetry = false;

    // 1. Independently refresh incremental chat turns (failure NEVER blocks files/ticket update!)
    const curChat = codexChatRef.current;
    const curQuery = codexQueryRef.current;
    if (!curQuery.trim()) {
      try {
        const afterTurn = curChat?.newest_seq ? Math.max(0, curChat.newest_seq - 1) : undefined;
        const inc = await readStudioCodexChat(
          cid,
          afterTurn !== undefined ? { after_turn_seq: afterTurn, limit: 30 } : { limit: 30 },
        );
        if (selectedIdRef.current !== cid) return;
        setCodexChat((prev) => {
          if (!prev || prev.creation_id !== cid) return inc;
          const byId = new Map(prev.turns.map((t) => [t.id, t]));
          for (const t of inc.turns) byId.set(t.id, t);
          const merged = Array.from(byId.values()).sort((a, b) => a.seq - b.seq);
          return {
            ...prev,
            active_thread_id: inc.active_thread_id,
            thread_generation: inc.thread_generation,
            delegation_status: inc.delegation_status,
            has_handoff: inc.has_handoff,
            threads: inc.threads,
            total: Math.max(prev.total, inc.total),
            newest_seq: inc.newest_seq ?? prev.newest_seq,
            turns: merged,
          };
        });
      } catch {
        needsSettleRetry = true;
      }
    }

    // 2. Independently refresh files & preview ticket whenever a new version has not been loaded yet
    const nextVid = nextDetail.latest_version_id || nextDetail.published_version_id || null;
    if (nextVid && nextVid !== loadedVersionRef.current) {
      let filesOk = false;
      let ticketOk = false;
      try {
        const f = await listStudioFiles(cid);
        if (selectedIdRef.current !== cid) return;
        setFiles(f.files);
        filesOk = true;
      } catch {
        needsSettleRetry = true;
      }
      try {
        const nextTicket = await issueVersionViewTicket(cid, nextVid);
        if (selectedIdRef.current !== cid) return;
        setTicket(nextTicket);
        ticketOk = true;
      } catch {
        needsSettleRetry = true;
      }
      if (filesOk && ticketOk) {
        loadedVersionRef.current = nextVid;
      }
    }

    // 3. If delegation just reached a terminal state and any sub-request failed, retry up to 3 times
    const isStillRunning =
      nextDetail.delegation_status === "running" || nextDetail.delegation_status === "queued";
    if (!isStillRunning && needsSettleRetry && retryAttempt < 3 && selectedIdRef.current === cid) {
      if (settleTimerRef.current !== null) window.clearTimeout(settleTimerRef.current);
      settleTimerRef.current = window.setTimeout(() => {
        if (selectedIdRef.current === cid) void pollRunningState(cid, retryAttempt + 1);
      }, 1500 * (retryAttempt + 1));
    }
  }, []);

  useEffect(() => {
    if (!selectedId || !detailMatched) return;
    if (detail?.delegation_status !== "running" && detail?.delegation_status !== "queued") return;
    const cid = selectedId;
    const timer = window.setInterval(() => {
      if (selectedIdRef.current !== cid) return;
      void pollRunningState(cid);
    }, 3000);
    return () => window.clearInterval(timer);
  }, [selectedId, detailMatched, detail?.delegation_status, pollRunningState]);

  const handleOpenFile = async (relPath: string) => {
    const cid = selectedIdRef.current;
    if (!cid || !detailMatched) return;
    const seq = ++fileSeqRef.current;
    try {
      const res = await readStudioFile(cid, relPath);
      if (selectedIdRef.current !== cid || fileSeqRef.current !== seq) return;
      setActiveFile(res);
    } catch (err) {
      if (selectedIdRef.current !== cid || fileSeqRef.current !== seq) return;
      setNotice(errorMessage(err));
    }
  };

  const handleTriggerPreview = async () => {
    if (!selectedId || !detailMatched) return;
    const cid = selectedId;
    const pid = personaIdRef.current;
    setBusy(true);
    setNotice(null);
    try {
      const res = await previewStudioCreation(cid);
      if (selectedIdRef.current !== cid) return;
      setNotice(res.check_status === "passed" ? "隔离预览与检查通过" : `检查未通过：${res.errors.join("；")}`);
      await loadDetail(cid);
      if (personaIdRef.current === pid) await loadCreations(pid);
    } catch (err) {
      if (selectedIdRef.current !== cid) return;
      setNotice(errorMessage(err));
    } finally {
      setBusy(false);
    }
  };

  const handleEmergencyUnpublish = async () => {
    if (!selectedId || !detailMatched) return;
    const cid = selectedId;
    const pid = personaIdRef.current;
    setBusy(true);
    try {
      await setStudioVisibility(cid, "unpublish", { actor: "owner", reason: "用户在工作室紧急撤下" });
      invalidateStudioShareCard(cid);
      if (selectedIdRef.current !== cid) return;
      setNotice("已紧急撤下该作品展示（文件和对话已保留）");
      await loadDetail(cid);
      if (personaIdRef.current === pid) await loadCreations(pid);
    } catch (err) {
      if (selectedIdRef.current !== cid) return;
      setNotice(errorMessage(err));
    } finally {
      setBusy(false);
    }
  };

  const handleRollback = async (versionId: string) => {
    if (!selectedId || !detailMatched) return;
    const cid = selectedId;
    const pid = personaIdRef.current;
    setBusy(true);
    try {
      await setStudioVisibility(cid, "rollback", { version_id: versionId, actor: "owner", reason: "用户在工作室回退展示版本" });
      invalidateStudioShareCard(cid);
      if (selectedIdRef.current !== cid) return;
      setNotice("已回退展示版本");
      await loadDetail(cid);
      if (personaIdRef.current === pid) await loadCreations(pid);
    } catch (err) {
      if (selectedIdRef.current !== cid) return;
      setNotice(errorMessage(err));
    } finally {
      setBusy(false);
    }
  };

  const handleToggleStudioEnabled = async (nextEnabled: boolean) => {
    const pid = personaIdRef.current;
    if (!pid || togglingEnabled) return;
    setTogglingEnabled(nextEnabled ? "resuming" : "pausing");
    setNotice(null);
    try {
      const updated = await updatePersonaStudioControls(pid, { enabled: nextEnabled });
      if (personaIdRef.current !== pid) return;
      controlsSeqRef.current += 1;
      controlsInFlightRef.current = false;
      setControls(updated);
      setControlsError(null);
      if (!limitDirtyRef.current) setLimitDraft(String(updated.daily_limit));
      setNotice(nextEnabled ? "已恢复该人格的自主创作" : "已暂停该人格的自主创作（已有运行任务可安全结束）");
    } catch (err) {
      if (personaIdRef.current !== pid) return;
      setNotice((nextEnabled ? "恢复未生效：" : "暂停未生效：") + errorMessage(err));
      void loadControls(pid);
    } finally {
      if (personaIdRef.current === pid) setTogglingEnabled(null);
    }
  };

  const handleSaveDailyLimit = async () => {
    const pid = personaIdRef.current;
    if (!pid || savingLimit) return;
    const parsed = Number(limitDraft);
    if (!Number.isInteger(parsed) || parsed < 1 || parsed > 10) {
      setNotice("每日 Codex 委托次数上限必须是 1～10 的整数");
      if (controls) setLimitDraft(String(controls.daily_limit));
      return;
    }
    setSavingLimit(true);
    setNotice(null);
    try {
      // Only submit daily_delegation_limit — NEVER send stale enabled state!
      const updated = await updatePersonaStudioControls(pid, { daily_delegation_limit: parsed });
      if (personaIdRef.current !== pid) return;
      controlsSeqRef.current += 1;
      controlsInFlightRef.current = false;
      limitDirtyRef.current = false;
      setControls(updated);
      setControlsError(null);
      setLimitDraft(String(updated.daily_limit));
      setNotice(`已保存每日 Codex 委托上限：${updated.daily_limit} 次（${updated.quota_summary}）`);
    } catch (err) {
      if (personaIdRef.current !== pid) return;
      setNotice("额度保存失败：" + errorMessage(err));
      if (controls) setLimitDraft(String(controls.daily_limit));
      void loadControls(pid);
    } finally {
      if (personaIdRef.current === pid) setSavingLimit(false);
    }
  };

  const loadCatalog = useCallback(async (refresh = false) => {
    setLoadingCatalog(true);
    try {
      const cat = await getStudioCodexCatalog(refresh);
      setCatalog(cat);
    } catch (err) {
      setCatalog({ available: false, models: [], error: errorMessage(err) });
    } finally {
      setLoadingCatalog(false);
    }
  }, []);

  useEffect(() => {
    void loadCatalog(false);
  }, [loadCatalog]);

  const selectedCatalogModel = catalog?.models.find((m) => m.id === modelDraft) || null;
  const availableEfforts = selectedCatalogModel?.reasoning_efforts || [];

  const handleSaveModelConfig = async () => {
    const pid = personaIdRef.current;
    if (!pid || savingModelConfig) return;
    if (!modelDraft || !effortDraft) {
      setNotice("请同时选择 Codex 执行模型与思考等级后再保存");
      return;
    }
    setSavingModelConfig(true);
    setNotice(null);
    try {
      // Only submit codex_model & codex_reasoning_effort — NEVER touch enabled or quota!
      const updated = await updatePersonaStudioControls(pid, {
        codex_model: modelDraft,
        codex_reasoning_effort: effortDraft,
      });
      if (personaIdRef.current !== pid) return;
      controlsSeqRef.current += 1;
      controlsInFlightRef.current = false;
      modelDirtyRef.current = false;
      setControls(updated);
      setControlsError(null);
      setModelDraft(updated.codex_model || "");
      setEffortDraft(updated.codex_reasoning_effort || "");
      setNotice(`已保存该人格的 Codex 执行配置：${updated.codex_model} · ${updated.codex_reasoning_effort}`);
    } catch (err) {
      if (personaIdRef.current !== pid) return;
      setNotice("执行配置保存失败：" + errorMessage(err));
      void loadControls(pid);
    } finally {
      if (personaIdRef.current === pid) setSavingModelConfig(false);
    }
  };

  const handleInterruptRunningTask = async (targetCreationId: string, targetTurnId: string) => {
    const pid = personaIdRef.current;
    if (!pid || !targetCreationId || !targetTurnId || interruptingTurnId) return;
    setInterruptingTurnId(targetTurnId);
    setNotice(null);
    try {
      const res = await interruptStudioCodex(targetCreationId, { personaId: pid, turnId: targetTurnId });
      if (personaIdRef.current !== pid) return;
      if (res.interrupted) {
        setNotice("已发送中断指令，等待任务安全收尾");
      } else if (res.reason === "turn_mismatch") {
        setNotice("目标回合已结束，未影响后续新回合");
      } else {
        setNotice("当前没有运行中的目标任务");
      }
      await loadControls(pid);
      if (selectedIdRef.current === targetCreationId) {
        await loadDetail(targetCreationId);
      }
    } catch (err) {
      if (personaIdRef.current !== pid) return;
      setNotice("中断失败：" + errorMessage(err));
      void loadControls(pid);
    } finally {
      if (personaIdRef.current === pid) setInterruptingTurnId(null);
    }
  };

  // Refresh controls periodically (3s while running, 5s while idle & visible) and on window focus/visibility
  const hasRunningTasks = Boolean(controls && controls.running_task_count > 0);
  useEffect(() => {
    if (!personaId) return;
    const pid = personaId;
    const intervalMs = hasRunningTasks ? 3000 : 5000;
    const timer = window.setInterval(() => {
      if (personaIdRef.current !== pid) return;
      if (typeof document !== "undefined" && document.visibilityState === "hidden") return;
      void loadControls(pid, { resetDrafts: false, background: true });
    }, intervalMs);
    const onFocusOrVisible = () => {
      if (personaIdRef.current !== pid) return;
      if (typeof document !== "undefined" && document.visibilityState === "hidden") return;
      void loadControls(pid, { resetDrafts: false, background: true });
    };
    window.addEventListener("focus", onFocusOrVisible);
    document.addEventListener("visibilitychange", onFocusOrVisible);
    return () => {
      window.clearInterval(timer);
      window.removeEventListener("focus", onFocusOrVisible);
      document.removeEventListener("visibilitychange", onFocusOrVisible);
    };
  }, [personaId, hasRunningTasks, loadControls]);

  const currentPersona = personas.find((p) => p.id === personaId);

  return (
    <div className={`studio-shell${collapsed ? " sidebar-collapsed" : ""}${mobileDetail ? " mobile-detail" : ""}`}>
      {!collapsed && (
        <aside className="studio-sidebar" aria-label="人格工作室项目栏">
          <div className="studio-sidebar-head">
            <h2>人格工作室</h2>
            <button type="button" className="btn tiny ghost" onClick={() => setCollapsed(true)}>收起</button>
          </div>
          <select
            aria-label="选择人格"
            className="studio-persona-select"
            value={personaId}
            onChange={(e) => { setPersonaId(e.target.value); setSelectedId(null); setMobileDetail(false); }}
          >
            {personas.length === 0 ? <option value="">暂无人格</option> : personas.map((p) => (
              <option key={p.id} value={p.id}>{p.label}</option>
            ))}
          </select>

          {personaId && (
            <section className="studio-controls-card" aria-label="人格自主创作控制">
              {controlsError ? (
                <div className="studio-controls-error">
                  <span>控制状态暂不可用</span>
                  <button type="button" className="btn tiny ghost" onClick={() => void loadControls(personaId)}>重试</button>
                </div>
              ) : !controls ? (
                <div className="muted small">正在读取创作控制状态…</div>
              ) : (
                <>
                  <div className="studio-controls-row">
                    <span className={`studio-status-pill ${controls.enabled ? "on" : "off"}`}>
                      {controls.enabled
                        ? "自主创作已开启"
                        : controls.disabled_reason === "auto_failure_guard"
                          ? "已自动关闭"
                          : "自主创作已暂停"}
                    </span>
                    <div style={{ display: "flex", gap: 6, alignItems: "center" }}>
                    <button
                      type="button"
                      className="btn tiny ghost"
                      onClick={() => void loadControls(personaId, { resetDrafts: false })}
                    >
                      刷新状态
                    </button>
                    <button
                      type="button"
                      className={`btn tiny ${controls.enabled ? "ghost" : "primary"}`}
                      disabled={togglingEnabled !== null}
                      onClick={() => void handleToggleStudioEnabled(!controls.enabled)}
                    >
                      {togglingEnabled === "pausing"
                        ? "正在暂停…"
                        : togglingEnabled === "resuming"
                          ? "正在恢复…"
                          : controls.enabled
                            ? "暂停创作"
                            : "恢复自主创作"}
                    </button>
                    </div>
                  </div>

                  <div className="studio-controls-meta">
                    <div>
                      <strong>{controls.quota_summary}</strong>
                      <span className="muted small"> · 重置：{formatLocalTime(controls.reset_at)}</span>
                    </div>
                    <div className="small">
                      委托状态：
                      {(() => {
                        if (!controls.enabled) return controls.block_message || "自主创作已暂停";
                        if (controls.locked && controls.locked_until) {
                          return `委托已锁定至 ${formatLocalTime(controls.locked_until)}`;
                        }
                        if (controls.codex_model && controls.codex_reasoning_effort) {
                          if (catalog && !catalog.available) {
                            return "已指定，等待核验（模型目录不可用）";
                          }
                          if (!catalog) {
                            return controls.codex_config_verified ? "当前可委托" : "已指定，等待核验";
                          }
                          const catModel = catalog.models.find((m) => m.id === controls.codex_model);
                          if (!catModel || !catModel.reasoning_efforts.includes(controls.codex_reasoning_effort)) {
                            return "已保存的执行配置已失效，请重新选择";
                          }
                        }
                        return controls.can_delegate
                          ? "当前可委托"
                          : controls.block_message || "暂不可委托";
                      })()}
                    </div>
                  </div>

                  <div className="studio-controls-limit">
                    <label className="small" htmlFor="studio-daily-limit-input">每日委托上限 (1–10)</label>
                    <div style={{ display: "flex", gap: 6, alignItems: "center" }}>
                      <input
                        id="studio-daily-limit-input"
                        type="number"
                        min={1}
                        max={10}
                        step={1}
                        value={limitDraft}
                        onChange={(e) => { limitDirtyRef.current = true; setLimitDraft(e.target.value); }}
                        style={{ width: 64 }}
                      />
                      <button
                        type="button"
                        className="btn tiny"
                        disabled={savingLimit}
                        onClick={() => void handleSaveDailyLimit()}
                      >
                        {savingLimit ? "保存中…" : "保存额度"}
                      </button>
                    </div>
                  </div>

                  <div className="studio-controls-model" id="studio-codex-model-settings">
                    <div className="studio-controls-row">
                      <span className="small"><strong>Codex 执行配置（无默认值）</strong></span>
                      <button
                        type="button"
                        className="btn tiny ghost"
                        disabled={loadingCatalog}
                        onClick={() => void loadCatalog(true)}
                      >
                        {loadingCatalog ? "刷新中…" : "刷新目录"}
                      </button>
                    </div>
                    {catalog && !catalog.available && (
                      <div className="studio-controls-error">
                        <span>模型目录不可用：{catalog.error || "请检查工作室 Codex 环境"}</span>
                      </div>
                    )}
                    {!controls.codex_config_valid && controls.codex_config_message && (
                      <div className="studio-controls-error">
                        <span>{controls.codex_config_message}</span>
                      </div>
                    )}
                    <label className="small" htmlFor="studio-codex-model-select">Codex 执行模型</label>
                    <select
                      id="studio-codex-model-select"
                      aria-label="Codex 执行模型"
                      value={modelDraft}
                      disabled={!catalog?.available}
                      onChange={(e) => {
                        modelDirtyRef.current = true;
                        setModelDraft(e.target.value);
                        // Switching model MUST clear effort and require explicit re-selection
                        setEffortDraft("");
                      }}
                    >
                      <option value="">请选择</option>
                      {(catalog?.models || []).map((m) => (
                        <option key={m.id} value={m.id}>{m.name} ({m.id})</option>
                      ))}
                    </select>

                    <label className="small" htmlFor="studio-codex-effort-select">思考等级</label>
                    <select
                      id="studio-codex-effort-select"
                      aria-label="思考等级"
                      value={effortDraft}
                      disabled={!catalog?.available || !modelDraft}
                      onChange={(e) => { modelDirtyRef.current = true; setEffortDraft(e.target.value); }}
                    >
                      <option value="">请选择</option>
                      {availableEfforts.map((eff) => (
                        <option key={eff} value={eff}>{eff}</option>
                      ))}
                    </select>

                    <button
                      type="button"
                      className="btn tiny"
                      disabled={savingModelConfig || !catalog?.available || !modelDraft || !effortDraft}
                      onClick={() => void handleSaveModelConfig()}
                    >
                      {savingModelConfig ? "保存中…" : "保存执行配置"}
                    </button>
                  </div>
                </>
              )}
            </section>
          )}

          {creations.length === 0 ? (
            <p className="empty small">{currentPersona ? `${currentPersona.label} 还没有创作项目。` : "请先选择人格。"}</p>
          ) : (
            <ul className="studio-project-list">
              {creations.map((item) => (
                <li key={item.id}>
                  <button
                    type="button"
                    className={`studio-project-item${selectedId === item.id ? " active" : ""}`}
                    onClick={() => { setSelectedId(item.id); setMobileDetail(true); }}
                  >
                    <strong>{item.title}</strong>
                    <span className="muted small">
                      {item.published_version_id ? "展示中" : item.lifecycle_status === "archived" ? "已归档" : "创作中"}
                    </span>
                  </button>
                </li>
              ))}
            </ul>
          )}
        </aside>
      )}

      <main className="studio-main">
        <div className="studio-main-head">
          <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
            {collapsed && <button type="button" className="btn tiny ghost" onClick={() => setCollapsed(false)}>展开项目栏</button>}
            {mobileDetail && <button type="button" className="btn tiny ghost" onClick={() => setMobileDetail(false)}>返回列表</button>}
            <strong>{detail ? detail.title : currentPersona ? `${currentPersona.label} · 工作室` : "人格工作室"}</strong>
            {detail?.published_version_id && (
              <button type="button" className="btn tiny" disabled={busy || !detailMatched} onClick={() => void handleEmergencyUnpublish()}>
                紧急撤下
              </button>
            )}
          </div>
          <div className="studio-subtabs" role="tablist" aria-label="作品视图">
            {TAB_LABELS.map((tab) => (
              <button
                key={tab.id}
                type="button"
                role="tab"
                aria-selected={activeTab === tab.id}
                className={activeTab === tab.id ? "active" : ""}
                onClick={() => setActiveTab(tab.id)}
              >
                {tab.label}
              </button>
            ))}
          </div>
        </div>

        {controls && !controls.enabled && (
          <div className="studio-pause-banner" role="status" aria-label="自主创作暂停状态">
            <div className="studio-pause-banner-title">
              <strong>
                {controls.disabled_reason === "auto_failure_guard"
                  ? "自主创作已因连续失败自动关闭（需手动重新开启，次日不会自动恢复）"
                  : "自主创作已暂停"}
              </strong>
            </div>
            <div className="studio-pause-banner-counts">
              正在执行 {controls.running_task_count} 项 · 待投递结果 {controls.pending_delivery_count} 项
            </div>
            <div className="muted small">
              暂停期间不会因工作室结果自动唤醒人格，也不会发起新委托。
            </div>
            <div className="studio-pause-banner-actions">
              {controls.running_tasks.length > 0 && (
                <button
                  type="button"
                  className="btn tiny"
                  disabled={interruptingTurnId !== null}
                  onClick={() => {
                    const t = controls.running_tasks[0];
                    void handleInterruptRunningTask(t.creation_id, t.turn_id);
                  }}
                >
                  {interruptingTurnId ? "正在中断…" : `中断当前任务（${controls.running_tasks[0].creation_title || controls.running_tasks[0].creation_id}）`}
                </button>
              )}
              <button
                type="button"
                className="btn tiny primary"
                disabled={togglingEnabled !== null}
                onClick={() => void handleToggleStudioEnabled(true)}
              >
                {togglingEnabled === "resuming" ? "正在恢复…" : "恢复自主创作"}
              </button>
            </div>
          </div>
        )}

        {controls && controls.enabled && controls.running_tasks.length > 0 && (
          <div className="studio-running-banner" role="status">
            <span>
              正在执行 {controls.running_task_count} 项：{controls.running_tasks[0].creation_title || controls.running_tasks[0].creation_id}
            </span>
            <button
              type="button"
              className="btn tiny"
              disabled={interruptingTurnId !== null}
              onClick={() => {
                const t = controls.running_tasks[0];
                void handleInterruptRunningTask(t.creation_id, t.turn_id);
              }}
            >
              {interruptingTurnId ? "正在中断…" : "中断当前任务"}
            </button>
          </div>
        )}

        {detailMatched && detail?.rework_warning && (
          <div className="studio-rework-banner" role="status">
            {detail.rework_warning}
          </div>
        )}

        {notice && <div className="studio-notice">{notice}</div>}

        <div className="studio-body">
          {!detail ? (
            <div className="workspace-empty-card">
              <h3>选择一个作品查看详情</h3>
              <p>每个作品拥有独立持久目录、隔离预览、版本历史与长期 Codex 对话窗口。</p>
            </div>
          ) : activeTab === "preview" ? (
            <div className="studio-preview-pane">
              <div className="studio-preview-bar">
                <button type="button" className="btn tiny" disabled={busy || !detailMatched} onClick={() => void handleTriggerPreview()}>
                  {busy ? "检查预览中…" : "生成快照并隔离预览"}
                </button>
                <div className="studio-subtabs">
                  <button type="button" className={previewMode === "desktop" ? "active" : ""} onClick={() => setPreviewMode("desktop")}>桌面</button>
                  <button type="button" className={previewMode === "mobile" ? "active" : ""} onClick={() => setPreviewMode("mobile")}>手机</button>
                </div>
              </div>
              {ticket ? (
                <div className={`studio-iframe-wrap ${previewMode}`}>
                  <iframe
                    title={`预览 ${detail.title}`}
                    src={ticket.url}
                    sandbox="allow-scripts"
                    referrerPolicy="no-referrer"
                  />
                </div>
              ) : (
                <div className="workspace-empty-card">
                  <h3>尚无版本快照</h3>
                  <p>点击上方「生成快照并隔离预览」固定当前目录并加载受限沙盒预览。</p>
                </div>
              )}
            </div>
          ) : activeTab === "files" ? (
            <div className="studio-files-pane">
              <ul className="studio-file-list">
                {files.length === 0 ? <li className="muted small">目录为空</li> : files.map((f) => (
                  <li key={f.path}>
                    <button type="button" className="btn tiny ghost" onClick={() => void handleOpenFile(f.path)}>
                      {f.path} ({f.size} B)
                    </button>
                  </li>
                ))}
              </ul>
              {activeFile && (
                <pre className="studio-file-viewer">
                  {activeFile.encoding === "binary" ? "（二进制文件，不支持文本预览）" : activeFile.content}
                </pre>
              )}
            </div>
          ) : activeTab === "versions" ? (
            <div className="studio-versions-pane">
              {(detail.versions ?? []).length === 0 ? (
                <p className="muted small">暂无版本记录。</p>
              ) : (
                <ul className="studio-version-list">
                  {(detail.versions ?? []).map((v) => (
                    <li key={v.id} className="studio-version-card">
                      <div>
                        <strong>v{v.version_no}</strong> · {v.source_kind} · 检查：{v.check_status} · 验收：{v.review_status}
                        {detail.published_version_id === v.id && <span className="studio-badge">当前展示中</span>}
                      </div>
                      <div className="muted small">摘要：{v.content_sha256.slice(0, 12)} · {v.file_count} 文件 · {v.created_at}</div>
                      {v.review_note && <div className="small">验收说明：{v.review_note}</div>}
                      {v.review_status === "accepted" && v.check_status === "passed" && detail.published_version_id !== v.id && (
                        <button type="button" className="btn tiny" disabled={busy || !detailMatched} onClick={() => void handleRollback(v.id)}>
                          切换展示此版本
                        </button>
                      )}
                    </li>
                  ))}
                </ul>
              )}
            </div>
          ) : (
            <div className="studio-codex-pane">
              <div className="studio-preview-bar">
                <div className="small muted">
                  观察者视角（不冒充人格发言） · 会话 <code>{detail.session_id}</code>
                  {codexChat?.thread_generation ? ` · 第 ${codexChat.thread_generation} 代线程` : " · 尚未创建线程"}
                </div>
                <div style={{ display: "flex", gap: 8, alignItems: "center" }}>
                  <input
                    type="search"
                    placeholder="搜索对话…"
                    value={codexQuery}
                    onChange={(e) => setCodexQuery(e.target.value)}
                    onKeyDown={(e) => {
                      if (e.key === "Enter" && selectedId) {
                        void loadCodexChat(selectedId, codexQuery);
                      }
                    }}
                    className="studio-search-input"
                  />
                  {codexChat?.has_older && codexChat.oldest_seq && (
                    <button
                      type="button"
                      className="btn tiny ghost"
                      disabled={busy || !detailMatched}
                      onClick={() => selectedId && detailMatched && void loadCodexChat(selectedId, codexQuery, codexChat.oldest_seq || undefined)}
                    >
                      加载更早回合
                    </button>
                  )}
                  <button
                    type="button"
                    className="btn tiny ghost"
                    disabled={busy || !detailMatched}
                    onClick={() => selectedId && detailMatched && void loadCodexChat(selectedId, codexQuery)}
                  >
                    最新
                  </button>
                  <button
                    type="button"
                    className="btn tiny ghost"
                    disabled={busy || !detailMatched}
                    onClick={() => {
                      if (!selectedId || !detailMatched) return;
                      void loadDetail(selectedId);
                      void loadCodexChat(selectedId, codexQuery);
                    }}
                  >
                    刷新
                  </button>
                  {detail.delegation_status === "running" && (() => {
                    const activeTurnId =
                      controls?.running_tasks.find((t) => t.creation_id === detail.id)?.turn_id ||
                      codexChat?.turns.find((t) => t.status === "running" || t.status === "queued")?.id ||
                      null;
                    return (
                      <button
                        type="button"
                        className="btn tiny"
                        disabled={busy || !detailMatched || !activeTurnId || interruptingTurnId !== null}
                        title={activeTurnId ? undefined : "正在同步当前回合编号，请稍候或点击刷新"}
                        onClick={() => {
                          if (!detailMatched || !activeTurnId) return;
                          void handleInterruptRunningTask(detail.id, activeTurnId);
                        }}
                      >
                        {interruptingTurnId && interruptingTurnId === activeTurnId ? "正在中断…" : "中断本次任务"}
                      </button>
                    );
                  })()}
                </div>
              </div>
              {codexChat?.has_handoff && (
                <div className="studio-notice">
                  已发生过底层线程接续（共 {codexChat.threads.length} 代线程）；历史对话已完整保留，后续基于项目摘要与源码接续。
                </div>
              )}
              {!codexChat || codexChat.turns.length === 0 ? (
                <div className="workspace-empty-card">
                  <h3>空对话窗口</h3>
                  <p>该作品已有稳定会话 ID，但人格尚未向编程助手发起讨论或委托。</p>
                </div>
              ) : (
                <ul className="studio-version-list">
                  {codexChat.turns.map((t) => (
                    <li key={t.id} className="studio-version-card">
                      <div>
                        <strong>#{t.seq}</strong> · {t.mode === "edit" ? "修改委托" : "只读讨论"} · 状态：{t.status}
                        {t.result_version_id && <span className="studio-badge">产出版本</span>}
                      </div>
                      {t.codex_model && t.codex_reasoning_effort && (
                        <div className="muted small">
                          {t.config_verification === "verified"
                            ? `已核对：${t.codex_model} · ${t.codex_reasoning_effort}`
                            : t.config_verification === "mismatch"
                              ? `⚠️ 配置不一致：${t.config_mismatch_detail || `指定 ${t.codex_model} / ${t.codex_reasoning_effort}`}`
                              : `用户指定：${t.codex_model} · ${t.codex_reasoning_effort}`}
                        </div>
                      )}
                      <div className="small"><strong>人格：</strong>{t.prompt_text}</div>
                      {t.reply_text && <div className="small"><strong>Codex：</strong>{t.reply_text}</div>}
                      {t.error_message && <div className="small muted">异常：{t.error_message}</div>}
                      <div className="muted small">时间：{t.created_at} · 事件数：{t.events.length}</div>
                    </li>
                  ))}
                </ul>
              )}
            </div>
          )}
        </div>
      </main>
    </div>
  );
}
