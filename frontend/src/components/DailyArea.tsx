import { useSeenReplies } from "../ui/useSeenReplies";
import { FormEvent, useCallback, useEffect, useRef, useState, type CSSProperties } from "react";
import * as api from "../api";
import type { DailyConversation, DailyDistillMode, DailyDistillationStatus, DailyEvent, DailyMessage, DailyMessageAsset, DailyModelProfile, DailyPersona, UnattachedEmotionCardReminder } from "../api";
import ToolPackagesPanel from "./ToolPackagesPanel";
import DomainsPanel from "./DomainsPanel";
import MemoryCenter from "./MemoryCenter";
import MemoryPrompts from "./MemoryPrompts";
import AlbumPanel from "./AlbumPanel";
import ChatStreamView from "./ChatStreamView";
import MarkdownMessage from "./MarkdownMessage";
import { follow, terminal, throwIfFailed } from "../dailyStreaming";
import DailyModelSettings, { type ModelDraft, type ModelNotice } from "./DailyModelSettings";
import { ChatAvatar, ChatIcon, ChatOverlay } from "./ChatChrome";
import { ConversationDrawer, ChatFunctionCenter, type DailyPanel } from "./ChatNavigation";
import ChatSettings from "./ChatSettings";
import MessageRecall from "./MessageRecall";
import ChatMemoryStatus, { MEMORY_MODE_LABELS } from "./ChatMemoryStatus";
import { useChatPreferences, readChatDraft, saveChatDraft } from "../ui/chatPreferences";
import { CHAT_BACKGROUNDS } from "../ui/chatBackgrounds";
import { useTheme } from "../ui/useTheme";
import "./DailyChat.css";

type Props = { personaId: string; initialConversationId?: string; initialMessageId?: string; initialPanel?: "models"|"memoryCenter"; initialMemoryKind?: "batch"|"topic"|"material"; initialMemoryId?: string; initialSettings?:"memory"; onBack: () => void; onError: (message: string | null) => void };

const AI_PERSONA_SECTIONS = [
  ["identity_core", "核心身份"],
  ["relationship_core", "关系锚点"],
  ["personality_core", "人格与判断"],
  ["communication_style", "表达与互动方式"],
  ["boundaries_and_forbidden", "边界与禁令"],
  ["relationship_protocol", "关系约定"],
  ["tool_and_capability_rules", "能力与工具规则"],
  ["prompt_hygiene_rules", "提示边界"],
  ["evolution_notes", "补充备注"],
] as const;
const USER_PROFILE_SECTIONS = [
  ["basic_profile", "基础资料"],
  ["life_context", "生活与作息"],
  ["preferences_and_relationship", "偏好与关系期待"],
  ["additional_notes", "补充"],
] as const;

const PANEL_TITLES: Record<DailyPanel, string> = {
  memoryCenter: "记忆总览",
  memoryPrompts: "记忆提示词",
  worldbook: "世界书",
  models: "模型配置",
  tools: "外部工具包",
  domains: "域",
  materialPool: "材料与归属",
  topicDigest: "主题摘要",
  reflectionReview: "反思整理",
  cognitionReview: "认知与整理",
  album: "相册",
};

/** 刷新后接管"整理仍在进行"的轮询间隔：状态以服务端为准，完成后就地更新提示。 */
const DISTILL_POLL_INTERVAL_MS = 2000;

function pendingStorageKey(conversationId: string) {
  return `aevora_daily_pending:${conversationId}`;
}

