import type { DailyConversation, DailyPersona, MemoryKind, MemoryLink } from "../api";
import type { DailyPanel } from "./ChatNavigation";
import { ChatOverlay } from "./ChatChrome";
import ToolPackagesPanel from "./ToolPackagesPanel";
import DomainsPanel from "./DomainsPanel";
import MemoryCenter from "./MemoryCenter";
import MemoryPrompts from "./MemoryPrompts";
import AlbumPanel from "./AlbumPanel";
import GreenhousePanel from "./GreenhousePanel";
import UserProfilePanel from "./UserProfilePanel";
import WorldbookPanel from "./WorldbookPanel";

type Props = {
  panel: Exclude<DailyPanel, "models">;
  personaId: string;
  conversationId: string;
  conversations: DailyConversation[];
  promptKey: string;
  initialKind: MemoryKind;
  initialKindExplicit?: boolean;
  initialSelection?: MemoryLink;
  initialPackageId?: string;
  initialSection?: "experiences";
  initialExpTab?: "personal" | "shared" | "proposed" | "inactive";
  onCoreUpdated: (updated: DailyPersona) => void;
  registerMemoryGuard: (guard: () => boolean) => void;
  onModels: () => void;
  onOpenPrompts: (key: string) => void;
  jumpToMessage: (conversationId: string, messageId: string) => Promise<void>;
  closePanel: () => void;
  onError: (message: string | null) => void;
};

const PANEL_TITLES: Record<Exclude<DailyPanel, "models">, string> = {
  userProfile: "用户近况",
  greenhouse: "温室花房",
  memoryCenter: "记忆总览",
  memoryPrompts: "记忆提示词",
  worldbook: "世界书",
  tools: "外部工具包",
  domains: "域",
  topicDigest: "主题摘要",
  reflectionReview: "反思整理",
  cognitionReview: "认知与整理",
  album: "相册",
  readingRoom: "读书室",
  bookshop: "沿途书店",
};

export default function DailyFeaturePanel({ panel, personaId, conversationId, conversations, promptKey, initialKind, initialKindExplicit, initialSelection, initialPackageId, initialSection, initialExpTab, onCoreUpdated, registerMemoryGuard, onModels, onOpenPrompts, jumpToMessage, closePanel, onError }: Props) {
  return <ChatOverlay title={PANEL_TITLES[panel]} onClose={closePanel}>
        <section className={`daily-modal${panel === "worldbook" ? " daily-modal--worldbook" : ["memoryCenter", "topicDigest"].includes(panel) ? " daily-modal--memory" : ""}`}>
          <header><h2>{PANEL_TITLES[panel]}</h2><button className="daily-icon-btn" onClick={closePanel}>×</button></header>
          {panel === "worldbook" && personaId && (
            <WorldbookPanel
              personaId={personaId}
              onCoreUpdated={onCoreUpdated}
              onCloseGuard={registerMemoryGuard}
              onError={onError}
            />
          )}
          {["memoryCenter","topicDigest"].includes(panel) && personaId && <MemoryCenter key={`${personaId}:${panel}`} personaId={personaId} conversationId={conversationId} onError={onError} onCloseGuard={registerMemoryGuard} onOpenPrompts={onOpenPrompts}
            initialSelection={initialSelection}
            initialKind={initialKind}
            initialKindExplicit={initialKindExplicit} />}
          {["greenhouse","reflectionReview","cognitionReview"].includes(panel) && personaId && <GreenhousePanel key={`${personaId}:greenhouse`} personaId={personaId} onError={onError} onModels={onModels} />}
          {panel === "userProfile" && <UserProfilePanel onCloseGuard={registerMemoryGuard} onOpenPrompts={onOpenPrompts} onModels={onModels}/> }
          {panel === "memoryPrompts" && <MemoryPrompts initialKey={promptKey} onCloseGuard={registerMemoryGuard}/>}
          {panel === "domains" && personaId && <DomainsPanel personaId={personaId} onError={onError} />}
          {panel === "album" && personaId && <AlbumPanel
            key={personaId} personaId={personaId}
            conversations={conversations} onError={onError} onJumpToMessage={jumpToMessage}
          />}
          {panel === "tools" && personaId && (
            <ToolPackagesPanel
              key={personaId}
              personaId={personaId}
              initialPackageId={initialPackageId}
              initialSection={initialSection}
              initialExpTab={initialExpTab}
              onError={onError}
            />
          )}
        </section>
      </ChatOverlay>;
}
