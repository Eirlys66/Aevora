import { ActionContext, EditComposer, reference, useMessageMenu } from "./MessageActions";
import { useMessageActions } from "../ui/useMessageActions";
import type { TurnOperation } from "../api/chat";
import { useDailyHistory } from "../ui/useDailyHistory";
import { distillationFeedback } from "../ui/dailyDistillationFeedback";
import { useDailyModelSettings } from "../ui/useDailyModelSettings";
import MessageAssetList from "./MessageAssetList";
import NewConversationDialog from "./NewConversationDialog";
import ConversationManageDialog from "./ConversationManageDialog";
import DailyFeaturePanel from "./DailyFeaturePanel";
import { useSeenReplies } from "../ui/useSeenReplies";
import { FormEvent, memo, useCallback, useEffect, useLayoutEffect, useRef, useState, type CSSProperties } from "react";
import * as api from "../api";
import type { DailyConversation, DailyDistillMode, DailyDistillationStatus, DailyMessage, DailyPersona, UnattachedEmotionCardReminder } from "../api";
import ChatStreamView from "./ChatStreamView";
import ToolApprovalPanel from "./ToolApprovalPanel";
import MarkdownMessage from "./MarkdownMessage";
import { follow, terminal, throwIfFailed } from "../dailyStreaming";
import DailyModelSettings from "./DailyModelSettings";
import { ChatAvatar, ChatIcon } from "./ChatChrome";
import { ConversationDrawer, ChatFunctionCenter, type DailyPanel } from "./ChatNavigation";
import ChatSettings from "./ChatSettings";
import MessageRecall from "./MessageRecall";
import MessageTools from "./MessageTools";
import MessagePresentation from "./ChatPresentation";
import ChatMemoryStatus, { MEMORY_MODE_LABELS } from "./ChatMemoryStatus";
import { useChatPreferences, readChatDraft, saveChatDraft } from "../ui/chatPreferences";
import { CHAT_BACKGROUNDS } from "../ui/chatBackgrounds";
import { useTheme } from "../ui/useTheme";
import "./DailyChat.css";

type Props = { personaId: string; initialConversationId?: string; initialMessageId?: string; initialPanel?: "models"|"memoryCenter"; initialMemoryKind?: "batch"|"topic"; initialMemoryId?: string; initialSettings?:"memory"; onBack: () => void; onError: (message: string | null) => void };

/** 刷新后接管"整理仍在进行"的轮询间隔：状态以服务端为准，完成后就地更新提示。 */
const DISTILL_POLL_INTERVAL_MS = 2000;

function pendingStorageKey(conversationId: string) {
  return `aevora_daily_pending:${conversationId}`;
}

function savePendingTurn(conversationId: string, content: string, key: string, assetIds: string[], draftEdited = false, quoteKey = "") {
  try {
    window.sessionStorage.setItem(
      pendingStorageKey(conversationId),
      JSON.stringify({ content, key, assetIds, draftEdited, quoteKey }),
    );
  } catch {
    // Memory-only retry still works if browser storage is unavailable.
  }
}

function clearPendingTurn(conversationId: string) {
  try {
    window.sessionStorage.removeItem(pendingStorageKey(conversationId));
  } catch {
    // A stale retry key is harmless after the server has completed the turn.
  }
}

function readPendingTurn(conversationId: string) {
  try {
    const raw = window.sessionStorage.getItem(pendingStorageKey(conversationId));
    if (!raw) return null;
    const value = JSON.parse(raw) as { content?: unknown; key?: unknown; assetIds?: unknown; draftEdited?: unknown; quoteKey?: unknown };
    const assetIds = Array.isArray(value.assetIds)
      ? value.assetIds.filter((item): item is string => typeof item === "string") : [];
    return typeof value.content === "string" && typeof value.key === "string"
      ? { conversationId, content: value.content, key: value.key, assetIds, quoteKey:typeof value.quoteKey==="string"?value.quoteKey:"", draftEdited: value.draftEdited === true }
      : null;
  } catch {
    return null;
  }
}

// ── 附件（方案 §10：输入区多图预览、文件卡片、移除、失败提示、单独发送）──

/** 输入区一条待发附件：本地上传中或已就绪（含刷新恢复的已上传资源）。 */
type ComposerAsset = {
  localKey: string;
  file?: File;
  kind: "image" | "file";
  previewUrl: string | null;
  /** ready = 已上传成功（assetId 有效）；error = 上传失败可重试/移除。 */
  state: "uploading" | "ready" | "error";
  assetId?: string;
  filename: string;
  sizeBytes: number;
  errorMessage?: string;
};

function guessAssetKind(file: File): "image" | "file" {
  return file.type.startsWith("image/") ? "image" : "file";
}