function savePendingTurn(conversationId: string, content: string, key: string, assetIds: string[]) {
  try {
    window.sessionStorage.setItem(
      pendingStorageKey(conversationId),
      JSON.stringify({ content, key, assetIds }),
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
    const value = JSON.parse(raw) as { content?: unknown; key?: unknown; assetIds?: unknown };
    const assetIds = Array.isArray(value.assetIds)
      ? value.assetIds.filter((item): item is string => typeof item === "string") : [];
    return typeof value.content === "string" && typeof value.key === "string"
      ? { conversationId, content: value.content, key: value.key, assetIds }
      : null;
  } catch {
    return null;
  }
}

// ── 附件（方案 §10：输入区多图预览、文件卡片、移除、失败提示、单独发送）──

/** 历史消息里的附件渲染：图片走缩略图 + 点击放大，文件显示卡片 + 下载。 */
function MessageAssetList({ personaId, assets }: { personaId: string; assets: DailyMessageAsset[] }) {
  const [urls, setUrls] = useState<Record<string, string>>({});
  const [lightboxUrl, setLightboxUrl] = useState<string | null>(null);
  const urlsRef = useRef<string[]>([]);

  useEffect(() => {
    let current = true;
    assets.filter((asset) => asset.kind === "image").forEach((asset) => {
      api.fetchDailyAssetUrl(personaId, asset.asset_id, "thumbnail").then((url) => {
        if (!current) { URL.revokeObjectURL(url); return; }
        urlsRef.current.push(url);
        setUrls((old) => ({ ...old, [asset.asset_id]: url }));
      }).catch(() => { /* 单张加载失败显示占位 */ });
    });
    return () => {
      current = false;
      urlsRef.current.forEach((url) => URL.revokeObjectURL(url));
      urlsRef.current = [];
    };
  }, [assets, personaId]);

  const openOriginal = (assetId: string) => {
    api.fetchDailyAssetUrl(personaId, assetId, "content").then((url) => {
      setLightboxUrl(url);
    }).catch(() => { /* 打不开就保持现状 */ });
  };
  const closeLightbox = () => {
    if (lightboxUrl) URL.revokeObjectURL(lightboxUrl);
    setLightboxUrl(null);
  };

  if (assets.length === 0) return null;
  return (
    <div className="daily-message-assets">
      {assets.filter((asset) => asset.kind === "image").map((asset) => (
        <button
          key={asset.asset_id} type="button" className="daily-message-image"
          title="查看原图" onClick={() => openOriginal(asset.asset_id)}
        >
          {urls[asset.asset_id]
            ? <img src={urls[asset.asset_id]} alt={asset.original_filename ?? "图片"} loading="lazy" />
            : <span className="daily-asset-loading">…</span>}
        </button>
      ))}
      {assets.filter((asset) => asset.kind === "file").map((asset) => (
        <div key={asset.asset_id} className="daily-asset-card">
          <span className="daily-asset-icon">📄</span>
          <span className="daily-asset-name">{asset.original_filename ?? asset.asset_id}</span>
          <small>{asset.size_bytes < 1024 * 1024
            ? `${(asset.size_bytes / 1024).toFixed(1)} KB`
            : `${(asset.size_bytes / 1024 / 1024).toFixed(1)} MB`}</small>
          <button
            type="button" className="daily-icon-btn small-icon" title="下载"
            onClick={() => void api.downloadDailyAsset(
              personaId, asset.asset_id, asset.original_filename ?? asset.asset_id,
            )}
          >↓</button>
        </div>
      ))}
      {lightboxUrl && <div
        className="daily-modal-backdrop" role="dialog" aria-modal="true" aria-label="查看图片"
        onMouseDown={(event) => { if (event.target === event.currentTarget) closeLightbox(); }}
      >
        <div className="daily-album-lightbox">
          <header><span>原图</span><button className="daily-icon-btn" onClick={closeLightbox}>×</button></header>
          <img src={lightboxUrl} alt="原图" />
        </div>
      </div>}
    </div>
  );
}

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
  const [functionsOpen, setFunctionsOpen] = useState(false);
  const [settingsPage, setSettingsPage] = useState<"main" | "memory" | null>(null);
  const [attachmentsOpen, setAttachmentsOpen] = useState(false);
  const [bindings, setBindings] = useState<api.DailyHomeBindings>({ soren: null, astar: null });
  const [personas, setPersonas] = useState<DailyPersona[]>([]);
  const [personaId, setPersonaId] = useState("");
  const [conversations, setConversations] = useState<DailyConversation[]>([]);
  const [conversationId, setConversationId] = useState("");
  const [messages, setMessages] = useState<DailyMessage[]>([]);
  const [events, setEvents] = useState<DailyEvent[]>([]);
  const [unattachedCardReminders, setUnattachedCardReminders] = useState<UnattachedEmotionCardReminder[]>([]);
  const [unattachedCardReminderCount, setUnattachedCardReminderCount] = useState(0);
  const [cardReminderLoadError, setCardReminderLoadError] = useState(false);
  const [draft, setDraft] = useState("");
  const [busy, setBusy] = useState(false);
  const [liveStream, setLiveStream] = useState<api.ChatStreamState | null>(null);
  const [reconnecting, setReconnecting] = useState(false);
  const chatSubscription = useRef<AbortController | null>(null);
  const followBottom = useRef(true);
  const lastDistillSeq = Math.max(0, ...events.filter((event) => event.type === "daily.distillation.succeeded").map((event) => event.seq));
  const contextNotice = events.filter((event) => event.type === "daily.context.notice" && event.seq > lastDistillSeq).slice(-1)[0];
  const [distillNotice, setDistillNotice] = useState<string | null>(null);
  const [distillFailure, setDistillFailure] = useState<string | null>(null);
  const [retainDraft, setRetainDraft] = useState("");
  // 整理模式（按窗口保存）。draft 与已保存值是两件事：改完要点保存才生效，
  // 否则"改一下就跑一次整理"会让人没法安心填数字。
  const [modeDraft, setModeDraft] = useState<DailyDistillMode>("retain");
  const [idleMinutesDraft, setIdleMinutesDraft] = useState("");
  const [idleMessagesDraft, setIdleMessagesDraft] = useState("");
  const [savingMode, setSavingMode] = useState(false);
  const [distillStatus, setDistillStatus] = useState<DailyDistillationStatus | null>(null);
  const [manualBusy, setManualBusy] = useState(false);
  const [newConvOpen, setNewConvOpen] = useState(false);
  const [creatingConversation, setCreatingConversation] = useState(false);
  const [newConvMode, setNewConvMode] = useState<DailyDistillMode>("retain");
  const [newConvMinutes, setNewConvMinutes] = useState("20");
  const [newConvMessages, setNewConvMessages] = useState("10");
  const [loading, setLoading] = useState(true);
  const [panel, setPanel] = useState<DailyPanel | null>(null);
  const [promptKey,setPromptKey] = useState("distill");
  const memoryCloseGuard = useRef<() => boolean>(() => true);
  const registerMemoryGuard = useCallback((guard: () => boolean) => { memoryCloseGuard.current = guard; }, []);
  const closePanel = () => {
    if (!memoryCloseGuard.current()) return;
    setPanel(null);
  };
  const [worldbook, setWorldbook] = useState<DailyPersona | null>(null);
  const [profiles, setProfiles] = useState<DailyModelProfile[]>([]);
  const [profileDrafts, setProfileDrafts] = useState<Record<string, ModelDraft>>({});
  const [availableModels, setAvailableModels] = useState<Record<string, string[]>>({});
  const [fetchingModels, setFetchingModels] = useState("");
  const [modelNotices, setModelNotices] = useState<Record<string, ModelNotice>>({});
  const [savingProfile, setSavingProfile] = useState("");
  const [saving, setSaving] = useState(false);
  const pendingRef = useRef<{ conversationId: string; content: string; key: string; assetIds: string[] } | null>(null);
  const bottomRef = useRef<HTMLDivElement>(null);
  const activeConversationRef = useRef("");
  // 输入区待发附件；发送前统一上传（后端同内容幂等），发送失败保留重试。
  const [composerAssets, setComposerAssets] = useState<ComposerAsset[]>([]);
  const [uploading, setUploading] = useState(false);
  const composerSeq = useRef(0);
  // 相册「回到来源消息」的目标；消息列表就绪后滚动定位一次。
  const [jumpTarget, setJumpTarget] = useState<string | null>(null);
  useSeenReplies(conversationId, messages.filter(m=>m.role==="assistant"&&!(liveStream&&!liveStream.stop_reason&&m.id===liveStream.assistant_message_id)).map(m=>m.id), !loading&&!drawerOpen&&!functionsOpen&&!settingsPage&&!panel&&!newConvOpen);
  const openedNotificationTarget = useRef(false);
  useEffect(()=>{
    if(loading||!personaId||openedNotificationTarget.current)return;
    openedNotificationTarget.current=true;
    if(initialPanel==="models")void openModels();
    else if(initialPanel==="memoryCenter")setPanel("memoryCenter");
    if(initialSettings)setSettingsPage(initialSettings);
  },[loading,personaId,initialPanel,initialSettings]);

  const pendingJump = useRef<{ conversationId: string; messageId: string } | null>(initialConversationId && initialMessageId ? { conversationId: initialConversationId, messageId: initialMessageId } : null);

  const refreshMessages = useCallback(async (id: string) => {
    const [nextMessages, nextEvents, nextStatus] = await Promise.all([api.listDailyMessages(id), api.listDailyEvents(id), api.getDailyDistillationStatus(id).catch(() => null)]);
    if (activeConversationRef.current === id) {
      setMessages(nextMessages);
      setEvents(nextEvents.events);
      if (nextStatus) setDistillStatus(nextStatus);
    }
  }, []);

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

  const loadPersonas = useCallback(async (preferredId: string) => {
    setLoading(true);
    try {
      const list = await api.listDailyPersonas();
      setPersonas(list);
      const nextId = list.some((p) => p.id === preferredId) ? preferredId : "";
      setPersonaId(nextId);
      if (nextId) {
        setWorldbook(list.find((p) => p.id === nextId) ?? null);
        const chats = await api.listDailyConversations(nextId);
        setConversations(chats);
        let lastId = "";
        try { lastId = sessionStorage.getItem(`aevora_chat_last:${nextId}`) ?? ""; } catch { /* Optional navigation memory. */ }
        setConversationId((oldId) => chats.some((c) => c.id === oldId) ? oldId : chats.some((c) => c.id === initialConversationId) ? initialConversationId! : chats.find((c) => c.id === lastId)?.id ?? chats[0]?.id ?? "");
      } else {
        setConversations([]);
        setConversationId("");
        onError("这个人格入口不存在或已不可用，请返回入口列表重新选择。");
      }
    } catch (error) {
      onError(error instanceof Error ? error.message : "加载日常区失败");
    } finally {
      setLoading(false);
    }
  }, [onError, initialConversationId]);

  useEffect(() => { void loadPersonas(requestedPersonaId); }, [loadPersonas, requestedPersonaId]);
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
    activeConversationRef.current = conversationId;
    // 换会话：清空上一窗口的待发附件（回收本地预览），重置跳转目标。
    setComposerAssets((old) => {
      old.forEach((asset) => { if (asset.previewUrl) URL.revokeObjectURL(asset.previewUrl); });
      return [];
    });
    setJumpTarget(pendingJump.current?.conversationId === conversationId ? pendingJump.current.messageId : null);
    if (conversationId) pendingJump.current = null;
    chatSubscription.current?.abort();
    setLiveStream(null); setBusy(false); setReconnecting(false);
    if (!conversationId) { setMessages([]); setEvents([]); pendingRef.current = null; return; }
    const subscription = new AbortController();
    chatSubscription.current = subscription;
    // Resolve any existing turn before allowing a second submission or draft edits.
    setBusy(true);
    const pending = readPendingTurn(conversationId);
    pendingRef.current = pending;
    setDraft(pending?.content ?? (preferences.preserveDraft ? readChatDraft(conversationId) : ""));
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
    void refreshMessages(conversationId).catch((error) => onError(error.message));
    // Restore by lookup only. A subscription never starts/retries execution.
    void (async () => {
      try {
        const initial = pending ? await api.lookupDailyTurn(conversationId, pending.key)
          : await api.currentDailyTurn(conversationId);
        if (!initial || subscription.signal.aborted || chatSubscription.current !== subscription) return;
        if (initial.state === "completed") {
          if (initial.stop_reason) setLiveStream(initial);
          if (pending) { clearPendingTurn(conversationId); pendingRef.current = null; setDraft(""); setComposerAssets([]); }
          await refreshMessages(conversationId); return;
        }
        setBusy(!terminal(initial)); setLiveStream(initial);
        const result = await follow(initial, subscription.signal, (state, recovering) => {
          if (!subscription.signal.aborted && chatSubscription.current === subscription) {
            setLiveStream(state); setReconnecting(recovering);
          }
        });
        if (subscription.signal.aborted || chatSubscription.current !== subscription) return;
        if (result.state === "completed") {
          await refreshMessages(conversationId);
          if (subscription.signal.aborted || chatSubscription.current !== subscription) return;
          setLiveStream(result.stop_reason ? result : null);
          if (pending) { clearPendingTurn(conversationId); pendingRef.current = null; setDraft(""); setComposerAssets([]); }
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
        if (document.hidden) return;
        const status = await api.getDailyDistillationStatus(conversationId);
        if (cancelled || activeConversationRef.current !== conversationId) return;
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
        setDistillNotice(sawRunning ? "记忆已整理完成，可以继续发送" : null);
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
  }, [conversationId, onError, refreshMessages, personaId]); // conversations 仅用于取初值，避免输入时被重置
  // eslint-disable-next-line react-hooks/exhaustive-deps
  useEffect(() => {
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
    setNewConvMinutes("20");
    setNewConvMessages("10");
    setNewConvOpen(true);
  }

  async function confirmNewConversation() {
    if (!personaId || creatingConversation) return;
    setCreatingConversation(true);
    try {
      const conversation = await api.createDailyConversation(personaId, {
        mode: newConvMode,
        idleMinutes: newConvMode === "idle" ? Number(newConvMinutes) : null,
        idleMinMessages: newConvMode === "idle" ? Number(newConvMessages) : null,
      });
      setConversations((items) => [conversation, ...items]);
      setConversationId(conversation.id);
      setMessages([]);
      setEvents([]);
      setDraft("");
      setNewConvOpen(false);
    } catch (error) { onError(error instanceof Error ? error.message : "创建会话失败"); }
    finally { setCreatingConversation(false); }
  }

  /** 保存整理方式与参数。切到空闲模式或改参数，后端会重新起算空闲时间。 */
  async function saveModeSettings() {
    if (!conversationId) return;
    const minutes = idleMinutesDraft.trim() === "" ? null : Number(idleMinutesDraft);
    const messages = idleMessagesDraft.trim() === "" ? null : Number(idleMessagesDraft);
    if (modeDraft === "idle" && minutes !== null && (!Number.isInteger(minutes) || minutes < 10 || minutes > 50)) {
      onError("空闲时长必须在 10 到 50 分钟之间"); return;
    }
    if (modeDraft === "idle" && messages !== null && (!Number.isInteger(messages) || messages < 5 || messages > 100)) {
      onError("未整理消息下限必须在 5 到 100 条之间"); return;
    }
    setSavingMode(true);
    try {
      const body: Parameters<typeof api.updateDailyConversationSettings>[1] = {
        distill_mode: modeDraft,
      };
      if (modeDraft === "retain") {
        const retain = retainDraft.trim() === "" ? null : Number(retainDraft);
        if (retain !== null && (!Number.isInteger(retain) || retain < 10 || retain > 500)) {
          onError("保留消息数必须在 10 到 500 之间");
          setSavingMode(false);
          return;
        }
        body.retain_count = retain;
      } else if (modeDraft === "idle") {
        body.distill_idle_minutes = minutes;
        body.distill_idle_min_messages = messages;
      }
      const updated = await api.updateDailyConversationSettings(conversationId, body);
      setConversations((items) => items.map((item) => (item.id === updated.id ? updated : item)));
      setDistillStatus(await api.getDailyDistillationStatus(conversationId));
      setDistillNotice(modeDraft === "idle" ? "已保存；空闲时间从现在重新开始计算" : "整理设置已保存");
      onError(null);
    } catch (error) {
      onError(error instanceof Error ? error.message : "保存整理方式失败");
    } finally { setSavingMode(false); }
  }

  /** 手动整理：只有这个入口能跳过自动门槛，锁与容量校验一个都不少。 */
  async function manualDistill() {
    if (!conversationId || manualBusy) return;
    setManualBusy(true);
    setDistillFailure(null);
    setDistillNotice("正在整理记忆…");
    try {
      const result = await api.runDailyDistillation(conversationId, "manual");
      if (result.status === "blocked") {
        setDistillNotice(`尚有 ${result.remainder_messages ?? 0} 条未整理：${result.stop_reason ?? "单个完整回合无法装入本批"}`);
      } else if (result.status === "not_needed") {
        setDistillNotice("暂无未整理消息");
      } else if (result.status === "succeeded") {
        setDistillNotice(
          result.remainder_messages
            ? `本次整理 ${result.message_count ?? 0} 条，尚余 ${result.remainder_messages} 条未整理（原文仍完整保留）`
            : `本次整理 ${result.message_count ?? 0} 条，已全部整理`,
        );
      } else {
        setDistillNotice(null);
      }
      await refreshMessages(conversationId);
      setDistillStatus(await api.getDailyDistillationStatus(conversationId));
      if (personaId) setConversations(await api.listDailyConversations(personaId));
    } catch (error) {
      setDistillNotice(null);
      setDistillFailure(error instanceof Error ? error.message : "整理记忆失败");
    } finally { setManualBusy(false); }
  }

  async function send(event: FormEvent) {
    event.preventDefault();
    await attemptSend(false);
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
    if (targetConversationId === conversationId) {
      await refreshMessages(targetConversationId).catch(() => { /* 已有列表也可定位 */ });
    } else {
      pendingJump.current = { conversationId: targetConversationId, messageId };
      setConversationId(targetConversationId); // 切换 effect 会加载消息
    }
    setJumpTarget(messageId);
  }

  async function runStreamTurn(content: string, key: string, skip: boolean, assetIds: string[]) {
    chatSubscription.current?.abort();
    const subscription = new AbortController(); chatSubscription.current = subscription;
    const conv = conversationId;
    let initial: api.ChatStreamState;
    try { initial = await api.startDailyTurn(conv, content, key, skip, assetIds); }
    catch (error) {
      if (subscription.signal.aborted || activeConversationRef.current !== conv) throw new DOMException("订阅已结束", "AbortError");
      if (error instanceof api.ApiError || error instanceof api.DistillationRequired) throw error;
      initial = await api.lookupDailyTurn(conv, key);
    }
    if (activeConversationRef.current !== conv || subscription.signal.aborted) throw new DOMException("订阅已结束", "AbortError");
    setLiveStream(initial);
    void refreshMessages(conv).catch(() => {});
    const result = await follow(initial, subscription.signal, (state, recovering) => {
      if (activeConversationRef.current === conv && chatSubscription.current === subscription) {
        setLiveStream(state); setReconnecting(recovering);
      }
    });
    if (subscription.signal.aborted || activeConversationRef.current !== conv) throw new DOMException("订阅已结束", "AbortError");
    throwIfFailed(result);
  }

  /** 提交一轮聊天。skip=true 表示"本次暂时继续聊天"（跳过蒸馏检查，不改变进度）。 */
  async function attemptSend(skip: boolean) {
    if (!conversationId || busy || uploading) return;
    if (!draft.trim() && composerAssets.length === 0) return;
    const content = draft.trim();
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
    const key = pending && pending.conversationId === conversationId
      && pending.content === content && sameAssets
      ? pending.key : api.newIdempotencyKey();
    pendingRef.current = { conversationId, content, key, assetIds };
    savePendingTurn(conversationId, content, key, assetIds);
    setBusy(true); followBottom.current = true;
    setDistillFailure(null);
    setDistillNotice(null); // 上一次整理留下的"已完成"提示到此为止，避免和新一轮混淆
    try {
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
            setDistillFailure(distillError instanceof Error ? distillError.message : "整理记忆失败");
            onError(
              (distillError instanceof Error ? distillError.message : "整理记忆失败")
              + "（草稿保留；可重试整理，或选择本次暂时继续聊天）",
            );
            if (activeConversationRef.current === conversationId) setBusy(false);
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
      if (activeConversationRef.current === conversationId) setBusy(false);
      return;
    }
    if (personaId) void refreshCardReminders(personaId);

    clearPendingTurn(conversationId);
    saveChatDraft(conversationId, "");
    if (pendingRef.current?.key === key) pendingRef.current = null;
    if (activeConversationRef.current === conversationId) setDraft("");
    // 发送成功：待发附件清空（预览 object URL 一并回收）。
    if (activeConversationRef.current === conversationId) setComposerAssets((old) => {
      old.forEach((asset) => { if (asset.previewUrl) URL.revokeObjectURL(asset.previewUrl); });
      return [];
    });
    try {
      if (activeConversationRef.current === conversationId) {
        await refreshMessages(conversationId);
        setLiveStream((old) => old?.stop_reason ? old : null);
        const [chats, nextEvents] = await Promise.all([
          api.listDailyConversations(personaId), api.listDailyEvents(conversationId),
        ]);
        if (activeConversationRef.current === conversationId) {
          setConversations(chats);
          setEvents(nextEvents.events);
        }
      }
    } catch (error) {
      onError(error instanceof Error ? `消息已保存，但刷新显示失败：${error.message}` : "消息已保存，但刷新显示失败");
    } finally { if (activeConversationRef.current === conversationId) setBusy(false); }
  }

  async function saveWorldbook(event: FormEvent) {
    event.preventDefault();
    if (!worldbook) return;
    setSaving(true);
    try {
      const updated = await api.updateDailyPersona(worldbook.id, worldbook);
      setWorldbook(updated);
      setPersonas((items) => items.map((item) => item.id === updated.id ? updated : item));
      setPanel(null);
    } catch (error) { onError(error instanceof Error ? error.message : "保存世界书失败"); }
    finally { setSaving(false); }
  }

  function updateWorldbookSection(group: "ai_persona_sections" | "user_persona_sections", key: string, value: string) {
    if (!worldbook) return;
    setWorldbook({ ...worldbook, [group]: { ...worldbook[group], [key]: value } });
  }

  function updateWorldbookResident(group: "ai_persona_resident" | "user_persona_resident", key: string, resident: boolean) {
    if (!worldbook) return;
    setWorldbook({ ...worldbook, [group]: { ...worldbook[group], [key]: resident } });
  }

  async function openModels() {
    try {
      const response = await api.listModelProfiles();
      setProfiles(response.profiles);
      setAvailableModels({});
      setModelNotices({});
      setProfileDrafts(Object.fromEntries(response.profiles.map((profile) => [profile.role, {
        provider: profile.provider, account_id: profile.account_id ?? "", model_context_tokens: profile.model_context_tokens ?? "",
        base_url: profile.base_url, model: profile.model, api_key: "", clear_credential: false,
        max_input_tokens: profile.max_input_tokens ?? "",
        hard_input_tokens: profile.hard_input_tokens ?? "",
      }])));
      setPanel("models");
    } catch (error) { onError(error instanceof Error ? error.message : "读取模型配置失败"); }
  }

  /** 组装模型配置请求体；输入容量留空表示回到服务端缺省值。 */
  function profilePayload(values: ModelDraft) {
    const parseCapacity = (raw: string | number, title: string) => {
      if (String(raw).trim() === "") return null;
      const value = Number(raw);
      if (!Number.isSafeInteger(value) || value <= 0) throw new Error(`${title}必须为正整数 tokens`);
      return value;
    };
    return {
      provider: values.provider || "openai_compatible", base_url: values.provider === "chatgpt_subscription" ? "https://api.openai.com/v1" : values.base_url, model: values.model,
      ...(values.provider === "chatgpt_subscription" ? { account_id: values.account_id, model_context_tokens: parseCapacity(values.model_context_tokens, "模型上下文窗口") } : {}),
      api_key: values.api_key, clear_credential: values.clear_credential,
      max_input_tokens: parseCapacity(values.max_input_tokens, "工作窗口"),
      hard_input_tokens: parseCapacity(values.hard_input_tokens, "输入硬墙"),
    };
  }

  async function saveProfile(role: string) {
    const values = profileDrafts[role];
    if (!values) return;
    setSaving(true);
    setSavingProfile(role);
    setModelNotices((old) => { const next = { ...old }; delete next[role]; return next; });
    try {
      const updated = await api.saveModelProfile(role, profilePayload(values));
      setProfiles((items) => items.map((item) => item.role === role ? updated : item));
      setProfileDrafts((old) => ({ ...old, [role]: { ...old[role], api_key: "", clear_credential: false } }));
      setModelNotices((old) => ({ ...old, [role]: { kind: "success", message: `模型配置已保存。${updated.provider === "chatgpt_subscription" && updated.window_notice ? updated.window_notice : ""}` } }));
    } catch (error) {
      const message = error instanceof Error ? error.message : "保存模型配置失败";
      setModelNotices((old) => ({ ...old, [role]: { kind: "error", message } }));
      onError(message);
    } finally { setSaving(false); setSavingProfile(""); }
  }

  async function fetchModels(role: string) {
    const values = profileDrafts[role];
    if (!values) return;
    setFetchingModels(role);
    setModelNotices((old) => { const next = { ...old }; delete next[role]; return next; });
    try {
      if (values.provider === "chatgpt_subscription") {
        if (!values.account_id) throw new Error("请先连接并选择 ChatGPT 账号。");
        const models = await api.listChatGPTModels(values.account_id);
        setAvailableModels((old) => ({ ...old, [role]: models.map(item => item.id) }));
        setModelNotices((old) => ({ ...old, [role]: models.length ? { kind: "success", message: `已读取 ${models.length} 个订阅模型，请选择后保存。` } : { kind: "error", message: "此账号未返回可用的订阅模型。" } }));
        return;
      }
      // 先将连接配置安全保存到服务端；随后由服务端持密钥请求模型列表。
      const updated = await api.saveModelProfile(role, profilePayload(values));
      setProfiles((items) => items.map((item) => item.role === role ? updated : item));
      setProfileDrafts((old) => ({ ...old, [role]: { ...old[role], api_key: "", clear_credential: false } }));
      const models = await api.listAvailableModels(role);
      setAvailableModels((old) => ({ ...old, [role]: models }));
      setModelNotices((old) => ({ ...old, [role]: models.length === 0
        ? { kind: "error", message: "服务端没有返回可选择的模型。" }
        : { kind: "success", message: `已读取 ${models.length} 个模型，请选择后保存模型配置。` } }));
    } catch (error) {
      setModelNotices((old) => ({ ...old, [role]: { kind: "error", message: error instanceof Error ? error.message : "拉取模型列表失败" } }));
    } finally { setFetchingModels(""); }
  }

  const selectedPersona = personas.find((item) => item.id === personaId);
  const activeConversation = conversations.find((item) => item.id === conversationId);
  const savedMode = distillStatus?.mode ?? activeConversation?.distill_mode ?? "retain";
  const card = bindings.soren === personaId ? "soren" : bindings.astar === personaId ? "astar" : undefined;
  const english = card === "soren" ? "Soren" : card === "astar" ? "Astar" : undefined;
  const name = selectedPersona?.label ?? "日常对话";
  function openFeature(next: DailyPanel) {
    if (next === "models") { void openModels(); return; }
    if (next === "worldbook" && selectedPersona) setWorldbook(selectedPersona);
    setPanel(next);
  }
  const memoryControls = <div className="chat-memory-controls">
    <p className="chat-setting-note">仅应用于当前会话。修改后点击保存，聊天状态栏会显示已生效的模式。</p>
    <label>整理方式<select aria-label="整理方式" value={modeDraft} disabled={savingMode || manualBusy || busy} onChange={(event) => setModeDraft(event.target.value as DailyDistillMode)}>
      <option value="retain">保留整理</option><option value="idle">空闲整理</option><option value="manual">手动整理</option>
    </select></label>
    {modeDraft === "retain" && <><p className="chat-setting-note">按工作窗口容量提醒或要求整理，整理后按完整回合保留近期原文；未整理消息积累到 150 条也会要求整理。</p>
      <label>近期保留消息数<input type="number" min={10} max={500} value={retainDraft} placeholder="默认 40" onChange={(event) => setRetainDraft(event.target.value)} /></label></>}
    {modeDraft === "idle" && <><p className="chat-setting-note">回复与工具结束后开始计算连续空闲时间，消息数量和空闲时长都达标后由后台整理。保存参数会重新起算空闲时间。</p>
      <label>空闲时长（分钟）<input type="number" min={10} max={50} value={idleMinutesDraft} placeholder="默认 20" onChange={(event) => setIdleMinutesDraft(event.target.value)} /></label>
      <label>至少积累消息数<input type="number" min={5} max={100} value={idleMessagesDraft} placeholder="默认 10" onChange={(event) => setIdleMessagesDraft(event.target.value)} /></label></>}
    {modeDraft === "manual" && <p className="chat-setting-note">由你主动整理；达到输入容量上限后需要先整理再继续。</p>}
    <button className="daily-primary" disabled={savingMode || manualBusy || busy} onClick={() => void saveModeSettings()}>{savingMode ? "保存中…" : "保存整理设置"}</button>
    {distillNotice && <p className="chat-setting-note" role="status">{distillNotice}</p>}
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
        {conversationId && <ChatMemoryStatus key={conversationId} status={distillStatus} mode={savedMode} busy={busy} manualBusy={manualBusy}
          onOrganize={() => void manualDistill()} onSettings={() => setSettingsPage("memory")} />}
        {contextNotice && savedMode !== "retain" && <div className="daily-distill-notice" role="status">上下文已超过工作窗口的 70%，可适时整理；实际输入上限见整理详情。</div>}
        {distillNotice && <div className="daily-distill-notice" role="status" aria-live="polite">
          ✦ {distillNotice}
        </div>}
        {distillFailure && <div className="daily-distill-failure" role="alert">
          <strong>整理记忆失败：{distillFailure}</strong>
          <small>原文与进度保持不变，草稿已保留。</small>
          <div className="daily-profile-actions">
            <button className="daily-secondary" disabled={busy || manualBusy} onClick={() => { if (pendingRef.current?.conversationId === conversationId) void attemptSend(false); else void manualDistill(); }}>重试整理</button>
            {pendingRef.current?.conversationId === conversationId && <button className="daily-secondary" disabled={busy} onClick={() => void attemptSend(true)}>本次暂时继续聊天</button>}
          </div>
        </div>}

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
            <div className="daily-messages" onScroll={(event) => {
              const element = event.currentTarget;
              followBottom.current = element.scrollHeight - element.scrollTop - element.clientHeight < 100;
            }}>
              {messages.filter((message) => !(liveStream && !liveStream.stop_reason && message.id === liveStream.assistant_message_id)).map((message) => (
                <article
                  key={message.id} id={`msg-${message.id}`}
                  className={`daily-message ${message.role}`}
                >
                  <div className="daily-avatar">{message.role === "user" ? "我" : <ChatAvatar card={card} label={name} />}</div>
                  <div className="daily-message-column">
                  <div className="daily-message-body">
                    <div className="daily-message-meta">{message.role === "user" ? "你" : selectedPersona?.label || "助手"}<time dateTime={message.created_at} title={new Date(message.created_at).toLocaleString("zh-CN")}>{new Date(message.created_at).toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit" })}</time></div>
                    {message.content && (message.role === "assistant"
                      ? <MarkdownMessage content={message.content} />
                      : <div className="daily-message-content">{message.content}</div>)}
                    {message.assets && message.assets.length > 0
                      && <MessageAssetList personaId={personaId} assets={message.assets} />}
                    {message.role === "assistant" && message.model_name && <small className="daily-model-stamp">{message.model_name}</small>}
                  </div>
                  {message.role === "assistant" && <MessageRecall key={`${message.conversation_id}:${message.id}`} conversationId={message.conversation_id} messageId={message.id} />}
                  {message.role === "assistant" && <span data-seen-reply={message.id} className="chat-seen-marker" aria-hidden="true"/>}
                  </div>
                </article>
              ))}
              {liveStream && <ChatStreamView state={liveStream} reconnecting={reconnecting} avatar={<ChatAvatar card={card} label={name} />} detail={preferences.processDetail} autoCollapse={preferences.autoCollapse} />}
              {busy && !liveStream && <div className="daily-message user"><div className="daily-avatar">我</div><div className="daily-message-body"><small>正在提交…</small><div className="daily-message-content">{draft || "附件消息"}</div></div></div>}
              {busy && !liveStream && <div className="daily-thinking"><span className="daily-avatar"><ChatAvatar card={card} label={name} /></span><span>正在思考…</span></div>}
              <div ref={bottomRef} />
            </div>
            <form className="daily-composer" onSubmit={(event) => void send(event)}>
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
                      onClick={() => removeComposerAsset(asset.localKey)}
                    >×</button>
                  </div>
                ))}
              </div>}
              <textarea
                value={draft} onChange={(event) => { setDraft(event.target.value); if (preferences.preserveDraft) saveChatDraft(conversationId, event.target.value); }}
                placeholder={composerAssets.length > 0 ? "可补充文字，或直接发送附件…" : "发送消息…"}
                rows={1} maxLength={20000} disabled={busy} aria-label="消息内容" onKeyDown={(event) => {
                  if (event.nativeEvent.isComposing || event.key !== "Enter" || matchMedia("(pointer: coarse)").matches) return;
                  const modified = event.ctrlKey || event.metaKey;
                  if ((preferences.sendMode === "enter" && !event.shiftKey) || (preferences.sendMode === "modified" && modified)) {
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
                    onChange={(event) => { addComposerFiles(event.target.files); event.target.value = ""; }}
                  />
                  <input
                    id="daily-file-input" type="file" multiple hidden disabled={busy || uploading}
                    onChange={(event) => { addComposerFiles(event.target.files); event.target.value = ""; }}
                  />
                  <span className="chat-send-hint">{uploading ? "附件上传中…" : preferences.sendMode === "enter" ? "Enter 发送 · Shift + Enter 换行" : "Ctrl / ⌘ + Enter 发送"}</span>
                </div>
                {busy && <button type="button" className="daily-secondary" onClick={() => {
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
                }}>停止</button>}
                <button
                  className="daily-primary chat-send-button" aria-label="发送" title="发送"
                  disabled={busy || uploading || (!draft.trim() && composerAssets.length === 0)}
                >
                  <ChatIcon name="send" />
                </button>
              </div>
            </form>
          </>
        )}
      </main>

      {drawerOpen && <ConversationDrawer name={name} english={english} card={card} conversations={conversations} activeId={conversationId} loading={loading}
        onClose={() => setDrawerOpen(false)} onSelect={(id) => { setConversationId(id); setDrawerOpen(false); }}
        onCreate={() => { setDrawerOpen(false); newConversation(); }}
        onFunctions={() => { setDrawerOpen(false); setFunctionsOpen(true); }} onSettings={() => { setDrawerOpen(false); setSettingsPage("main"); }} />}
      {functionsOpen && <ChatFunctionCenter onClose={() => setFunctionsOpen(false)} onOpen={openFeature} />}
      {settingsPage && <ChatSettings key={settingsPage} initialPage={settingsPage} onClose={() => setSettingsPage(null)}
        onModels={() => void openModels()} onTools={() => setPanel("tools")}
        conversationName={activeConversation?.title || (conversationId ? "新会话" : "")} modeName={MEMORY_MODE_LABELS[savedMode]} memoryControls={memoryControls} />}
      {newConvOpen && <ChatOverlay title="新建会话" onClose={() => setNewConvOpen(false)}>
        <div className="daily-modal daily-mode-modal">
          <h3>这个窗口怎么整理记忆？</h3>
          <ul>
            <li><strong>保留整理</strong>：按容量或消息积累提醒、要求整理，整理后按消息条数保留近期完整回合。</li>
            <li><strong>空闲整理</strong>：安静够久且攒够条数，后台自动整理；不保留尾部原文。</li>
            <li><strong>手动整理</strong>：只在你点「整理当前记忆」时整理。</li>
          </ul>
          <div className="daily-modal-options">
            {(["retain", "idle", "manual"] as DailyDistillMode[]).map((mode) => (
              <label key={mode} className={`daily-modal-option ${newConvMode === mode ? "active" : ""}`}>
                <input
                  type="radio" name="new-conv-mode" value={mode}
                  checked={newConvMode === mode}
                  onChange={() => setNewConvMode(mode)}
                />
                <span>{MEMORY_MODE_LABELS[mode]}</span>
              </label>
            ))}
          </div>
          {newConvMode === "idle" && <div className="daily-modal-params">
            <label className="daily-mode-setting">
              空闲
              <input
                type="number" min={10} max={50} value={newConvMinutes}
                onChange={(event) => setNewConvMinutes(event.target.value)}
              />
              分钟
            </label>
            <label className="daily-mode-setting">
              至少
              <input
                type="number" min={5} max={100} value={newConvMessages}
                onChange={(event) => setNewConvMessages(event.target.value)}
              />
              条未整理
            </label>
          </div>}
          <p className="daily-modal-hint">随时可以在这个窗口里改；已有窗口继续用原来的设置。</p>
          <div className="daily-modal-actions">
            <button className="daily-secondary" onClick={() => setNewConvOpen(false)}>取消</button>
            <button className="daily-primary" disabled={creatingConversation} onClick={() => void confirmNewConversation()}>{creatingConversation ? "创建中…" : "创建"}</button>
          </div>
        </div>
      </ChatOverlay>}

      {panel === "models" && <DailyModelSettings profiles={profiles} drafts={profileDrafts}
        availableModels={availableModels} notices={modelNotices} fetchingRole={fetchingModels} savingRole={savingProfile}
        onChange={(role, patch) => {
          setProfileDrafts((old) => ({ ...old, [role]: { ...old[role], ...patch } }));
          if (patch.provider !== undefined || patch.account_id !== undefined) setAvailableModels((old) => ({ ...old, [role]: [] }));
          setModelNotices((old) => { const next = { ...old }; delete next[role]; return next; });
        }} onFetch={(role) => void fetchModels(role)} onSave={(role) => void saveProfile(role)} onClose={() => setPanel(null)} />}
      {panel && panel !== "models" && <ChatOverlay title={PANEL_TITLES[panel]} onClose={closePanel}>
        <section className="daily-modal">
          <header><h2>{PANEL_TITLES[panel]}</h2><button className="daily-icon-btn" onClick={closePanel}>×</button></header>
          {panel === "worldbook" && worldbook && <form onSubmit={(event) => void saveWorldbook(event)} className="daily-form daily-worldbook-form">
            <label>人格名称<input value={worldbook.label} maxLength={120} onChange={(e) => setWorldbook({ ...worldbook, label: e.target.value })} /></label>
            <p className="daily-muted">常驻分节每轮都会注入；关闭常驻后不会自动触发或召回，只有聊天模型主动查询时才会读取。</p>
            <h3>人格设定</h3>
            {AI_PERSONA_SECTIONS.map(([key, title]) => <div key={key} className="daily-worldbook-entry"><label>{title}<textarea value={worldbook.ai_persona_sections[key] ?? ""} maxLength={5000} rows={3} onChange={(e) => updateWorldbookSection("ai_persona_sections", key, e.target.value)} /></label><label className="daily-check"><input type="checkbox" checked={worldbook.ai_persona_resident[key] ?? true} onChange={(e) => updateWorldbookResident("ai_persona_resident", key, e.target.checked)} />常驻上下文</label></div>)}
            <h3>用户资料</h3>
            {USER_PROFILE_SECTIONS.map(([key, title]) => <div key={key} className="daily-worldbook-entry"><label>{title}<textarea value={worldbook.user_persona_sections[key] ?? ""} maxLength={5000} rows={3} onChange={(e) => updateWorldbookSection("user_persona_sections", key, e.target.value)} /></label><label className="daily-check"><input type="checkbox" checked={worldbook.user_persona_resident[key] ?? true} onChange={(e) => updateWorldbookResident("user_persona_resident", key, e.target.checked)} />常驻上下文</label></div>)}
            <label className="daily-check"><input type="checkbox" checked={worldbook.prompt_enabled} onChange={(e) => setWorldbook({ ...worldbook, prompt_enabled: e.target.checked })} />启用系统提示</label>
            <label>系统提示词<textarea value={worldbook.system_prompt} maxLength={12000} rows={5} disabled={!worldbook.prompt_enabled} onChange={(e) => setWorldbook({ ...worldbook, system_prompt: e.target.value })} /></label>
            <button className="daily-primary" disabled={saving}>{saving ? "保存中…" : "保存世界书"}</button>
          </form>}
          {["memoryCenter","materialPool","topicDigest","reflectionReview","cognitionReview"].includes(panel) && personaId && <MemoryCenter key={`${personaId}:${panel}`} personaId={personaId} conversationId={conversationId} onError={onError} onCloseGuard={registerMemoryGuard} onOpenPrompts={(key)=>{if(memoryCloseGuard.current()){setPromptKey(key);setPanel("memoryPrompts");}}}
            initialSelection={initialPanel==="memoryCenter"&&initialMemoryKind&&initialMemoryId?{kind:initialMemoryKind,id:initialMemoryId,title:"通知关联记录"}:undefined}
            initialKind={panel === "memoryCenter"&&initialMemoryKind?initialMemoryKind:panel === "materialPool" ? "material" : panel === "topicDigest" ? "topic" : panel === "reflectionReview" ? "card" : panel === "cognitionReview" ? "cognition" : "batch"} />}
          {panel === "memoryPrompts" && <MemoryPrompts initialKey={promptKey} onCloseGuard={registerMemoryGuard}/>}
          {panel === "domains" && personaId && <DomainsPanel personaId={personaId} onError={onError} />}
          {panel === "album" && personaId && <AlbumPanel
            key={personaId} personaId={personaId}
            conversations={conversations} onError={onError} onJumpToMessage={jumpToMessage}
          />}
          {panel === "tools" && personaId && <ToolPackagesPanel key={personaId} personaId={personaId} onError={onError} />}
        </section>
      </ChatOverlay>}
    </div>
  );
}
