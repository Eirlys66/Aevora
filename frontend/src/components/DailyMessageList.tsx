import { memo, useContext } from "react";
import * as api from "../api";
import type { DailyMessage } from "../api";
import { ChatAvatar } from "./ChatChrome";
import MarkdownMessage from "./MarkdownMessage";
import MessageAssetList from "./MessageAssetList";
import MessageRecall from "./MessageRecall";
import MessageTools from "./MessageTools";
import MessageUsage from "./MessageUsage";
import MessagePresentation from "./ChatPresentation";
import { ActionContext, useMessageMenu } from "./MessageActions";
import ReadingInvitationCard from "./reading/ReadingInvitationCard";
import type { ReadingInvitation } from "../api/readingInvitations";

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
  message, liveTurnId, personaId, personaLabel, card, avatarName, processDetail, autoCollapse, onInvitationUpdated,
}: {
  message: DailyMessage;
  liveTurnId: string | null | undefined;
  personaId: string;
  personaLabel: string;
  card: api.DailyHomeCard | null | undefined;
  avatarName: string;
  processDetail: "compact" | "detailed";
  autoCollapse: boolean;
  onInvitationUpdated?: (messageId: string, next: ReadingInvitation) => void;
}) {
  const menu = useMessageMenu(message);
  const { dispatch } = useContext(ActionContext);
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
          {message.reading_invitation ? (
            <ReadingInvitationCard
              invitation={message.reading_invitation}
              onUpdated={(next) => onInvitationUpdated?.(message.id, next)}
              onQuote={message.fingerprint ? () => dispatch("quote", message) : undefined}
            />
          ) : message.role === "assistant" && message.presentation_attempts?.length ? (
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
        {message.role === "assistant" && message.usage && <MessageUsage usage={message.usage} />}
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

export const DailyMessageList = memo(function DailyMessageList({
  messages, hiddenMessageId, liveTurnId, personaId, personaLabel, card, avatarName, processDetail, autoCollapse, onInvitationUpdated,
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
  onInvitationUpdated?: (messageId: string, next: ReadingInvitation) => void;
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
            onInvitationUpdated={onInvitationUpdated}
          />
        ))}
    </>
  );
});