export default function DailyArea({ personaId: requestedPersonaId, initialConversationId, initialMessageId, initialPanel, initialMemoryKind, initialMemoryId, initialSettings, onBack, onError }: Props) {
  const [preferences] = useChatPreferences();
  const [theme] = useTheme();
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [managedConversation, setManagedConversation] = useState<DailyConversation | null>(null);
  const [functionsOpen, setFunctionsOpen] = useState(false);
  const [settingsPage, setSettingsPage] = useState<"main" | "memory" | null>(null);
  const [bindings, setBindings] = useState<api.DailyHomeBindings>({ soren: null, astar: null });
  const [personas, setPersonas] = useState<DailyPersona[]>([]);
  const [personaId, setPersonaId] = useState("");
  const [conversations, setConversations] = useState<DailyConversation[]>([]);
  const [conversationId, setConversationId] = useState("");
  const history = useDailyHistory(conversationId);
  const { messages, setMessages, refresh: refreshHistory, load: loadHistory } = history;
  const [contextNotice, setContextNotice] = useState<{ seq: number } | null>(null);
  const draftEditVersion = useRef(0);
  const [unattachedCardReminders, setUnattachedCardReminders] = useState<UnattachedEmotionCardReminder[]>([]);
  const [unattachedCardReminderCount, setUnattachedCardReminderCount] = useState(0);
  const [cardReminderLoadError, setCardReminderLoadError] = useState(false);
  const [draftSeed, setDraftSeed] = useState<{ seq: number; conversationId: string; value: string }>(() => ({ seq: 0, conversationId: "", value: "" }));
  const seedDraft = useCallback((cid: string, value: string) => { setDraftSeed((old) => ({ seq: old.seq + 1, conversationId: cid, value })); }, []);
  const [busy, setBusy] = useState(false);
  const [liveStream, setLiveStream] = useState<api.ChatStreamState | null>(null);
  const busyRef = useRef(false);
  busyRef.current = busy;
  const liveStreamRef = useRef<api.ChatStreamState | null>(null);
  liveStreamRef.current = liveStream;
  const [submission, setSubmission] = useState<{ content: string; assetCount: number } | null>(null);
  const [reconnecting, setReconnecting] = useState(false);
  const chatSubscription = useRef<AbortController | null>(null);
  const followBottom = useRef(true);
  const [distillNotice, setDistillNotice] = useState<string | null>(null);
  const [distillFailure, setDistillFailure] = useState<string | null>(null);
  const [manualCheckNotice, setManualCheckNotice] = useState<string | null>(null);
  const [sendDistillFailure, setSendDistillFailure] = useState<string | null>(null);
  const [retainDraft, setRetainDraft] = useState("");
  // 整理模式（按窗口保存）。draft 与已保存值是两件事：改完要点保存才生效，
  // 否则"改一下就跑一次整理"会让人没法安心填数字。
  const [modeDraft, setModeDraft] = useState<DailyDistillMode>("retain");
  const [idleMinutesDraft, setIdleMinutesDraft] = useState("");
  const [idleMessagesDraft, setIdleMessagesDraft] = useState("");
  const [savingMode, setSavingMode] = useState(false);
  const [settingsRefreshFailure, setSettingsRefreshFailure] = useState<string | null>(null);
  const [settingsRefreshing, setSettingsRefreshing] = useState(false);
  const [distillStatus, setDistillStatus] = useState<DailyDistillationStatus | null>(null);
  const toolWarnings = distillStatus?.tool_warnings ?? [];
  const [manualBusy, setManualBusy] = useState(false);
  const [distillRefreshFailure, setDistillRefreshFailure] = useState<string | null>(null);
  const [distillRefreshing, setDistillRefreshing] = useState(false);
  const mountedRef = useRef(true);
  const conversationVisitGen = useRef(0);
  const modeSaveSeq = useRef(0);
  const manualScope = useRef({running: false});
  const distillationReadVersion = useRef(0);
  const manualRefreshSeq = useRef(0);
  const manualRefresh = useRef<{
    id: string; persona: string; scope: {running: boolean}; label: string;
    reconcile?: {hadInitialStatus: boolean; priorBatchId: string | null; priorBatchStatus: string | null; priorAttemptCount: number; startedAtMs: number};
  } | null>(null);
  const [newConvOpen, setNewConvOpen] = useState(false);
  const [creatingConversation, setCreatingConversation] = useState(false);
  const [newConvMode, setNewConvMode] = useState<DailyDistillMode>("retain");
  const [newConvTitle, setNewConvTitle] = useState("");
  const [newConvMinutes, setNewConvMinutes] = useState("20");
  const [newConvMessages, setNewConvMessages] = useState("10");
  const [loading, setLoading] = useState(true);
  const [panel, setPanel] = useState<DailyPanel | null>(null);
  const { openModels, modelSettings } = useDailyModelSettings(onError, () => setPanel("models"));
  const [promptKey,setPromptKey] = useState("distill_atomic");
  const memoryCloseGuard = useRef<() => boolean>(() => true);
  const registerMemoryGuard = useCallback((guard: () => boolean) => { memoryCloseGuard.current = guard; }, []);
  const closePanel = () => {
    if (!memoryCloseGuard.current()) return;
    setPanel(null);
  };
  const pendingRef = useRef<{ conversationId: string; content: string; key: string; assetIds: string[]; draftEdited?: boolean; quoteKey?: string } | null>(null);
  const bottomRef = useRef<HTMLDivElement>(null);
  const activeConversationRef = useRef("");
  const messageRefreshGeneration = useRef(0);
  const messageScroller = useRef<HTMLDivElement>(null);
  const scrollAnchor = useRef<{ id: string; top: number } | null>(null);
  // 输入区待发附件；发送前统一上传（后端同内容幂等），发送失败保留重试。
  const [composerAssets, setComposerAssets] = useState<ComposerAsset[]>([]);
  const [uploading, setUploading] = useState(false);
  const composerSeq = useRef(0);
  // 相册「回到来源消息」的目标；消息列表就绪后滚动定位一次。
  const [jumpTarget, setJumpTarget] = useState<string | null>(null);
  const savedLivePresentation = liveStream?.state === "completed" && messages.some(message =>
    message.id === liveStream.assistant_message_id && message.presentation_attempts?.some(
      attempt => attempt.attempt_id === liveStream.attempt_id));
  const savedFailure = liveStream && terminal(liveStream) && messages.some(m =>
    m.turn_id === liveStream.turn_id && (m.unfinished || m.replacement_failed));
  const visibleLiveStream = savedLivePresentation || savedFailure ? null : liveStream;
  const replyVersions = new Map(messages.filter(m=>m.role==="assistant").map(m=>[m.id,m.presentation_attempts?.slice(-1)[0]?.attempt_id ?? m.fingerprint ?? ""]));
  const seenReplies = useSeenReplies(conversationId, messages.filter(m=>m.role==="assistant"&&!(visibleLiveStream&&!visibleLiveStream.stop_reason&&m.id===visibleLiveStream.assistant_message_id)).map(m=>m.id), !loading&&!drawerOpen&&!managedConversation&&!functionsOpen&&!settingsPage&&!panel&&!newConvOpen,replyVersions);
  const openedNotificationTarget = useRef(false);
  useEffect(()=>{
    if(loading||!personaId||openedNotificationTarget.current)return;
    openedNotificationTarget.current=true;
    if(initialPanel==="models")void openModels();
    else if(initialPanel==="memoryCenter")setPanel("memoryCenter");
    if(initialSettings)setSettingsPage(initialSettings);
  },[loading,personaId,initialPanel,initialSettings]);

  const pendingJump = useRef<{ conversationId: string; messageId: string } | null>(initialConversationId && initialMessageId ? { conversationId: initialConversationId, messageId: initialMessageId } : null);

  const refreshMessages = useCallback(async (id: string, options: {status?: boolean; fresh?: boolean} = {}) => {
    if (activeConversationRef.current !== id) return;
    const generation = ++messageRefreshGeneration.current;
    if (options.fresh || options.status !== false) ++distillationReadVersion.current;
    const statusVersion = distillationReadVersion.current;
    // Auxiliary state must not hold message rendering or composer availability.
    void api.getDailyContextNotice(id)
      .then(notice => {
        if (activeConversationRef.current !== id || generation !== messageRefreshGeneration.current) return;
        setContextNotice(notice.notice);
      }).catch(() => { /* Keep the previous advisory; later refresh can retry. */ });
    if (options.status !== false) void api.getDailyDistillationStatus(id).then(status => {
      if (activeConversationRef.current === id && generation === messageRefreshGeneration.current
          && statusVersion === distillationReadVersion.current) setDistillStatus(status);
    }).catch(() => { /* Status polling retries independently of capacity notices. */ });
    await refreshHistory(id);
  }, [refreshHistory]);

  const refreshCardReminders = useCallback(async (id: string) => {
    try {
      const result = await api.listUnattachedEmotionCardReminders(id);
      setUnattachedCardReminders(result.cards);
      setUnattachedCardReminderCount(result.count);
      setCardReminderLoadError(false);
    } catch {
      setCardReminderLoadError(true);
    }
  }, []);

  const loadPersonas = useCallback(async (preferredId: string, isCurrent: () => boolean) => {
    setLoading(true);
    const canPrefetchConversations = Boolean(
      preferredId && preferredId.trim() === preferredId && !/[/\\?#\s]/.test(preferredId) && preferredId !== "." && preferredId !== "..",
    );
    const personasPromise = api.listDailyPersonas();
    const prefetchedChats = canPrefetchConversations
      ? api.listDailyConversations(preferredId).then(
          (value) => ({ ok: true as const, value }),
          (error: unknown) => ({ ok: false as const, error }),
        )
      : null;
    try {
      const list = await personasPromise;
      if (!isCurrent()) return;
      setPersonas(list);
      const nextId = list.some((p) => p.id === preferredId) ? preferredId : "";
      setPersonaId(nextId);
      if (nextId) {
        let chats: DailyConversation[];
        if (prefetchedChats) {
          const result = await prefetchedChats;
          if (!isCurrent()) return;
          if (!result.ok) throw result.error;
          chats = result.value;
        } else {
          chats = await api.listDailyConversations(nextId);
          if (!isCurrent()) return;
        }
        setConversations(chats);
        onError(null);
        let lastId = "";
        try { lastId = sessionStorage.getItem(`aevora_chat_last:${nextId}`) ?? ""; } catch { /* Optional navigation memory. */ }
        setConversationId((oldId) => chats.some((c) => c.id === oldId) ? oldId : chats.some((c) => c.id === initialConversationId) ? initialConversationId! : chats.find((c) => c.id === lastId)?.id ?? chats[0]?.id ?? "");
      } else {
        setConversations([]);
        setConversationId("");
        onError("这个人格入口不存在或已不可用，请返回入口列表重新选择。");
      }
    } catch (error) {
      if (!isCurrent()) return;
      onError(error instanceof Error ? error.message : "加载日常区失败");
    } finally {
      if (isCurrent()) setLoading(false);
    }
  }, [onError, initialConversationId]);

  useEffect(() => { mountedRef.current = true; return () => { mountedRef.current = false; }; }, []);
  useEffect(() => {
    let active = true;
    void loadPersonas(requestedPersonaId, () => active);
    return () => { active = false; };
  }, [loadPersonas, requestedPersonaId]);
  useEffect(() => { setManagedConversation(null); }, [personaId]);
  useEffect(() => {
    let current = true;
    api.listDailyHomeBindings().then((value) => { if (current) setBindings(value); }).catch(() => {});
    return () => { current = false; };
  }, []);
  useEffect(() => {
    if (conversationId && personaId) {
      try { sessionStorage.setItem(`aevora_chat_last:${personaId}`, conversationId); } catch { /* Optional. */ }
    }
  }, [personaId, conversationId]);
  useEffect(() => {
    if (preferences.preserveDraft) return;
    try { Object.keys(sessionStorage).filter((key) => key.startsWith("aevora_chat_draft:")).forEach((key) => sessionStorage.removeItem(key)); } catch { /* Optional. */ }
  }, [preferences.preserveDraft]);
  useEffect(() => {
    if (!personaId) {
      setUnattachedCardReminders([]); setUnattachedCardReminderCount(0); setCardReminderLoadError(false);
      return;
    }
    let current = true;
    const refresh = () => api.listUnattachedEmotionCardReminders(personaId)
      .then((result) => {
        if (current) {
          setUnattachedCardReminders(result.cards);
          setUnattachedCardReminderCount(result.count);
          setCardReminderLoadError(false);
        }
      })
      .catch(() => {
        if (current) setCardReminderLoadError(true);
      });
    void refresh();
    const timer = window.setInterval(() => void refresh(), 5 * 60 * 1000);
    return () => { current = false; window.clearInterval(timer); };
  }, [personaId]);
  useEffect(() => {
    if (!conversationId) return;
    const refreshIfIdle = () => {
      if (document.hidden || busyRef.current || (liveStreamRef.current && !terminal(liveStreamRef.current)) || activeConversationRef.current !== conversationId) return;
      void refreshMessages(conversationId).catch(() => {});
    };
    const idleWakePoll = window.setInterval(refreshIfIdle, 30 * 1000);
    document.addEventListener("visibilitychange", refreshIfIdle);
    return () => { window.clearInterval(idleWakePoll); document.removeEventListener("visibilitychange", refreshIfIdle); };
  }, [conversationId, refreshMessages]);

  useEffect(() => {
    activeConversationRef.current = conversationId;
    ++conversationVisitGen.current;
    ++modeSaveSeq.current;
    manualScope.current = {running: false};
    ++distillationReadVersion.current;
    manualRefresh.current = null;
    setSavingMode(false); setSettingsRefreshing(false); setSettingsRefreshFailure(null);
    setManualBusy(false); setDistillRefreshing(false); setManualCheckNotice(null); setSendDistillFailure(null); setDistillRefreshFailure(null);
    setContextNotice(null);
    scrollAnchor.current = null;
    followBottom.current = !pendingJump.current;

    // 换会话：清空上一窗口的待发附件（回收本地预览），重置跳转目标。
    setComposerAssets((old) => {
      old.forEach((asset) => { if (asset.previewUrl) URL.revokeObjectURL(asset.previewUrl); });
      return [];
    });
    const initialJump = pendingJump.current?.conversationId === conversationId ? pendingJump.current.messageId : null;
    setJumpTarget(initialJump);
    if (conversationId) pendingJump.current = null;
    chatSubscription.current?.abort();
    setLiveStream(null); setBusy(false); setReconnecting(false); setSubmission(null);
    setDistillStatus(null);
    if (!conversationId) { setMessages([]); setContextNotice(null); pendingRef.current = null; return; }
    const subscription = new AbortController();
    chatSubscription.current = subscription;
    // Resolve any existing turn before allowing a second submission; drafting stays available.
    setBusy(true);
    const recoveryDraftVersion = draftEditVersion.current;
    const pending = readPendingTurn(conversationId);
    pendingRef.current = pending;
    const savedDraft = preferences.preserveDraft ? readChatDraft(conversationId) : "";
    const recoveredNextDraft = preferences.preserveDraft && !!pending
      && (pending.draftEdited === true || (!!savedDraft && savedDraft !== pending.content));
    seedDraft(conversationId, recoveredNextDraft ? savedDraft : savedDraft || pending?.content || "");
    // 刷新恢复：已上传成功的附件按 ID 拉回元数据（本地文件对象无法持久化）。
    if (pending && pending.assetIds.length > 0) {
      Promise.all(pending.assetIds.map(async (assetId) => {
        const meta = await api.getDailyAssetMeta(personaId, assetId);
        return {
          localKey: `restored-${assetId}`,
          kind: meta.kind === "image" ? "image" as const : "file" as const,
          previewUrl: null,
          state: "ready" as const,
          assetId,
          filename: meta.original_filename ?? assetId,
          sizeBytes: meta.size_bytes,
        } satisfies ComposerAsset;
      })).then((assets) => {
        if (!subscription.signal.aborted && chatSubscription.current === subscription
          && pendingRef.current?.key === pending.key) setComposerAssets(assets);
      }).catch(() => {
        if (!subscription.signal.aborted && pendingRef.current?.key === pending.key)
          onError("已保存的附件元数据读取失败；可移除后重新添加。");
      });
    }
    setDistillFailure(null);
    setDistillNotice(null);
    const current = conversations.find((item) => item.id === conversationId);
    setRetainDraft(current?.retain_count != null ? String(current.retain_count) : "");
    setModeDraft(current?.distill_mode ?? "retain");
    setIdleMinutesDraft(
      current?.distill_idle_minutes != null ? String(current.distill_idle_minutes) : "",
    );
    setIdleMessagesDraft(
      current?.distill_idle_min_messages != null ? String(current.distill_idle_min_messages) : "",
    );
    setDistillStatus(null);
    // The recovery poll below owns the initial status read; messages need no second copy.
    const initialMessages = () => refreshMessages(conversationId, {status: false});
    void (initialJump ? loadHistory("around", initialJump).then(initialMessages) : initialMessages()).catch((error) => onError(error.message));
    function finishRecoveredPending() {
      if (!pending) return;
      clearPendingTurn(conversationId);
      pendingRef.current = null;
      if (!recoveredNextDraft && draftEditVersion.current === recoveryDraftVersion) {
        seedDraft(conversationId, "");
        saveChatDraft(conversationId, "");
      }
      setComposerAssets([]);
    }
    // Restore by lookup only. A subscription never starts/retries execution.
    void (async () => {
      try {
        const initial = pending ? await api.lookupDailyTurn(conversationId, pending.key)
          : await api.currentDailyTurn(conversationId);
        if (!initial || subscription.signal.aborted || chatSubscription.current !== subscription) return;
        if (initial.state === "completed") {
          if (initial.stop_reason) setLiveStream(initial);
          finishRecoveredPending();
          if (pending) void refreshMessages(conversationId, {fresh: true}).catch(() => {});
          return;
        }
        setBusy(!terminal(initial)); setLiveStream(initial);
        const result = await follow(initial, subscription.signal, (state, recovering) => {
          if (!subscription.signal.aborted && chatSubscription.current === subscription) {
            setLiveStream(state); setReconnecting(recovering);
          }
        });
        if (subscription.signal.aborted || chatSubscription.current !== subscription) return;
        if (result.state !== "completed" && result.error?.detail?.finish_reason !== "reasoning_only") void refreshMessages(conversationId, {fresh:true}).catch(()=>{});
        if (result.state === "completed" || result.error?.detail?.finish_reason === "reasoning_only") {
          void refreshMessages(conversationId, {fresh: true}).catch(() => {});
          finishRecoveredPending();
        }
      } catch (error) {
        if (!subscription.signal.aborted && !(error instanceof api.ApiError && error.status === 404)) {
          onError(error instanceof Error ? error.message : "回复恢复失败");
        }
      } finally {
        if (!subscription.signal.aborted && chatSubscription.current === subscription) setBusy(false);
      }
    })();
    // 刷新恢复：状态一律以服务端为准。若整理还在进行，就按间隔轮询直到它结束，
    // 完成/失败都就地更新提示——不需要用户再刷新一次。
    // 恢复只捡回草稿与状态，**不自动发送**；发不发、什么时候发由用户决定。
    let cancelled = false;
    let pollTimer: number | undefined;
    const poll = async (sawRunning: boolean): Promise<void> => {
      let interval = 10_000;
      let running = false;
      try {
        if (document.hidden || manualScope.current.running) return;
        const readVersion = distillationReadVersion.current;
        const status = await api.getDailyDistillationStatus(conversationId);
        if (cancelled || activeConversationRef.current !== conversationId || readVersion !== distillationReadVersion.current) return;
        setDistillStatus(status);
        const batch = status.latest_batch;
        if (batch?.status === "running" && status.distillation_running !== false) {
          interval = DISTILL_POLL_INTERVAL_MS;
          running = true;
          setDistillNotice("正在整理记忆…（刷新前开始的整理仍在进行；完成后即可继续发送）");
          return;
        }
        if (batch?.status === "staged") {
          setDistillNotice(null);
          setDistillFailure("上次整理结果已暂存但保存失败；可重试整理，将直接恢复已暂存结果（不会重复调用模型）");
          return;
        }
        if (batch?.status === "failed") {
          setDistillNotice(null);
          setDistillFailure(`上次整理失败（${batch.error_code ?? "未知原因"}）；原文与进度完整保留，可重试整理`);
          return;
        }
        if (sawRunning) setDistillNotice("记忆已整理完成，可以继续发送");
      } catch { /* 状态查询失败不打扰聊天 */ }
      finally {
        if (!cancelled) pollTimer = window.setTimeout(() => void poll(running), interval);
      }
    };
    void poll(false);
    return () => {
      cancelled = true;
      if (pollTimer !== undefined) window.clearTimeout(pollTimer);
      subscription.abort();
    };
  }, [conversationId, onError, refreshMessages, loadHistory, personaId]); // conversations 仅用于取初值，避免输入时被重置
  useLayoutEffect(() => {
    const anchor = scrollAnchor.current;
    if (!anchor || history.loading) return;
    const element = document.getElementById(anchor.id);
    if (element && messageScroller.current) messageScroller.current.scrollTop += element.getBoundingClientRect().top - anchor.top;
    scrollAnchor.current = null;
  }, [messages, history.loading]);

  async function browseHistory(direction: "older" | "newer" | "latest") {
    const scroller = messageScroller.current;
    const anchor = scroller && Array.from(scroller.querySelectorAll<HTMLElement>("[id^='msg-']"))
      .find(element => element.getBoundingClientRect().bottom > scroller.getBoundingClientRect().top);
    followBottom.current = direction === "latest";
    if (anchor && direction !== "latest") scrollAnchor.current = { id: anchor.id, top: anchor.getBoundingClientRect().top };
    try { await loadHistory(direction); }
    catch (error) { onError(error instanceof Error ? error.message : "历史消息加载失败，请重试"); }
  }

  // eslint-disable-next-line react-hooks/exhaustive-deps
  useEffect(() => {
    if (document.querySelector('.chat-tool-modal')) { followBottom.current=false; return; }
    if (followBottom.current) bottomRef.current?.scrollIntoView({ behavior: "auto" });
  }, [messages, busy, liveStream?.seq]);
  // 相册跳转：消息列表就绪后把目标消息滚到视口中央（覆盖自动滚底）。
  useEffect(() => {
    if (!jumpTarget) return;
    const el = document.getElementById(`msg-${jumpTarget}`);
    if (el) {
      el.scrollIntoView({ behavior: "smooth", block: "center" });
      setJumpTarget(null);
    }
  }, [messages, jumpTarget]);

  function newConversation() {
    if (!personaId) return;
    // 新窗口要先选整理方式：默认沿用现有模式，但让人看见这个选择存在。
    setNewConvMode("retain");
    setNewConvTitle("");
    setNewConvMinutes("20");
    setNewConvMessages("10");
    setNewConvOpen(true);
  }

  async function confirmNewConversation() {
    if (!personaId || creatingConversation) return;
    setCreatingConversation(true);
    try {
      const conversation = await api.createDailyConversation(personaId, {
        title: newConvTitle.trim(),
        mode: newConvMode,
        idleMinutes: newConvMode === "idle" ? Number(newConvMinutes) : null,
        idleMinMessages: newConvMode === "idle" ? Number(newConvMessages) : null,
      });
      setConversations((items) => [conversation, ...items]);
      setConversationId(conversation.id);
      setMessages([]);
      setContextNotice(null);
      seedDraft(conversationId, "");
      setNewConvOpen(false);
    } catch (error) { onError(error instanceof Error ? error.message : "创建会话失败"); }
    finally { setCreatingConversation(false); }
  }

  /** 只读刷新当前会话的整理设置与状态，绝不发起 PATCH 写入。 */
  async function refreshSettingsStatus() {
    if (!conversationId || settingsRefreshing) return;
    const targetId = conversationId;
    const targetPersona = personaId;
    const visitGen = conversationVisitGen.current;
    const readVersion = ++distillationReadVersion.current;
    const isCurrentVisit = () =>
      mountedRef.current &&
      activeConversationRef.current === targetId &&
      conversationVisitGen.current === visitGen;
    setSettingsRefreshing(true);
    try {
      const [statusResult, convsResult] = await Promise.allSettled([
        api.getDailyDistillationStatus(targetId),
        targetPersona ? api.listDailyConversations(targetPersona) : Promise.resolve(null),
      ]);
      if (!isCurrentVisit() || readVersion !== distillationReadVersion.current) return;
      if (convsResult.status === "fulfilled" && convsResult.value) {
        setConversations(convsResult.value);
      }
      if (statusResult.status === "fulfilled") {
        setDistillStatus(statusResult.value);
        setSettingsRefreshFailure(null);
        onError(null);
      } else {
        setSettingsRefreshFailure("只读刷新整理状态失败；可稍后重试，不会重新保存设置。");
      }
    } finally {
      if (isCurrentVisit()) setSettingsRefreshing(false);
    }
  }

  /** 保存整理方式与参数。切到空闲模式或改参数，后端会重新起算空闲时间。 */
  async function saveModeSettings() {
    if (!conversationId || savingMode) return;
    const minutes = idleMinutesDraft.trim() === "" ? null : Number(idleMinutesDraft);
    const messages = idleMessagesDraft.trim() === "" ? null : Number(idleMessagesDraft);
    if (modeDraft === "idle" && minutes !== null && (!Number.isInteger(minutes) || minutes < 10 || minutes > 50)) {
      onError("空闲时长必须在 10 到 50 分钟之间"); return;
    }
    if (modeDraft === "idle" && messages !== null && (!Number.isInteger(messages) || messages < 5 || messages > 100)) {
      onError("未整理消息下限必须在 5 到 100 条之间"); return;
    }
    const body: Parameters<typeof api.updateDailyConversationSettings>[1] = {
      distill_mode: modeDraft,
    };
    if (modeDraft === "retain") {
      const retain = retainDraft.trim() === "" ? null : Number(retainDraft);
      if (retain !== null && (!Number.isInteger(retain) || retain < 10 || retain > 500)) {
        onError("保留消息数必须在 10 到 500 之间");
        return;
      }
      body.retain_count = retain;
    } else if (modeDraft === "idle") {
      body.distill_idle_minutes = minutes;
      body.distill_idle_min_messages = messages;
    }

    const targetId = conversationId;
    const visitGen = conversationVisitGen.current;
    const saveSeq = ++modeSaveSeq.current;
    const isCurrentVisit = () =>
      mountedRef.current &&
      activeConversationRef.current === targetId &&
      conversationVisitGen.current === visitGen;
    const isCurrentSave = () => isCurrentVisit() && modeSaveSeq.current === saveSeq;

    setSavingMode(true);
    setSettingsRefreshFailure(null);
    let updated: DailyConversation;
    try {
      updated = await api.updateDailyConversationSettings(targetId, body);
    } catch (error) {
      if (!isCurrentSave()) return;
      const unknownReceipt = !(error instanceof api.ApiError);
      if (unknownReceipt) {
        onError("整理设置保存回执不明，请先只读刷新状态确认是否已生效，不要重复保存");
        setSettingsRefreshFailure("整理设置保存回执不明；请先只读刷新状态确认，不会重新写入。");
      } else {
        onError(error.message || "保存整理方式失败");
      }
      setSavingMode(false);
      return;
    }

    if (mountedRef.current) {
      setConversations((items) => items.map((item) => (item.id === updated.id ? updated : item)));
    }
    if (!isCurrentSave()) return;

    // 写入已成功：立即按服务端回执确认保存，并清空旧模式统计避免拼接过期倒计时。
    setDistillStatus(null);
    setDistillNotice(
      updated.distill_mode === "idle"
        ? "已保存；空闲时间从现在重新开始计算"
        : "整理设置已保存",
    );
    setSettingsRefreshFailure(null);
    onError(null);

    const readVersion = ++distillationReadVersion.current;
    try {
      const nextStatus = await api.getDailyDistillationStatus(targetId);
      if (!isCurrentVisit() || readVersion !== distillationReadVersion.current) return;
      setDistillStatus(nextStatus);
      setSettingsRefreshFailure(null);
    } catch {
      if (!isCurrentVisit() || readVersion !== distillationReadVersion.current) return;
      setSettingsRefreshFailure("整理设置已保存，但状态刷新失败；可只读刷新状态，不会重新保存或重置空闲计时。");
    } finally {
      if (isCurrentSave()) setSavingMode(false);
    }
  }

  /** Receipts and display reads are separate; this function never posts an operation. */
  async function refreshManualDisplay(target = manualRefresh.current) {
    if (!target) return;
    const valid = () => activeConversationRef.current === target.id && manualScope.current === target.scope;
    if (!valid()) return;
    const refreshSeq = ++manualRefreshSeq.current;
    setDistillRefreshing(true);
    ++messageRefreshGeneration.current;
    const version = ++distillationReadVersion.current;
    try {
      const results = await Promise.allSettled([
        refreshHistory(target.id), api.getDailyContextNotice(target.id),
        api.getDailyDistillationStatus(target.id), api.listDailyConversations(target.persona),
      ]);
      if (!valid() || version !== distillationReadVersion.current) return;
      const [, notice, status, conversations] = results;
      if (notice.status === 'fulfilled') setContextNotice(notice.value.notice);
      if (status.status === 'fulfilled') {
        const next = status.value;
        setDistillStatus(next);
        if (target.reconcile) {
          const r = target.reconcile;
          const b = next.latest_batch;
          const running = Boolean(next.distillation_running || b?.status === 'running' || b?.status === 'staged');
          const batchChanged = Boolean(
            b && (
              (b.id ?? null) !== r.priorBatchId
              || (b.attempt_count ?? 0) > r.priorAttemptCount
              || b.status !== r.priorBatchStatus
            ),
          );
          const batchTs = b ? Date.parse(b.finished_at ?? b.created_at ?? '') : Number.NaN;
          const batchRecent = Number.isFinite(batchTs) && batchTs >= r.startedAtMs - 5000;
          const correlated = r.hadInitialStatus ? batchChanged : batchRecent;
          if (running) {
            setManualCheckNotice("整理仍在后台进行中，请稍后刷新状态核对，无需重复整理");
          } else if (correlated && b?.status === 'succeeded') {
            target.reconcile = undefined;
            setManualCheckNotice(null);
            setDistillFailure(null);
            setDistillNotice(
              b.remainder_messages && b.remainder_messages > 0
                ? `本次整理 ${b.message_count} 条，尚余 ${b.remainder_messages} 条未整理`
                : `本次整理 ${b.message_count} 条，已全部整理`,
            );
          } else if (correlated && b?.status === 'failed') {
            target.reconcile = undefined;
            setManualCheckNotice(null);
            setDistillFailure(`上次整理失败（${b.error_code ?? "未知原因"}）；原文与进度完整保留，可重试整理`);
          } else {
            setManualCheckNotice("未确认本次整理结果（当前仅看到历史记录），请先只读刷新核对，不自动重试");
          }
        } else {
          setManualCheckNotice(null);
        }
      }
      if (conversations.status === 'fulfilled') setConversations(conversations.value);
      setDistillRefreshFailure(results.some(result => result.status === 'rejected')
        ? `${target.label}，显示更新失败；可以只刷新显示，不会再次整理。` : null);
    } finally {
      if (valid() && refreshSeq === manualRefreshSeq.current) setDistillRefreshing(false);
    }
  }

  /** 手动整理：只有这个入口能跳过自动门槛，锁与容量校验一个都不少。 */
  async function manualDistill() {
    if (!conversationId || manualScope.current.running) return;
    const scope = manualScope.current, id = conversationId;
    const valid = () => activeConversationRef.current === id && manualScope.current === scope;
    const preStatus = distillStatus;
    const reconcile = {
      hadInitialStatus: preStatus !== null,
      priorBatchId: preStatus?.latest_batch?.id ?? null,
      priorBatchStatus: preStatus?.latest_batch?.status ?? null,
      priorAttemptCount: preStatus?.latest_batch?.attempt_count ?? 0,
      startedAtMs: Date.now(),
    };
    scope.running = true;
    ++messageRefreshGeneration.current;
    ++distillationReadVersion.current;
    setManualBusy(true);
    setDistillFailure(null);
    setDistillRefreshFailure(null); setManualCheckNotice(null);
    setDistillNotice("正在整理记忆…");
    try {
      const result = await api.runDailyDistillation(id, "manual");
      if (!valid()) return;
      const feedback = distillationFeedback(result);
      setDistillNotice(feedback.notice);
      manualRefresh.current = {id, persona: personaId, scope, label: feedback.label};
    } catch (error) {
      if (!valid()) return;
      setDistillNotice(null);
      setManualCheckNotice(error instanceof Error ? error.message : "整理请求未收到明确结果，请先核对状态");
      manualRefresh.current = {id, persona: personaId, scope, label: '整理结果尚未确认', reconcile};
    } finally {
      if (valid()) {
        await refreshManualDisplay();
        if (valid()) { scope.running = false; setManualBusy(false); }
      }
    }
  }


  /** 添加待发附件：本地预览立即显示，上传推迟到发送时（失败可移除/重试）。 */
  function addComposerFiles(files: FileList | null) {
    if (!files || files.length === 0) return;
    const additions: ComposerAsset[] = Array.from(files).map((file) => ({
      localKey: `local-${composerSeq.current++}`,
      file,
      kind: guessAssetKind(file),
      previewUrl: file.type.startsWith("image/") ? URL.createObjectURL(file) : null,
      state: "uploading" as const,
      filename: file.name,
      sizeBytes: file.size,
    }));
    if (additions.length === 0) return;
    setComposerAssets((old) => {
      const merged = [...old, ...additions];
      if (merged.length > 10) {
        onError("一条消息最多带 10 个附件，超出的已忽略。");
        return merged.slice(0, 10);
      }
      return merged;
    });
  }

  /** 移除一条待发附件（回收本地预览；已上传的只是不随本次消息发送，资源保留）。 */
  function removeComposerAsset(localKey: string) {
    setComposerAssets((old) => {
      const target = old.find((asset) => asset.localKey === localKey);
      if (target?.previewUrl) URL.revokeObjectURL(target.previewUrl);
      return old.filter((asset) => asset.localKey !== localKey);
    });
  }

  /** 相册「回到来源消息」：切到对应会话并把该消息滚到视口中央。 */
  async function jumpToMessage(targetConversationId: string, messageId: string) {
    setPanel(null);
    followBottom.current = false;
    if (targetConversationId === conversationId) {
      followBottom.current = false;
      await loadHistory("around", messageId).catch(error => onError(error.message));
    } else {
      pendingJump.current = { conversationId: targetConversationId, messageId };
      setConversationId(targetConversationId); // 切换 effect 会加载消息
    }
    setJumpTarget(messageId);
  }

  const actions = useMessageActions({
    cid: conversationId, busy: busy || uploading, messages, run: runStreamTurn,
    jump: jumpToMessage, error: onError,
    refresh: cid => refreshMessages(cid,{fresh:true}),
    remove: id => {
      const anchor = messageScroller.current && Array.from(messageScroller.current.querySelectorAll<HTMLElement>("[id^='msg-']"))
        .find(el => el.id !== "msg-" + id && el.getBoundingClientRect().bottom > messageScroller.current!.getBoundingClientRect().top);
      if (anchor && !followBottom.current) scrollAnchor.current = {id:anchor.id,top:anchor.getBoundingClientRect().top};
      const removed = messages.find(m => m.id === id);
      if (removed?.role==="user" && pendingRef.current?.content===removed.content) {
        clearPendingTurn(conversationId); pendingRef.current=null;
      }
      history.remove(id);
      if (liveStreamRef.current && terminal(liveStreamRef.current)) setLiveStream(null);
      void api.listDailyConversations(personaId).then(rows => {
        if (activeConversationRef.current === conversationId) setConversations(rows);
      }).catch(()=>{});
    },
    begin: () => {
      onError(null); setBusy(true); setLiveStream(null); setSubmission(null);
      followBottom.current = true;
    },
    end: () => {setBusy(false); setReconnecting(false);},
    completed: m => {
      if (pendingRef.current?.content === m.content) {
        clearPendingTurn(conversationId);
        pendingRef.current = null;
      }
      void api.listDailyConversations(personaId).then(rows => {
        if (activeConversationRef.current === conversationId) setConversations(rows);
      }).catch(()=>{});
    },
  });
  async function runStreamTurn(content: string, key: string, skip: boolean, assetIds: string[], operation?: TurnOperation) {
    chatSubscription.current?.abort();
    const subscription = new AbortController(); chatSubscription.current = subscription;
    const conv = conversationId;
    let initial: api.ChatStreamState;
    try { initial = await api.startDailyTurn(conv, content, key, skip, assetIds,
      !operation && actions.quote ? reference(actions.quote) : undefined, operation); }
    catch (error) {
      if (subscription.signal.aborted || activeConversationRef.current !== conv) throw new DOMException("订阅已结束", "AbortError");
      if (error instanceof api.ApiError || error instanceof api.DistillationRequired) throw error;
      initial = await api.lookupDailyTurn(conv, key);
    }
    if (activeConversationRef.current !== conv || subscription.signal.aborted) throw new DOMException("订阅已结束", "AbortError");
    setLiveStream(initial);
    void refreshMessages(conv, {fresh: true}).catch(() => {});
    const result = await follow(initial, subscription.signal, (state, recovering) => {
      if (activeConversationRef.current === conv && chatSubscription.current === subscription) {
        setLiveStream(state); setReconnecting(recovering);
      }
    });
    if (subscription.signal.aborted || activeConversationRef.current !== conv) throw new DOMException("订阅已结束", "AbortError");
    if (result.state !== "completed") await refreshMessages(conv,{fresh:true}).catch(()=>{});
    if (!operation && result.error?.detail?.finish_reason === "reasoning_only") return;
    if (operation && result.state !== "completed") throw new Error("本次生成未完成，原消息已保留。");
    throwIfFailed(result);
  }

  async function followApprovedCommand(initial: api.ChatStreamState) {
    const conv = initial.conversation_id;
    if (activeConversationRef.current !== conv) return;
    chatSubscription.current?.abort();
    const subscription = new AbortController();
    chatSubscription.current = subscription;
    setBusy(true); setLiveStream(initial); setSubmission(null);
    try {
      const result = await follow(initial, subscription.signal, (state, recovering) => {
        if (activeConversationRef.current === conv && chatSubscription.current === subscription) {
          setLiveStream(state); setReconnecting(recovering);
        }
      });
      if (subscription.signal.aborted || activeConversationRef.current !== conv) return;
      throwIfFailed(result);
    } catch (error) {
      if (!subscription.signal.aborted && activeConversationRef.current === conv)
        onError(error instanceof Error ? error.message : '命令续答中断，请查看执行记录');
    } finally {
      if (activeConversationRef.current === conv && chatSubscription.current === subscription) {
        setBusy(false); setReconnecting(false);
        void refreshMessages(conv, {fresh: true}).catch(() => {});
      }
    }
  }

  const lastSubmittedText = useRef("");
  /** 提交一轮聊天。skip=true 表示"本次暂时继续聊天"（跳过蒸馏检查，不改变进度）。 */
  async function attemptSend(skip: boolean, rawDraft?: string) {
    if (!conversationId || busy || uploading) return;
    const sourceText = rawDraft !== undefined ? rawDraft : lastSubmittedText.current;
    if (!sourceText.trim() && composerAssets.length === 0) return;
    const content = sourceText.trim();
    const submittedDraftVersion = draftEditVersion.current;
    lastSubmittedText.current = content;
    onError(null);

    // 附件单独发送：文字可空，附件可空，但不能都空（上面已挡）。
    // 先把未上传的本地文件逐个上传（服务端同内容幂等，重试不产生第二份）。
    const ordered: ComposerAsset[] = [];
    for (const asset of composerAssets) {
      if (asset.state === "ready") { ordered.push(asset); continue; }
      if (asset.state === "error" && !asset.file) {
        onError(`附件「${asset.filename}」状态异常，请移除后重新添加。`);
        return;
      }
      setUploading(true);
      try {
        const meta = await api.uploadDailyAsset(conversationId, personaId, asset.kind, asset.file!);
        ordered.push({
          ...asset, state: "ready", assetId: meta.id,
          filename: meta.original_filename ?? asset.filename, sizeBytes: meta.size_bytes,
        });
      } catch (error) {
        const message = error instanceof Error ? error.message : "上传失败";
        setComposerAssets((old) => old.map((item) => (
          item.localKey === asset.localKey ? { ...item, state: "error" as const, errorMessage: message } : item
        )));
        onError(`附件「${asset.filename}」上传失败：${message}（已保留，可重试或移除）`);
        setUploading(false);
        return;
      } finally {
        setUploading(false);
      }
    }
    const assetIds = ordered.filter((asset) => asset.assetId).map((asset) => asset.assetId!);
    if (assetIds.length !== ordered.length) {
      onError("存在未就绪的附件，无法发送。");
      return;
    }
    setComposerAssets(ordered); // 上传成功：把 uploading 项替换为 ready（幂等键重试时不再上传）

    const pending = pendingRef.current;
    // 幂等键复用必须连有序附件一起比对（审计 P2-6）：后端请求摘要包含
    // 附件，文字不变但换了附件时沿用旧键会持续触发 409。
    const sameAssets = pending !== null
      && JSON.stringify(pending.assetIds) === JSON.stringify(assetIds);
    const quoteKey = actions.quote?.fingerprint ?? "";
    const key = pending && pending.conversationId === conversationId
      && pending.content === content && sameAssets && (pending.quoteKey ?? "") === quoteKey
      ? pending.key : api.newIdempotencyKey();
    pendingRef.current = { conversationId, content, key, assetIds, quoteKey };
    savePendingTurn(conversationId, content, key, assetIds, false, quoteKey);
    setSubmission({ content, assetCount: assetIds.length });
    setBusy(true); followBottom.current = true;
    if (draftEditVersion.current === submittedDraftVersion) {
      saveChatDraft(conversationId, ""); seedDraft(conversationId, "");
    }
    setSendDistillFailure(null);
    setDistillNotice(null); // 上一次整理留下的"已完成"提示到此为止，避免和新一轮混淆
    try {
      if (history.hasNewer) await loadHistory("latest");
      if (activeConversationRef.current !== conversationId) return;
      if (!skip) {
        try {
          await runStreamTurn(content, key, false, assetIds);
        } catch (error) {
          if (!(error instanceof api.DistillationRequired)) throw error;
          // 整理要求可能来自发送前或回合内预算检查；整理后用同一幂等键重试。
          setDistillNotice("正在整理记忆…（整理完成后会自动继续）");
          try {
            const result = await api.runDailyDistillation(conversationId);
            if (result.status === "blocked" || result.partial) {
              throw new Error(`尚有 ${result.remainder_messages ?? 0} 条未整理：${result.stop_reason ?? "请调整整理容量后重试"}`);
            }
            if (result.status === "not_needed") {
              // 范围已被其他页面处理完；直接重发即可。
            }
          } catch (distillError) {
            setDistillNotice(null);
            setSendDistillFailure(distillError instanceof Error ? distillError.message : "整理记忆失败");
            onError(
              (distillError instanceof Error ? distillError.message : "整理记忆失败")
              + "（草稿保留；可重试整理，或选择本次暂时继续聊天）",
            );
            if (activeConversationRef.current === conversationId) {
              if (draftEditVersion.current === submittedDraftVersion) {
                seedDraft(conversationId, content); saveChatDraft(conversationId, content);
              }
              setBusy(false);
            }
            return;
          }
          setDistillNotice(null);
          await runStreamTurn(content, key, false, assetIds);
        }
      } else {
        await runStreamTurn(content, key, true, assetIds);
      }
    } catch (error) {
      if (error instanceof DOMException && error.name === "AbortError") return;
      if (activeConversationRef.current !== conversationId) return;
      if (error instanceof api.DistillationRequired) {
        onError("整理后仍触发整理条件，请再试一次（草稿保留）");
      } else {
        onError(error instanceof Error ? `${error.message}（草稿保留；重试将复用同一请求标识）` : "发送失败，草稿已保留");
      }
      if (activeConversationRef.current === conversationId) {
        if (pendingRef.current?.key === key && draftEditVersion.current === submittedDraftVersion) {
          seedDraft(conversationId, content); saveChatDraft(conversationId, content);
        }
        setSubmission(null);
        setBusy(false);
      }
      return;
    }
    if (activeConversationRef.current === conversationId) actions.setQuote(null);
    if (personaId) void refreshCardReminders(personaId);

    clearPendingTurn(conversationId);
    if (pendingRef.current?.key === key) pendingRef.current = null;
    // 发送成功：待发附件清空（预览 object URL 一并回收）。
    if (activeConversationRef.current === conversationId) setComposerAssets((old) => {
      old.forEach((asset) => { if (asset.previewUrl) URL.revokeObjectURL(asset.previewUrl); });
      return [];
    });
    if (activeConversationRef.current === conversationId) {
      setSubmission(null); setBusy(false); setReconnecting(false);
    }
    try {
      if (activeConversationRef.current === conversationId) {
        await refreshMessages(conversationId, {fresh: true});
        const generation = messageRefreshGeneration.current;
        void api.listDailyConversations(personaId).then(chats => {
          if (activeConversationRef.current === conversationId
              && generation === messageRefreshGeneration.current) {
            setConversations(chats);
          }
        }).catch(() => { /* The formal reply is already shown; later refresh can retry metadata. */ });
      }
    } catch (error) {
      onError(error instanceof Error ? `消息已保存，但刷新显示失败：${error.message}` : "消息已保存，但刷新显示失败");
    }
  }



  // Keep the live fallback until the saved reply contains this exact attempt.
  // Old paused messages have no timeline and still need their retained draft.
  // savedLivePresentation and visibleLiveStream are computed above so useSeenReplies stays in sync.
  const selectedPersona = personas.find((item) => item.id === personaId);
  const activeConversation = conversations.find((item) => item.id === conversationId);
  const savedMode = distillStatus?.mode ?? activeConversation?.distill_mode ?? "retain";
  const card = bindings.soren === personaId ? "soren" : bindings.astar === personaId ? "astar" : undefined;
  const english = card === "soren" ? "Soren" : card === "astar" ? "Astar" : undefined;
  const name = selectedPersona?.label ?? "日常对话";
  function openFeature(next: DailyPanel) {
    if (next === "models") { void openModels(); return; }
    setPanel(next);
  }
  const memoryControls = <div className="chat-memory-controls">
    <p className="chat-setting-note">仅应用于当前会话。修改后点击保存，聊天状态栏会显示已生效的模式。</p>
    <label>整理方式<select aria-label="整理方式" value={modeDraft} disabled={savingMode || manualBusy || busy} onChange={(event) => setModeDraft(event.target.value as DailyDistillMode)}>
      <option value="retain">保留整理</option><option value="idle">空闲整理</option><option value="manual">手动整理</option>
    </select></label>
    {modeDraft === "retain" && <><p className="chat-setting-note">按工作窗口容量提醒或要求整理，整理后按完整回合保留近期原文；未整理消息积累到 100 条也会要求整理。</p>
      <label>近期保留消息数<input type="number" min={10} max={500} value={retainDraft} placeholder="默认 40" onChange={(event) => setRetainDraft(event.target.value)} /></label></>}
    {modeDraft === "idle" && <><p className="chat-setting-note">回复与工具结束后开始计算连续空闲时间，消息数量和空闲时长都达标后由后台整理。保存参数会重新起算空闲时间。</p>
      <label>空闲时长（分钟）<input type="number" min={10} max={50} value={idleMinutesDraft} placeholder="默认 20" onChange={(event) => setIdleMinutesDraft(event.target.value)} /></label>
      <label>至少积累消息数<input type="number" min={5} max={100} value={idleMessagesDraft} placeholder="默认 10" onChange={(event) => setIdleMessagesDraft(event.target.value)} /></label></>}
    {modeDraft === "manual" && <p className="chat-setting-note">由你主动整理；达到输入容量上限后需要先整理再继续。</p>}
    <button className="daily-primary" disabled={savingMode || manualBusy || busy} onClick={() => void saveModeSettings()}>{savingMode ? "保存中…" : "保存整理设置"}</button>
    {distillNotice && <p className="chat-setting-note" role="status">{distillNotice}</p>}
    {settingsRefreshFailure && <div className="chat-setting-note" role="status">
      <span>{settingsRefreshFailure}</span>
      <button type="button" className="daily-secondary" disabled={settingsRefreshing || savingMode} onClick={() => void refreshSettingsStatus()}>{settingsRefreshing ? "刷新中…" : "只读刷新状态"}</button>
    </div>}
  </div>;

  return (
    <div className="daily-shell chat-surface" data-theme={theme} data-font={preferences.fontSize} data-line-height={preferences.lineHeight}
      data-spacing={preferences.spacing} data-motion={preferences.reducedMotion ? "reduce" : "normal"}
      style={{ "--chat-art": `url("${CHAT_BACKGROUNDS[theme]}")`, "--chat-art-opacity": preferences.background / 100 } as CSSProperties}>
      <div className="chat-scenery" aria-hidden="true" />
      <main className="daily-main chat-main">
        <header className="daily-chat-head">
          <button className="chat-icon-button" aria-label="打开会话列表" aria-expanded={drawerOpen} onClick={() => setDrawerOpen(true)}><ChatIcon name="menu" /></button>
          <div className="chat-persona"><ChatAvatar card={card} label={name} /><div><strong>{name}</strong>{english && <small lang="en">{english}</small>}</div></div>
          <button className="chat-icon-button" aria-label="关闭会话，返回日常区" onClick={onBack}><ChatIcon name="close" /></button>
        </header>
        {conversationId && <ChatMemoryStatus key={`memory:${conversationId}`} status={distillStatus} mode={savedMode} busy={busy} manualBusy={manualBusy}
          onOrganize={() => void manualDistill()} onSettings={() => setSettingsPage("memory")} />}
        {contextNotice && savedMode !== "retain" && <div className="daily-distill-notice" role="status">上下文已超过建议工作窗口的 70%，可适时整理；顶栏百分比按总输入上限计算，详情见上方整理条。</div>}
        {distillNotice && <div className="daily-distill-notice" role="status" aria-live="polite">
          ✦ {distillNotice}
        </div>}
        {settingsRefreshFailure && <div className="daily-distill-notice" role="status">
          {settingsRefreshFailure}
          <button className="daily-secondary" disabled={settingsRefreshing || savingMode} onClick={() => void refreshSettingsStatus()}>{settingsRefreshing ? "刷新中…" : "只读刷新状态"}</button>
        </div>}
        {distillRefreshFailure && <div className="daily-distill-notice" role="status">
          {distillRefreshFailure}
          <button className="daily-secondary" disabled={distillRefreshing || manualBusy} onClick={() => void refreshManualDisplay()}>重试刷新显示</button>
        </div>}
        {manualCheckNotice && <div className="daily-distill-failure daily-manual-check" role="alert">
          <strong>手动整理状态待核对：{manualCheckNotice}</strong>
          <small>原文、已有结果和草稿仍保留；回执不明时先核对状态，不自动重新整理。</small>
          <div className="daily-profile-actions">
            <button className="daily-secondary" disabled={manualBusy || distillRefreshing} onClick={() => void refreshManualDisplay()}>刷新整理状态</button>
          </div>
        </div>}
        {sendDistillFailure && <div className="daily-distill-failure daily-send-distill-failure" role="alert">
          <strong>发送前整理未完成：{sendDistillFailure}</strong>
          <small>原文、草稿与已选附件仍保留；可重试整理并继续发送，或选择本次暂时继续聊天。</small>
          <div className="daily-profile-actions">
            <button className="daily-secondary" disabled={busy || manualBusy} onClick={() => void attemptSend(false)}>重试整理并发送</button>
            {pendingRef.current?.conversationId === conversationId && <button className="daily-secondary" disabled={busy} onClick={() => void attemptSend(true)}>本次暂时继续聊天</button>}
          </div>
        </div>}
        {distillFailure && <div className="daily-distill-failure" role="alert">
          <strong>整理请求未完成：{distillFailure}</strong>
          <small>原文、已有结果和草稿仍保留；可重试手动整理。</small>
          <div className="daily-profile-actions">
            <button className="daily-secondary" disabled={busy || manualBusy || distillRefreshing} onClick={() => void manualDistill()}>重试整理</button>
          </div>
        </div>}

        <ToolApprovalPanel key={`approvals:${conversationId}`} conversationId={conversationId} onResume={stream => void followApprovedCommand(stream)} />
        {toolWarnings.length > 0 && <details className="daily-card-reminder daily-tool-warning">
          <summary>工具加载 warning · {toolWarnings.length} 项，聊天可继续</summary>
          <ul>{toolWarnings.map((message, index) => <li key={index}>{message}</li>)}</ul>
        </details>}
        {unattachedCardReminderCount > 0 && <div className="daily-card-reminder" role="status" aria-live="polite">
          <strong>{unattachedCardReminderCount} 张心语卡已超过 24 小时，尚未挂靠到日常记忆。</strong>
          <span>{unattachedCardReminders.slice(0, 4).map((card) => card.title).join("、")}
            {unattachedCardReminders.length > 4 ? "…" : ""}</span>
          <small>需要时可以在对话中让助手查看并挂靠到对应记忆。</small>
        </div>}
        {cardReminderLoadError && <div className="daily-card-reminder" role="status">
          暂时无法检查未挂靠心语卡状态；请稍后刷新页面。
        </div>}

        {!personas.length && !loading ? (
          <section className="daily-welcome">
            <div className="daily-welcome-mark">A</div>
            <h2>无法打开这个人格入口</h2>
            <p>人格可能已删除，或当前入口地址无效。返回列表后可以重新选择或创建人格。</p>
            <button className="daily-primary" onClick={onBack}>返回人格入口列表</button>
          </section>
        ) : !conversationId ? (
          <section className="daily-welcome">
            <div className="daily-welcome-mark">✦</div>
            <h2>准备好开始聊天</h2>
            <p>当前人格：{selectedPersona?.label}。创建会话后即可开始。</p>
            <button className="daily-primary" onClick={() => void newConversation()}>新建会话</button>
          </section>
        ) : (
          <>
            <div className="daily-messages" ref={messageScroller} style={{ overflowAnchor: "none" }} onScroll={(event) => {
              const element = event.currentTarget;
              followBottom.current = element.scrollHeight - element.scrollTop - element.clientHeight < 100;
            }}>
              {history.hasOlder && <div className="chat-history-control"><button className="daily-secondary" disabled={history.loading} onClick={() => void browseHistory("older")}>{history.loading ? "正在加载…" : "加载更早消息"}</button></div>}
              <ActionContext.Provider value={actions.context}>
              <DailyMessageList
                messages={messages}
                hiddenMessageId={visibleLiveStream && !visibleLiveStream.stop_reason ? visibleLiveStream.assistant_message_id ?? null : null}
                liveTurnId={visibleLiveStream?.turn_id ?? null}
                personaId={personaId}
                personaLabel={selectedPersona?.label || "助手"}
                card={card}
                avatarName={name}
                processDetail={preferences.processDetail}
                autoCollapse={preferences.autoCollapse}
              />
              </ActionContext.Provider>
              {busy && submission && (!liveStream || !liveStream.user_message_id || !messages.some((m) => m.id === liveStream.user_message_id)) && (
                <div className="daily-message user daily-pending-message">
                  <div className="daily-avatar">我</div>
                  <div className="daily-message-body">
                    {!liveStream && <small>正在发送…</small>}
                    <div className="daily-message-content">{submission.content || `${submission.assetCount} 个附件`}</div>
                  </div>
                </div>
              )}
              {visibleLiveStream && <ChatStreamView state={visibleLiveStream} reconnecting={reconnecting} avatar={<ChatAvatar card={card} label={name} />} detail={preferences.processDetail} autoCollapse={preferences.autoCollapse} />}
              {busy && !liveStream && submission && <div className="daily-thinking"><span className="daily-avatar"><ChatAvatar card={card} label={name} /></span><span>正在准备回复…</span></div>}
              {history.hasNewer && <div className="chat-history-control">
                <button className="daily-secondary" disabled={history.loading} onClick={() => void browseHistory("newer")}>加载后续消息</button>
                <button className="daily-secondary" disabled={history.loading} onClick={() => void browseHistory("latest")}>回到最新</button>
              </div>}
              <div ref={bottomRef} />
            </div>
            {seenReplies.error&&<p className="chat-read-sync" role="status">回复已读状态尚未同步，会自动重试。<button type="button" onClick={seenReplies.retry}>立即重试</button></p>}
            {actions.edit && actions.edit.conversation_id === conversationId && <EditComposer
              key={actions.edit.id} message={actions.edit} busy={busy} cancel={()=>actions.setEdit(null)}
              stop={()=>void api.stopDailyTurn(conversationId).catch(e=>onError(e.message))}
              submit={(text, assets, topics)=>void actions.replace(actions.edit!, "edit_resend", text, assets, topics)}/>}
            <DailyComposer
              hidden={!!actions.edit}
              quote={actions.quote}
              cancelQuote={()=>actions.setQuote(null)}
              conversationId={conversationId}
              draftSeed={draftSeed}
              composerAssets={composerAssets}
              busy={busy}
              uploading={uploading}
              preserveDraft={preferences.preserveDraft}
              sendMode={preferences.sendMode}
              onRemoveAsset={removeComposerAsset}
              onAddFiles={addComposerFiles}
              onStop={() => {
                const stoppedSubscription = chatSubscription.current;
                void api.stopDailyTurn(conversationId).then(() => {
                  if (activeConversationRef.current !== conversationId || chatSubscription.current !== stoppedSubscription) return;
                  setDistillNotice("已请求停止，已完成的操作会保留。");
                  setLiveStream((old) => old && !terminal(old) ? { ...old, state: "stopping" } : old);
                })
                  .catch((error) => {
                    if (activeConversationRef.current === conversationId && chatSubscription.current === stoppedSubscription)
                      onError(error instanceof Error ? error.message : "停止失败");
                  });
              }}
              onEdit={() => {
                draftEditVersion.current += 1;
                const pending = pendingRef.current;
                if (pending?.conversationId === conversationId && !pending.draftEdited) {
                  pending.draftEdited = true;
                  savePendingTurn(conversationId, pending.content, pending.key, pending.assetIds, true, pending.quoteKey);
                }
              }}
              onSubmit={(rawDraft) => void attemptSend(false, rawDraft)}
            />
          </>
        )}
      </main>

      {drawerOpen && <ConversationDrawer name={name} english={english} card={card} conversations={conversations} activeId={conversationId} loading={loading}
        onClose={() => setDrawerOpen(false)} onSelect={(id) => { setConversationId(id); setDrawerOpen(false); }}
        onManage={conversation => { setDrawerOpen(false); setManagedConversation(conversation); }}
        onCreate={() => { setDrawerOpen(false); newConversation(); }}
        onFunctions={() => { setDrawerOpen(false); setFunctionsOpen(true); }} onSettings={() => { setDrawerOpen(false); setSettingsPage("main"); }} />}
      {functionsOpen && <ChatFunctionCenter onClose={() => setFunctionsOpen(false)} onOpen={openFeature} />}
      {settingsPage && <ChatSettings key={settingsPage} initialPage={settingsPage} onClose={() => setSettingsPage(null)}
        onModels={() => void openModels()} onTools={() => setPanel("tools")}
        conversationName={activeConversation?.title || (conversationId ? "新会话" : "")} modeName={MEMORY_MODE_LABELS[savedMode]} memoryControls={memoryControls} />}
      {managedConversation?.persona_id === personaId && <ConversationManageDialog key={managedConversation.id} conversation={managedConversation}
        deletionBlocked={managedConversation.id === conversationId && (busy || manualBusy)}
        onClose={() => { setManagedConversation(null); setDrawerOpen(true); }}
        onRenamed={updated => { setConversations(items => items.map(item => item.id === updated.id ? updated : item)); setManagedConversation(null); setDrawerOpen(true); }}
        onArchived={id => {
          setConversations(items => items.filter(item => item.id !== id));
          if (activeConversationRef.current === id) {
            chatSubscription.current?.abort();
            activeConversationRef.current = "";
            messageRefreshGeneration.current++;
            setMessages([]); setContextNotice(null); seedDraft(conversationId, "");
            setConversationId(conversations.find(item => item.id !== id)?.id ?? "");
          }
          setManagedConversation(null); setDrawerOpen(true);
        }} />}
      {newConvOpen && <NewConversationDialog title={newConvTitle} onTitleChange={setNewConvTitle} mode={newConvMode} minutes={newConvMinutes} messages={newConvMessages}
        creating={creatingConversation} onModeChange={setNewConvMode} onMinutesChange={setNewConvMinutes}
        onMessagesChange={setNewConvMessages} onCreate={confirmNewConversation} onClose={() => setNewConvOpen(false)} />}

      {panel === "models" && <DailyModelSettings {...modelSettings} onClose={() => setPanel(null)} />}
      {panel && panel !== "models" && <DailyFeaturePanel panel={panel} personaId={personaId} conversationId={conversationId}
        conversations={conversations} promptKey={promptKey} onError={onError} closePanel={closePanel}
        registerMemoryGuard={registerMemoryGuard} jumpToMessage={jumpToMessage}
        onModels={() => { if (memoryCloseGuard.current()) void openModels(); }}
        onCoreUpdated={(updated) => setPersonas((items) => items.map((item) => (item.id === updated.id ? updated : item)))}
        onOpenPrompts={(key) => { if (memoryCloseGuard.current()) { setPromptKey(key); setPanel("memoryPrompts"); } }}
        initialSelection={initialPanel === "memoryCenter" && initialMemoryKind && initialMemoryId ? { kind: initialMemoryKind, id: initialMemoryId, title: "通知关联记录" } : undefined}
        initialKind={panel === "memoryCenter" && initialMemoryKind ? initialMemoryKind : panel === "topicDigest" ? "topic" : panel === "reflectionReview" ? "card" : panel === "cognitionReview" ? "cognition" : "batch"} />}
    </div>
  );
}


const timeFormatCache = new Map<string, { full: string; short: string }>();
function formatMessageTimes(iso: string): { full: string; short: string } {
  const cached = timeFormatCache.get(iso);
  if (cached) return cached;
  const date = new Date(iso);
  const value = {
    full: date.toLocaleString("zh-CN"),
    short: date.toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit" }),
  };
  if (timeFormatCache.size >= 500) timeFormatCache.clear();
  timeFormatCache.set(iso, value);
  return value;
}

const DailyMessageRow = memo(function DailyMessageRow({
  message, liveTurnId, personaId, personaLabel, card, avatarName, processDetail, autoCollapse,
}: {
  message: DailyMessage;
  liveTurnId: string | null | undefined;
  personaId: string;
  personaLabel: string;
  card: api.DailyHomeCard | null | undefined;
  avatarName: string;
  processDetail: "compact" | "detailed";
  autoCollapse: boolean;
}) {
  const menu = useMessageMenu(message);
  if (message.source_kind === "cognition_introspect") {
    const firstLine = (message.content || "").split("\n")[0] || "夜间认知内省";
    const timeLabel = new Date(message.created_at).toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit" });
    return (
      <details className="daily-wake-notice daily-introspect-notice" data-message-id={message.id}>
        <summary>
          <span>{firstLine}</span>
          <time>{timeLabel}</time>
        </summary>
        <pre className="daily-introspect-body">{message.content}</pre>
      </details>
    );
  }
  if (message.source_kind === "autonomous_wake" || message.role === "system") {
    return (
      <div className="daily-wake-notice" data-message-id={message.id} role="status">
        <span>{message.content}</span>
        <time>{new Date(message.created_at).toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit" })}</time>
      </div>
    );
  }
  const times = formatMessageTimes(message.created_at);
  return (
    <>
    <article id={`msg-${message.id}`} className={`daily-message ${message.role}`}>
      <div className="daily-avatar">{message.role === "user" ? "我" : <ChatAvatar card={card ?? undefined} label={avatarName} />}</div>
      <div className="daily-message-column">
        <div className="daily-message-body" {...menu.gesture}>
          <div className="daily-message-meta">
            {message.role === "user" ? "你" : personaLabel}
            <time dateTime={message.created_at} title={times.full}>{times.short}</time>
            {menu.controls}
          </div>
          {menu.quoted}
          {message.role === "assistant" && message.presentation_attempts?.length ? (
            <MessagePresentation
              key={`${message.conversation_id}:${message.id}:${message.fingerprint}`}
              conversation={message.conversation_id}
              turn={message.turn_id}
              attempts={message.presentation_attempts}
              detail={processDetail}
              autoCollapse={autoCollapse}
            />
          ) : message.content && (
            message.role === "assistant"
              ? <MarkdownMessage content={message.content} />
              : <div className="daily-message-content">{message.content}</div>
          )}
          {message.assets && message.assets.length > 0 && <MessageAssetList personaId={personaId} assets={message.assets} />}
          {message.role === "assistant" && message.model_name && <small className="daily-model-stamp">{message.model_name}</small>}
        </div>
        {message.role === "assistant" && <MessageRecall key={`${message.conversation_id}:${message.id}:${message.fingerprint}`} conversationId={message.conversation_id} messageId={message.id} />}
        {message.replacement_failed && <p className="unfinished-note">本次替换未完成，已保留原回答。</p>}
        {message.role === "assistant" && !message.presentation_attempts?.length && (message.tool_call_count ?? 0) > 0 && (
          <MessageTools key={`tools:${message.id}`} conversationId={message.conversation_id} messageId={message.id} count={message.tool_call_count!} />
        )}
        {message.role === "assistant" && <span data-seen-reply={message.id} className="chat-seen-marker" aria-hidden="true" />}
      </div>
    </article>
    {message.role === "user" && (message.unfinished || !!message.presentation_attempts?.length)
      && liveTurnId !== message.turn_id && <article className="daily-message assistant chat-unfinished">
        <div className="daily-avatar"><ChatAvatar card={card ?? undefined} label={avatarName}/></div>
        <div className="daily-message-column"><div className="daily-message-body">
          <div className="daily-message-meta">{personaLabel}</div>
          {!!message.presentation_attempts?.length && <MessagePresentation
            key={message.presentation_attempts[0].attempt_id} conversation={message.conversation_id}
            turn={message.turn_id} attempts={message.presentation_attempts} detail={processDetail} autoCollapse={autoCollapse}/>}
          <p className="unfinished-note" role="alert">{message.unfinished === "reasoning_only" ? "这次没有生成回复正文。"
            : message.unfinished === "server_interrupted" ? "服务重启中断了本次回复，已保留过程。"
            : message.unfinished === "interrupted" ? "回复已中断。"
            : message.unfinished === "model_provider_failed" ? "模型未能完成回复。" : "本轮未完成。"}</p>
          {menu.retry}
        </div></div>
      </article>}
    </>
  );
});

const DailyMessageList = memo(function DailyMessageList({
  messages, hiddenMessageId, liveTurnId, personaId, personaLabel, card, avatarName, processDetail, autoCollapse,
}: {
  messages: DailyMessage[];
  hiddenMessageId: string | null;
  liveTurnId: string | null | undefined;
  personaId: string;
  personaLabel: string;
  card: api.DailyHomeCard | null | undefined;
  avatarName: string;
  processDetail: "compact" | "detailed";
  autoCollapse: boolean;
}) {
  return (
    <>
      {messages
        .filter((message) => message.id !== hiddenMessageId)
        .map((message) => (
          <DailyMessageRow
            key={message.id}
            message={message}
            liveTurnId={message.role === "user" ? liveTurnId : null}
            personaId={personaId}
            personaLabel={personaLabel}
            card={card}
            avatarName={avatarName}
            processDetail={processDetail}
            autoCollapse={autoCollapse}
          />
        ))}
    </>
  );
});

function DailyComposer({
  conversationId, draftSeed, composerAssets, busy, uploading, preserveDraft, sendMode,
  onRemoveAsset, onAddFiles, onStop, onSubmit, onEdit, hidden, quote, cancelQuote,
}: {
  hidden: boolean;
  quote: DailyMessage | null;
  cancelQuote: () => void;
  conversationId: string;
  draftSeed: { seq: number; conversationId: string; value: string };
  composerAssets: ComposerAsset[];
  busy: boolean;
  uploading: boolean;
  preserveDraft: boolean;
  sendMode: "enter" | "modified";
  onRemoveAsset: (localKey: string) => void;
  onAddFiles: (files: FileList | null) => void;
  onStop: () => void;
  onSubmit: (rawDraft: string) => void;
  onEdit: () => void;
}) {
  const [draft, setDraft] = useState("");
  const [attachmentsOpen, setAttachmentsOpen] = useState(false);
  const debounceTimer = useRef<number | undefined>(undefined);
  const pendingSave = useRef<{ cid: string; text: string } | null>(null);

  const cancelPendingSave = useCallback(() => {
    if (debounceTimer.current !== undefined) {
      window.clearTimeout(debounceTimer.current);
      debounceTimer.current = undefined;
    }
    pendingSave.current = null;
  }, []);

  const flushPendingSave = useCallback(() => {
    if (debounceTimer.current !== undefined) {
      window.clearTimeout(debounceTimer.current);
      debounceTimer.current = undefined;
    }
    if (pendingSave.current && preserveDraft) {
      saveChatDraft(pendingSave.current.cid, pendingSave.current.text);
    }
    pendingSave.current = null;
  }, [preserveDraft]);

  useEffect(() => {
    if (pendingSave.current && pendingSave.current.cid !== conversationId) {
      flushPendingSave();
    }
    if (draftSeed.conversationId === conversationId) {
      cancelPendingSave();
      setDraft(draftSeed.value);
    }
  }, [conversationId, draftSeed, cancelPendingSave, flushPendingSave]);

  useEffect(() => {
    const handlePageHide = () => flushPendingSave();
    window.addEventListener("pagehide", handlePageHide);
    return () => {
      window.removeEventListener("pagehide", handlePageHide);
      flushPendingSave();
    };
  }, [flushPendingSave]);

  function handleDraftChange(next: string) {
    onEdit();
    setDraft(next);
    if (!preserveDraft) return;
    pendingSave.current = { cid: conversationId, text: next };
    if (debounceTimer.current !== undefined) window.clearTimeout(debounceTimer.current);
    debounceTimer.current = window.setTimeout(() => {
      debounceTimer.current = undefined;
      if (pendingSave.current) {
        saveChatDraft(pendingSave.current.cid, pendingSave.current.text);
        pendingSave.current = null;
      }
    }, 300);
  }

  function handleFormSubmit(event: FormEvent) {
    event.preventDefault();
    if (busy || uploading) return;
    cancelPendingSave();
    onSubmit(draft);
  }

  return (
    <form className="daily-composer" hidden={hidden} onSubmit={handleFormSubmit}>
      {quote && quote.conversation_id === conversationId && <div className="message-draft-bar">
        <span>引用{quote.role==="user"?"你":"人格"}　{Array.from(quote.content).slice(0,80).join("") || "［附件］"}</span>
        <button type="button" disabled={busy} onClick={cancelQuote}>取消引用</button>
      </div>}
      {composerAssets.length > 0 && <div className="daily-composer-assets">
        {composerAssets.map((asset) => (
          <div key={asset.localKey} className={`daily-composer-asset ${asset.state}`}>
            {asset.kind === "image" && asset.previewUrl
              ? <img src={asset.previewUrl} alt={asset.filename} />
              : <span className="daily-asset-icon">{asset.kind === "image" ? "🖼" : "📄"}</span>}
            <span className="daily-asset-name" title={asset.filename}>{asset.filename}</span>
            <small>{asset.state === "ready" ? "已就绪"
              : asset.state === "error" ? (asset.errorMessage ?? "上传失败")
              : "待上传"}</small>
            <button
              type="button" className="daily-icon-btn small-icon"
              title="移除附件" aria-label={`移除附件 ${asset.filename}`}
              disabled={busy || uploading}
              onClick={() => onRemoveAsset(asset.localKey)}
            >×</button>
          </div>
        ))}
      </div>}
      <textarea
        value={draft} onChange={(event) => handleDraftChange(event.target.value)}
        placeholder={composerAssets.length > 0 ? "可补充文字，或直接发送附件…" : "发送消息…"}
        rows={1} maxLength={20000} aria-label="消息内容" onKeyDown={(event) => {
          if (event.nativeEvent.isComposing || event.key !== "Enter" || matchMedia("(pointer: coarse)").matches) return;
          const modified = event.ctrlKey || event.metaKey;
          if ((sendMode === "enter" && !event.shiftKey) || (sendMode === "modified" && modified)) {
            event.preventDefault(); event.currentTarget.form?.requestSubmit();
          }
        }}
      />
      <div className="daily-composer-foot">
        <div className="daily-composer-tools">
          <button type="button" className="chat-icon-button chat-attach-toggle" aria-label="添加附件" aria-expanded={attachmentsOpen} onClick={() => setAttachmentsOpen(!attachmentsOpen)}><ChatIcon name="plus" /></button>
          <button
            type="button" className={`daily-icon-btn chat-attachment-choice ${attachmentsOpen ? "is-open" : ""}`} title="添加图片" aria-label="添加图片"
            disabled={busy || uploading} onClick={() => document.getElementById("daily-image-input")?.click()}
          ><ChatIcon name="image" /></button>
          <button
            type="button" className={`daily-icon-btn chat-attachment-choice ${attachmentsOpen ? "is-open" : ""}`} title="添加文件" aria-label="添加文件"
            disabled={busy || uploading} onClick={() => document.getElementById("daily-file-input")?.click()}
          ><ChatIcon name="file" /></button>
          <input
            id="daily-image-input" type="file" accept="image/jpeg,image/png,image/gif,image/webp"
            multiple hidden disabled={busy || uploading}
            onChange={(event) => { onAddFiles(event.target.files); event.target.value = ""; }}
          />
          <input
            id="daily-file-input" type="file" multiple hidden disabled={busy || uploading}
            onChange={(event) => { onAddFiles(event.target.files); event.target.value = ""; }}
          />
          <span className="chat-send-hint">{uploading ? "附件上传中…" : sendMode === "enter" ? "Enter 发送 · Shift + Enter 换行" : "Ctrl / ⌘ + Enter 发送"}</span>
        </div>
        {busy ? <button type="button" className="daily-secondary chat-stop-button" onClick={onStop} aria-label="停止" title="停止回复">停止</button> : <button
          className="daily-primary chat-send-button" aria-label="发送" title="发送"
          disabled={busy || uploading || (!draft.trim() && composerAssets.length === 0)}
        >
          <ChatIcon name="send" />
        </button>}
      </div>
    </form>
  );
}
