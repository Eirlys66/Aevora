import { FormEvent, useCallback, useEffect, useRef, useState } from "react";
import * as api from "../api";
import type { DailyConversation, DailyDistillMode, DailyDistillationStatus, DailyEvent, DailyMessage, DailyMessageAsset, DailyModelProfile, DailyPersona, UnattachedEmotionCardReminder } from "../api";
import ToolPackagesPanel from "./ToolPackagesPanel";
import DomainsPanel from "./DomainsPanel";
import MaterialPoolPanel from "./MaterialPoolPanel";
import TopicDigestPanel from "./TopicDigestPanel";
import CognitionReviewPanel from "./CognitionReviewPanel";
import ReflectionReviewPanel from "./ReflectionReviewPanel";
import AlbumPanel from "./AlbumPanel";

type Props = { personaId: string; onBack: () => void; onError: (message: string | null) => void };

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

type DailyPanel = "worldbook" | "models" | "tools" | "domains" | "materialPool" | "topicDigest" | "reflectionReview" | "cognitionReview" | "album";

const PANEL_TITLES: Record<DailyPanel, string> = {
  worldbook: "世界书",
  models: "模型配置",
  tools: "外部工具包",
  domains: "域",
  materialPool: "材料池（只读）",
  topicDigest: "主题摘要（只读）",
  reflectionReview: "反思整理",
  cognitionReview: "月度认知整理（只读）",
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

export default function DailyArea({ personaId: requestedPersonaId, onBack, onError }: Props) {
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
  const [newConvMode, setNewConvMode] = useState<DailyDistillMode>("retain");
  const [newConvMinutes, setNewConvMinutes] = useState("20");
  const [newConvMessages, setNewConvMessages] = useState("10");
  const [loading, setLoading] = useState(true);
  const [panel, setPanel] = useState<DailyPanel | null>(null);
  const [worldbook, setWorldbook] = useState<DailyPersona | null>(null);
  const [profiles, setProfiles] = useState<DailyModelProfile[]>([]);
  const [profileDrafts, setProfileDrafts] = useState<Record<string, {
    base_url: string; model: string; api_key: string; clear_credential: boolean; max_input_tokens: string | number; hard_input_tokens: string | number;
  }>>({});
  const [availableModels, setAvailableModels] = useState<Record<string, string[]>>({});
  const [fetchingModels, setFetchingModels] = useState("");
  const [modelFetchErrors, setModelFetchErrors] = useState<Record<string, string>>({});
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

  const refreshMessages = useCallback(async (id: string) => {
    const [nextMessages, nextEvents] = await Promise.all([api.listDailyMessages(id), api.listDailyEvents(id)]);
    if (activeConversationRef.current === id) {
      setMessages(nextMessages);
      setEvents(nextEvents.events);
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
        setConversationId((oldId) => chats.some((c) => c.id === oldId) ? oldId : "");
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
  }, [onError]);

  useEffect(() => { void loadPersonas(requestedPersonaId); }, [loadPersonas, requestedPersonaId]);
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
    setJumpTarget(null);
    if (!conversationId) { setMessages([]); setEvents([]); return; }
    const pending = readPendingTurn(conversationId);
    pendingRef.current = pending;
    setDraft(pending?.content ?? "");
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
        if (activeConversationRef.current === conversationId) setComposerAssets(assets);
      }).catch(() => {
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
    // 刷新恢复：状态一律以服务端为准。若整理还在进行，就按间隔轮询直到它结束，
    // 完成/失败都就地更新提示——不需要用户再刷新一次。
    // 恢复只捡回草稿与状态，**不自动发送**；发不发、什么时候发由用户决定。
    let cancelled = false;
    let pollTimer: number | undefined;
    const poll = async (sawRunning: boolean): Promise<void> => {
      try {
        const status = await api.getDailyDistillationStatus(conversationId);
        if (cancelled || activeConversationRef.current !== conversationId) return;
        setDistillStatus(status);
        const batch = status.latest_batch;
        if (batch?.status === "running") {
          setDistillNotice("正在整理记忆…（刷新前开始的整理仍在进行；完成后即可继续发送）");
          pollTimer = window.setTimeout(() => void poll(true), DISTILL_POLL_INTERVAL_MS);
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
    };
    void poll(false);
    return () => {
      cancelled = true;
      if (pollTimer !== undefined) window.clearTimeout(pollTimer);
    };
  }, [conversationId, onError, refreshMessages, personaId]); // conversations 仅用于取初值，避免输入时被重置
  // eslint-disable-next-line react-hooks/exhaustive-deps
  useEffect(() => { bottomRef.current?.scrollIntoView({ behavior: "smooth" }); }, [messages, busy]);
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
    if (!personaId) return;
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
  }

  /** 保存整理方式与参数。切到空闲模式或改参数，后端会重新起算空闲时间。 */
  async function saveModeSettings() {
    if (!conversationId) return;
    const minutes = idleMinutesDraft.trim() === "" ? null : Number(idleMinutesDraft);
    const messages = idleMessagesDraft.trim() === "" ? null : Number(idleMessagesDraft);
    if (minutes !== null && (!Number.isInteger(minutes) || minutes < 10 || minutes > 50)) {
      onError("空闲时长必须在 10 到 50 分钟之间"); return;
    }
    if (messages !== null && (!Number.isInteger(messages) || messages < 5 || messages > 100)) {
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
      } else {
        body.distill_idle_minutes = minutes;
        body.distill_idle_min_messages = messages;
      }
      const updated = await api.updateDailyConversationSettings(conversationId, body);
      setConversations((items) => items.map((item) => (item.id === updated.id ? updated : item)));
      setDistillStatus(await api.getDailyDistillationStatus(conversationId));
      setDistillNotice(modeDraft === "idle" ? "已保存；空闲时间从现在重新开始计算" : null);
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
      setConversationId(targetConversationId); // 切换 effect 会加载消息
    }
    setJumpTarget(messageId);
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
    setBusy(true);
    setDistillFailure(null);
    setDistillNotice(null); // 上一次整理留下的"已完成"提示到此为止，避免和新一轮混淆
    try {
      if (!skip) {
        try {
          await api.sendDailyTurn(conversationId, content, key, false, assetIds);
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
            setBusy(false);
            return;
          }
          setDistillNotice(null);
          await api.sendDailyTurn(conversationId, content, key, false, assetIds);
        }
      } else {
        await api.sendDailyTurn(conversationId, content, key, true, assetIds);
      }
    } catch (error) {
      if (error instanceof api.DistillationRequired) {
        onError("整理后仍触发整理条件，请再试一次（草稿保留）");
      } else {
        onError(error instanceof Error ? `${error.message}（草稿保留；重试将复用同一请求标识）` : "发送失败，草稿已保留");
      }
      setBusy(false);
      return;
    }
    if (personaId) void refreshCardReminders(personaId);

    clearPendingTurn(conversationId);
    if (pendingRef.current?.key === key) pendingRef.current = null;
    if (activeConversationRef.current === conversationId) setDraft("");
    // 发送成功：待发附件清空（预览 object URL 一并回收）。
    setComposerAssets((old) => {
      old.forEach((asset) => { if (asset.previewUrl) URL.revokeObjectURL(asset.previewUrl); });
      return [];
    });
    try {
      if (activeConversationRef.current === conversationId) {
        await refreshMessages(conversationId);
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
    } finally { setBusy(false); }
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
      setModelFetchErrors({});
      setProfileDrafts(Object.fromEntries(response.profiles.map((profile) => [profile.role, {
        base_url: profile.base_url, model: profile.model, api_key: "", clear_credential: false,
        max_input_tokens: profile.max_input_tokens ?? "",
        hard_input_tokens: profile.hard_input_tokens ?? "",
      }])));
      setPanel("models");
    } catch (error) { onError(error instanceof Error ? error.message : "读取模型配置失败"); }
  }

  /** 组装模型配置请求体；输入容量留空表示回到服务端缺省值。 */
  function profilePayload(values: { base_url: string; model: string; api_key: string; clear_credential: boolean; max_input_tokens: string | number; hard_input_tokens: string | number }) {
    const parseCapacity = (raw: string | number, title: string) => {
      if (String(raw).trim() === "") return null;
      const value = Number(raw);
      if (!Number.isSafeInteger(value) || value <= 0) throw new Error(`${title}必须为正整数 tokens`);
      return value;
    };
    return {
      provider: "openai_compatible", base_url: values.base_url, model: values.model,
      api_key: values.api_key, clear_credential: values.clear_credential,
      max_input_tokens: parseCapacity(values.max_input_tokens, "工作窗口"),
      hard_input_tokens: parseCapacity(values.hard_input_tokens, "输入硬墙"),
    };
  }

  async function saveProfile(role: string) {
    const values = profileDrafts[role];
    if (!values) return;
    setSaving(true);
    try {
      const updated = await api.saveModelProfile(role, profilePayload(values));
      setProfiles((items) => items.map((item) => item.role === role ? updated : item));
      setProfileDrafts((old) => ({ ...old, [role]: { ...old[role], api_key: "", clear_credential: false } }));
    } catch (error) { onError(error instanceof Error ? error.message : "保存模型配置失败"); }
    finally { setSaving(false); }
  }

  async function fetchModels(role: string) {
    const values = profileDrafts[role];
    if (!values) return;
    setFetchingModels(role);
    setModelFetchErrors((old) => ({ ...old, [role]: "" }));
    try {
      // 先将连接配置安全保存到服务端；随后由服务端持密钥请求模型列表。
      const updated = await api.saveModelProfile(role, profilePayload(values));
      setProfiles((items) => items.map((item) => item.role === role ? updated : item));
      setProfileDrafts((old) => ({ ...old, [role]: { ...old[role], api_key: "", clear_credential: false } }));
      const models = await api.listAvailableModels(role);
      setAvailableModels((old) => ({ ...old, [role]: models }));
      if (models.length === 0) setModelFetchErrors((old) => ({ ...old, [role]: "服务端没有返回可选择的模型。" }));
    } catch (error) {
      setModelFetchErrors((old) => ({ ...old, [role]: error instanceof Error ? error.message : "拉取模型列表失败" }));
    } finally { setFetchingModels(""); }
  }

  const selectedPersona = personas.find((item) => item.id === personaId);

  return (
    <div className="daily-shell">
      <aside className="daily-sidebar">
        <div className="daily-side-head">
          <div>
            <div className="daily-eyebrow">DAILY</div>
            <strong>{selectedPersona?.label ?? "日常对话"}</strong>
          </div>
          <button className="daily-icon-btn" title="返回人格入口列表" aria-label="返回人格入口列表" onClick={onBack}>‹</button>
        </div>
        <div className="daily-section-head">
          <span>会话</span>
          <button className="daily-icon-btn small-icon" title="新建会话" onClick={() => void newConversation()} disabled={!personaId}>＋</button>
        </div>
        <div className="daily-conversation-list">
          {conversations.map((conversation) => (
            <button key={conversation.id} className={`daily-conversation ${conversation.id === conversationId ? "active" : ""}`} onClick={() => setConversationId(conversation.id)}>
              <span>{conversation.title || "新会话"}</span>
              <small>{new Date(conversation.updated_at).toLocaleDateString()}</small>
            </button>
          ))}
          {!loading && personaId && conversations.length === 0 && <p className="daily-muted daily-empty-list">还没有会话</p>}
        </div>
        <div className="daily-side-actions">
          <button onClick={() => { if (selectedPersona) { setWorldbook(selectedPersona); setPanel("worldbook"); } }} disabled={!selectedPersona}>世界书</button>
          <button onClick={() => setPanel("tools")} disabled={!personaId}>工具包</button>
          <button onClick={() => void openModels()}>模型配置</button>
          <button onClick={() => setPanel("domains")} disabled={!personaId}>域</button>
          <button onClick={() => setPanel("album")} disabled={!personaId}>相册</button>
          <button onClick={() => setPanel("materialPool")} disabled={!personaId}>材料池</button>
          <button onClick={() => setPanel("topicDigest")} disabled={!personaId}>主题摘要</button>
          <button onClick={() => setPanel("reflectionReview")} disabled={!personaId}>反思整理</button>
          <button onClick={() => setPanel("cognitionReview")} disabled={!personaId}>认知整理</button>
        </div>
      </aside>

      <main className="daily-main">
        <header className="daily-chat-head">
          <div><strong>{selectedPersona?.label ?? "日常区"}</strong><span>{selectedPersona ? " · 人格独立会话" : " · 请先创建人格"}</span></div>
          {conversationId && <div className="daily-profile-actions">
            <label className="daily-mode-setting">
              整理方式
              <select
                value={modeDraft} disabled={savingMode || manualBusy}
                onChange={(event) => setModeDraft(event.target.value as DailyDistillMode)}
              >
                <option value="retain">现有模式</option>
                <option value="idle">空闲模式</option>
                <option value="manual">手动模式</option>
              </select>
            </label>
            {modeDraft === "retain" && <small>整理后保留最近 N 条原文（按完整回合）</small>}
            {modeDraft === "idle" && <>
              <label className="daily-mode-setting">
                空闲
                <input
                  type="number" min={10} max={50} value={idleMinutesDraft}
                  placeholder="20" style={{ width: "4em" }}
                  onChange={(event) => setIdleMinutesDraft(event.target.value)}
                />
                分钟
              </label>
              <label className="daily-mode-setting">
                至少
                <input
                  type="number" min={5} max={100} value={idleMessagesDraft}
                  placeholder="10" style={{ width: "4em" }}
                  onChange={(event) => setIdleMessagesDraft(event.target.value)}
                />
                条未整理
              </label>
            </>}
            <button className="daily-secondary" disabled={savingMode || manualBusy} onClick={() => void saveModeSettings()}>
              {savingMode ? "保存中…" : "保存"}
            </button>
            {modeDraft !== "retain" && <button
              className="daily-secondary"
              disabled={manualBusy || busy || !distillStatus?.pending_messages}
              title={distillStatus?.pending_messages ? "整理全部未整理原文" : "暂无未整理消息"}
              onClick={() => void manualDistill()}
            >
              {manualBusy ? "整理中…" : "整理当前记忆"}
            </button>}
          </div>}
        </header>

        {conversationId && distillStatus && modeDraft !== "retain" && <div className="daily-distill-count" role="status">
          <span>尚有 {distillStatus.undistilled_completed_messages} 条消息未整理</span>
          {distillStatus.latest_batch?.remainder_messages ? <small>
            （上次整理 {distillStatus.latest_batch.message_count} 条，尚余 {distillStatus.latest_batch.remainder_messages} 条）
          </small> : null}
          {distillStatus.auto_paused ? <small className="daily-warn-text">
            自动整理已暂停（{distillStatus.auto_error ?? "上次失败"}）；点「整理当前记忆」重试
          </small> : null}
        </div>}

        {contextNotice && modeDraft !== "retain" && <div className="daily-distill-notice" role="status">上下文已超过工作窗口的 70%，建议适时整理；当前对话可继续。</div>}
        {distillNotice && <div className="daily-distill-notice" role="status" aria-live="polite">
          ✦ {distillNotice}
        </div>}
        {distillFailure && <div className="daily-distill-failure" role="alert">
          <strong>整理记忆失败：{distillFailure}</strong>
          <small>原文与进度保持不变，草稿已保留。</small>
          <div className="daily-profile-actions">
            <button className="daily-secondary" disabled={busy} onClick={() => void attemptSend(false)}>重试整理</button>
            <button className="daily-secondary" disabled={busy} onClick={() => void attemptSend(true)}>本次暂时继续聊天</button>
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
            <div className="daily-messages">
              {messages.map((message) => (
                <article
                  key={message.id} id={`msg-${message.id}`}
                  className={`daily-message ${message.role}`}
                >
                  <div className="daily-avatar">{message.role === "user" ? "我" : "✦"}</div>
                  <div className="daily-message-body">
                    <div className="daily-message-meta">{message.role === "user" ? "你" : selectedPersona?.label || "助手"}<time>{new Date(message.created_at).toLocaleString()}</time></div>
                    {message.content && <div className="daily-message-content">{message.content}</div>}
                    {message.assets && message.assets.length > 0
                      && <MessageAssetList personaId={personaId} assets={message.assets} />}
                    {message.role === "assistant" && message.model_name && <small className="daily-model-stamp">{message.model_name}</small>}
                  </div>
                </article>
              ))}
              {busy && <div className="daily-thinking"><span className="daily-avatar">✦</span><span>正在思考…</span></div>}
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
                value={draft} onChange={(event) => setDraft(event.target.value)}
                placeholder={composerAssets.length > 0 ? "可补充文字，或直接发送附件…" : "发送消息…"}
                rows={3} maxLength={20000} disabled={busy} onKeyDown={(event) => {
                  if (event.key === "Enter" && !event.shiftKey) { event.preventDefault(); event.currentTarget.form?.requestSubmit(); }
                }}
              />
              <div className="daily-composer-foot">
                <div className="daily-composer-tools">
                  <button
                    type="button" className="daily-icon-btn" title="添加图片" aria-label="添加图片"
                    disabled={busy || uploading} onClick={() => document.getElementById("daily-image-input")?.click()}
                  >🖼</button>
                  <button
                    type="button" className="daily-icon-btn" title="添加文件" aria-label="添加文件"
                    disabled={busy || uploading} onClick={() => document.getElementById("daily-file-input")?.click()}
                  >📎</button>
                  <input
                    id="daily-image-input" type="file" accept="image/jpeg,image/png,image/gif,image/webp"
                    multiple hidden disabled={busy || uploading}
                    onChange={(event) => { addComposerFiles(event.target.files); event.target.value = ""; }}
                  />
                  <input
                    id="daily-file-input" type="file" multiple hidden disabled={busy || uploading}
                    onChange={(event) => { addComposerFiles(event.target.files); event.target.value = ""; }}
                  />
                  <span>Enter 发送 · Shift + Enter 换行{uploading ? " · 附件上传中…" : ""}</span>
                </div>
                {busy && <button type="button" className="daily-secondary" onClick={() => {
                  void api.stopDailyTurn(conversationId).then(() => setDistillNotice("已请求停止，已完成的操作会保留。"))
                    .catch((error) => onError(error instanceof Error ? error.message : "停止失败"));
                }}>停止</button>}
                <button
                  className="daily-primary"
                  disabled={busy || uploading || (!draft.trim() && composerAssets.length === 0)}
                >
                  {busy || uploading ? "发送中…" : "发送"}
                </button>
              </div>
            </form>
          </>
        )}
      </main>

      {newConvOpen && <div className="daily-modal-backdrop" role="dialog" aria-modal="true" aria-label="新建会话">
        <div className="daily-modal daily-mode-modal">
          <h3>这个窗口怎么整理记忆？</h3>
          <ul>
            <li><strong>现有模式</strong>：按工作窗口的 token 占用提示或要求整理；整理后按 token 保留尾部。</li>
            <li><strong>空闲模式</strong>：安静够久且攒够条数，后台自动整理；不保留尾部原文。</li>
            <li><strong>手动模式</strong>：只在你点「整理当前记忆」时整理。</li>
          </ul>
          <div className="daily-modal-options">
            {(["retain", "idle", "manual"] as DailyDistillMode[]).map((mode) => (
              <label key={mode} className={`daily-modal-option ${newConvMode === mode ? "active" : ""}`}>
                <input
                  type="radio" name="new-conv-mode" value={mode}
                  checked={newConvMode === mode}
                  onChange={() => setNewConvMode(mode)}
                />
                <span>{mode === "retain" ? "现有模式" : mode === "idle" ? "空闲模式" : "手动模式"}</span>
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
            <button className="daily-primary" onClick={() => void confirmNewConversation()}>创建</button>
          </div>
        </div>
      </div>}

      {panel && <div className="daily-modal-backdrop" onMouseDown={(event) => { if (event.target === event.currentTarget) setPanel(null); }}>
        <section className="daily-modal" role="dialog" aria-modal="true">
          <header><h2>{PANEL_TITLES[panel]}</h2><button className="daily-icon-btn" onClick={() => setPanel(null)}>×</button></header>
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
          {panel === "models" && <div className="daily-form daily-model-form">
            <p className="daily-muted">当前使用 OpenAI 兼容 Chat Completions 接口。密钥只写入服务器私有配置文件，读取时不会返回。</p>
            {profiles.map((profile) => {
              const value = profileDrafts[profile.role];
              if (!value) return null;
              return <section className="daily-profile-card" key={profile.role}>
                <div className="daily-profile-head"><strong>{profile.title}</strong><span>{profile.used_in_daily_chat ? "日常聊天使用中" : "预留配置"}</span></div>
                <label>接口地址<input value={value.base_url} onChange={(e) => setProfileDrafts((old) => ({ ...old, [profile.role]: { ...old[profile.role], base_url: e.target.value } }))} placeholder="https://provider.example/v1" /></label>
                <label>模型名称<select className="daily-select" value={value.model} onChange={(e) => setProfileDrafts((old) => ({ ...old, [profile.role]: { ...old[profile.role], model: e.target.value } }))}>
                  <option value="">先拉取模型列表并选择</option>
                  {value.model && !(availableModels[profile.role] ?? []).includes(value.model) && <option value={value.model}>{value.model}（当前配置）</option>}
                  {(availableModels[profile.role] ?? []).map((model) => <option key={model} value={model}>{model}</option>)}
                </select></label>
                <label>API 密钥<input type="password" autoComplete="new-password" value={value.api_key} onChange={(e) => setProfileDrafts((old) => ({ ...old, [profile.role]: { ...old[profile.role], api_key: e.target.value } }))} placeholder={profile.credential_configured ? "已配置；留空则保持不变" : "输入 API 密钥"} /></label>
                {profile.credential_configured && <label className="daily-check"><input type="checkbox" checked={value.clear_credential} onChange={(e) => setProfileDrafts((old) => ({ ...old, [profile.role]: { ...old[profile.role], clear_credential: e.target.checked } }))} />清除已保存密钥</label>}
                <label>工作窗口（tokens，可选）<input inputMode="numeric" value={value.max_input_tokens} onChange={(e) => setProfileDrafts((old) => ({ ...old, [profile.role]: { ...old[profile.role], max_input_tokens: e.target.value } }))} placeholder="留空使用缺省 200000；保留模式使用此窗口" /></label>
                <label>输入硬墙（tokens，可选）<input inputMode="numeric" value={value.hard_input_tokens} onChange={(e) => setProfileDrafts((old) => ({ ...old, [profile.role]: { ...old[profile.role], hard_input_tokens: e.target.value } }))} placeholder="缺省 900000；须低于模型实际窗口减输出预留" /></label>
                <div className="daily-profile-actions">
                  <button type="button" className="daily-secondary" disabled={saving || fetchingModels === profile.role} onClick={() => void fetchModels(profile.role)}>{fetchingModels === profile.role ? "正在读取…" : "保存接口并拉取模型"}</button>
                  <button type="button" className="daily-secondary" disabled={saving || fetchingModels !== "" || !value.model} onClick={() => void saveProfile(profile.role)}>保存模型配置</button>
                </div>
                {modelFetchErrors[profile.role] && <p className="daily-model-error" role="alert">{modelFetchErrors[profile.role]}</p>}
              </section>;
            })}
          </div>}
          {panel === "domains" && personaId && <DomainsPanel personaId={personaId} onError={onError} />}
          {panel === "album" && personaId && <AlbumPanel
            key={personaId} personaId={personaId}
            conversations={conversations} onError={onError} onJumpToMessage={jumpToMessage}
          />}
          {panel === "materialPool" && personaId && <MaterialPoolPanel key={personaId} personaId={personaId} onError={onError} />}
          {panel === "topicDigest" && personaId && <TopicDigestPanel key={personaId} personaId={personaId} onError={onError} />}
          {panel === "reflectionReview" && personaId && <ReflectionReviewPanel key={personaId} personaId={personaId} onError={onError} />}
          {panel === "cognitionReview" && personaId && <CognitionReviewPanel key={personaId} personaId={personaId} onError={onError} />}
          {panel === "tools" && personaId && <ToolPackagesPanel key={personaId} personaId={personaId} onError={onError} />}
        </section>
      </div>}
      {events.length > 0 && <div className="daily-event-strip" title={events.map((event) => `${event.type} · ${event.created_at}`).join("\n")}>
        最近事件：{events.slice(-2).map((event) => event.type).join(" · ")}
      </div>}
    </div>
  );
}
