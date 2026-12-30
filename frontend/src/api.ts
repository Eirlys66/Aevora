/** Public API entry. Internal modules import their actual owners directly. */

export {
  newIdempotencyKey,
  getApiToken,
  setApiToken,
  ApiError,
  DistillationRequired,
  getAccessStatus,
} from "./api/client";

export {
  listDailyPersonas,
  listDailyHomeBindings,
  bindDailyHomeCard,
  createDailyPersona,
  updateDailyPersona,
  setDailyPersonaChatModelRole,
  getDailyPersonaCore,
  updateDailyPersonaCore,
  listWorldbookBlocks,
  createWorldbookBlock,
  getWorldbookBlock,
  updateWorldbookBlock,
  moveWorldbookBlock,
  deleteWorldbookBlock,
  listDailyDomains,
  createDailyDomain,
  updateDailyDomain,
} from "./api/personas";

export type {
  DailyPersona,
  WorldbookMode,
  DailyPersonaCore,
  WorldbookBlockSummary,
  WorldbookBlockDetail,
  WorldbookBlockListResponse,
  DailyDomain,
  DailyHomeCard,
  DailyHomeBindings,
} from "./api/personas";

export {
  listDailyConversations,
  createDailyConversation,
  renameDailyConversation,
  getConversationDeletionImpact,
  archiveDailyConversation,
  listDailyMessages,
  listDailyMessagePage,
  getAutonomySettings,
  getBackgroundActivitySettings,
  updateBackgroundActivitySettings,
  updateAutonomySettings,
  getDailyMessageRecall,
  getDailyMessageTools,
  sendDailyTurn,
  updateDailyConversationSettings,
  updateDailyConversationRetain,
  runDailyDistillation,
  listDailyEvents,
  getDailyContextNotice,
  getDailyDistillationStatus,
  stopDailyTurn,
  getChatPresentation,
  getChatDisplayDetail,
  startDailyTurn,
  lookupDailyTurn,
  getDailyTurnStatus,
  streamDailyTurn,
  currentDailyTurn,
} from "./api/chat";

export type {
  DailyDistillMode,
  DailyConversation,
  ConversationDeletionImpact,
  DailyMessage, DailyMessageUsage, DailyMessageUsageRequest,
  DailyMessagePage,
  DailyEvent,
  DailyRecallStage,
  DailyRecallTrace,
  DailyMessageRecall,
  DailyMessageTools,
  DailyDistillationBatch,
  DailyCacheUsage,
  DailyDistillationStatus,
  ChatSegment,
  ChatTool,
  ChatDisplayItem,
  ChatPresentationPage,
  ChatPresentationAttempt,
  ChatDisplayDetail,
  ChatStreamState,
  ChatStreamEvent,
} from "./api/chat";

export {
  uploadDailyAsset,
  getDailyAssetMeta,
  listDailyAlbum,
  fetchDailyAssetUrl,
  downloadDailyAsset,
} from "./api/assets";

export type {
  DailyMessageAsset,
  DailyAlbumItem,
  DailyAssetMeta,
} from "./api/assets";

export {
  listModelProfiles, deleteModelPreset,
  getReasoningOptions,
  saveModelProfile,
  getSearchApi,
  saveSearchApi,
  listAvailableModels,
  listDailyToolPackages,
  createDailyToolPackage,
  updateDailyToolPackage,
  deleteDailyToolPackage,
  refreshDailyToolPackage,
  listChatGPTAccounts,
  listChatGPTModels,
  disconnectChatGPT,
  checkChatGPT,
  downloadChatGPTConnector,
  startChatGPTLogin,
  getChatGPTLogin,
  cancelChatGPTLogin,
  downloadChatGPTLogin,
} from "./api/configuration";

export type {
  ModelConnectionChoice,
  DailyModelProfile, DailyModelPreset,
  SearchApiSettings,
  DailyToolPackageTool,
  DailyToolPackageRestriction,
  DailyToolPackage,
  ChatGPTAccount,
  ChatGPTLogin,
} from "./api/configuration";

export {
  getMeta,
  listProjects,
  createProject,
  listTasks,
  createTask,
  getTask,
  listEvents,
  streamTaskEvents,
  getDatabaseMaintenance,
  codexStatus,
  codexHistory,
  codexDetail,
  codexSelectModel,
  codexSelectEffort,
  codexRefreshModels,
  codexSteer,
  codexSend,
  codexStop,
} from "./api/workspace";

export type {
  DatabaseMaintenance,
  CodexItem,
  CodexRun,
  CodexHistory,
  CodexConnection,
} from "./api/workspace";

export {
  getTopicDigests,
  getTopicDigest,
  listTopicLinks,
  createTopicLink,
  removeTopicLink,
  getReflectionOverview,
  getReflectionCards,
  runReflectionReview,
  getReflectionReview,
  getCognitionReview,
  getMemoryOverview,
  getMemoryDomains,
  listMemoryItems,
  getMemoryDetail,
  getMemoryHistory,
  correctMemoryText,
  getMemoryPrompts,
  saveMemoryPrompt,
  rollbackMemoryPrompt,
  listAtomicMemories,
  getAtomicMemoryDetail,
  getAtomicMemoryRevisions,
  reviseAtomicMemory,
  deleteAtomicMemory,
  listPrivateLetters,
  getPrivateLettersReadyCount,
  getPrivateLetter,
  openPrivateLetter,
  archivePrivateLetter,
  deletePrivateLetter,
} from "./api/memory";

export type {
  TopicDigestActive,
  WorkerHeartbeatState,
  TopicDigestsOverview,
  TopicDigestSource,
  TopicDigestDetail,
  TopicLink,
  ReflectionCard,
  ReflectionReviewRecord,
  ReflectionReviewItem,
  ReflectionReviewResult,
  ReflectionOverview,
  CognitionReviewRunItem,
  CognitionReviewOverview,
  MemoryKind,
  MemoryLink,
  MemoryItem,
  MemoryRevision,
  MemoryHistory,
  MemoryDetail,
  MemoryDomain,
  MemoryPrompt,
  AtomicMemorySourceRef,
  AtomicMemoryAssetRef,
  AtomicMemoryEmotionCardRef,
  AtomicMemoryItem,
  AtomicMemoryRevision,
  PrivateLetterState,
  PrivateLetter,
} from "./api/memory";

export * from "./api/notifications";

export type {
  StarcoreCategory,
  StarcoreNotice,
  StarcoreCounts,
  StarcoreActivity,
  AtomicActivityStats,
  NightlyActivityStats,
} from "./api/notifications";
export type { AutonomySettings } from "./api/chat";
export type { BackgroundActivitySettings } from "./api/chat";

export {getUserProfile, changeUserProfile, initializeUserProfile, retryUserProfileJob, getUserProfileSource} from './api/userProfile';
export type {UserRecentEntry, UserRecentState, UserProfileView} from './api/userProfile';

export * from "./api/greenhouse";
export {
  listTopicReviews,
  undoTopicReview,
} from "./api/memory";
export type {
  TopicReviewTopicRef,
  TopicReviewGroup,
  TopicReviewRun,
  TopicReviewsResponse,
} from "./api/memory";
export * from "./api/reading";
export * from "./api/readingCoread";
