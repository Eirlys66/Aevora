import { useEffect, useRef, useState } from "react";
import { seeAssistantReplies } from "../api";
import { notifyStarcoreChanged } from "./useStarcoreCounts";

interface SeenSession {
  conversation: string;
  observer: IntersectionObserver;
  observed: Map<string, HTMLElement>;
  pending: Set<string>;
}

/** A saved reply is read only after it is exposed in the foreground conversation.
 * Large messages count when their bottom is reached. An overlay/hidden tab stops observation.
 */
export function useSeenReplies(conversation: string, messageIds: string[], enabled: boolean, versions?: Map<string,string>) {
  const key = messageIds.map(id=>id+":"+versions?.get(id)).join("\n");
  const known = useRef(new Map<string,string>());
  const currentVersions = useRef(versions);
  currentVersions.current = versions;
  const [error, setError] = useState(false);
  const [retry, setRetry] = useState(0);

  // Retain successfully acknowledged IDs per mounted conversation across pagination,
  // focus recovery, and observer lifecycle changes; reset strictly on conversation switch.
  const acknowledgedRef = useRef<{ conversation: string; ids: Set<string> }>({
    conversation: "",
    ids: new Set(),
  });
  if (acknowledgedRef.current.conversation !== conversation) {
    acknowledgedRef.current = { conversation, ids: new Set() };
  }

  const sessionRef = useRef<SeenSession | null>(null);
  const messageIdsRef = useRef<string[]>(messageIds);
  messageIdsRef.current = messageIds;

  useEffect(() => {
    setError(false);
    if (!conversation || !enabled) {
      sessionRef.current = null;
      return;
    }
    const controller = new AbortController();
    const pending = new Set<string>();
    const observed = new Map<string, HTMLElement>();
    let timer = 0;
    let disposed = false;
    let sending = false;

    const isAcknowledged = (id: string) =>
      acknowledgedRef.current.conversation === conversation &&
      acknowledgedRef.current.ids.has(id);

    const blocked = () =>
      document.visibilityState !== "visible" ||
      !document.hasFocus() ||
      !!document.querySelector("dialog[open]");

    const flush = async () => {
      if (disposed || sending || blocked()) return;
      const ids = Array.from(pending)
        .filter((id) => !isAcknowledged(id))
        .slice(0, 100);
      if (!ids.length) {
        pending.clear();
        return;
      }
      const sent = currentVersions.current;
      sending = true;
      try {
        await seeAssistantReplies(conversation, ids, controller.signal);
        if (!disposed && acknowledgedRef.current.conversation === conversation) {
          setError(false);
          for (const id of ids) {
            if (sent?.get(id) !== currentVersions.current?.get(id)) continue;
            pending.delete(id);
            acknowledgedRef.current.ids.add(id);
            const el = observed.get(id);
            if (el) {
              observer.unobserve(el);
              observed.delete(id);
            }
          }
          notifyStarcoreChanged();
        }
      } catch {
        if (!disposed) setError(true);
      } finally {
        sending = false;
        if (!disposed && pending.size) timer = window.setTimeout(flush, 3000);
      }
    };

    const observer = new IntersectionObserver(
      (entries) => {
        for (const entry of entries) {
          const id = (entry.target as HTMLElement).dataset.seenReply;
          if (!id) continue;
          if (entry.isIntersecting && entry.intersectionRatio === 1 && !blocked() && !isAcknowledged(id)) {
            pending.add(id);
          } else {
            pending.delete(id);
          }
        }
        window.clearTimeout(timer);
        timer = window.setTimeout(flush, 650);
      },
      { threshold: 1 },
    );

    const reconnect = () => {
      pending.clear();
      for (const [id, el] of observed.entries()) {
        if (isAcknowledged(id)) {
          observer.unobserve(el);
          observed.delete(id);
        } else {
          observer.unobserve(el);
          observer.observe(el);
        }
      }
      window.clearTimeout(timer);
    };

    sessionRef.current = { conversation, observer, observed, pending };
    document.addEventListener("visibilitychange", reconnect);
    window.addEventListener("focus", reconnect);
    window.addEventListener("aevora-modal-changed", reconnect);

    return () => {
      disposed = true;
      if (sessionRef.current?.observer === observer) sessionRef.current = null;
      observer.disconnect();
      observed.clear();
      controller.abort();
      window.clearTimeout(timer);
      document.removeEventListener("visibilitychange", reconnect);
      window.removeEventListener("focus", reconnect);
      window.removeEventListener("aevora-modal-changed", reconnect);
    };
  }, [conversation, enabled, retry]);

  // Incrementally sync observed DOM targets when messageIds change (e.g. pagination)
  // without tearing down the observer or aborting in-flight /seen requests.
  useEffect(() => {
    const session = sessionRef.current;
    if (!session || session.conversation !== conversation || !enabled) return;
    const ids = messageIdsRef.current;
    const wanted = new Set(ids);
    for (const id of ids) {
      const version = currentVersions.current?.get(id);
      if (!version) continue;
      if (known.current.get(id) !== version) {
        acknowledgedRef.current.ids.delete(id);
        session.pending.delete(id);
        const prior = session.observed.get(id);
        if (prior) session.observer.unobserve(prior);
        session.observed.delete(id);
        known.current.set(id,version);
      }
    }
    const acked = acknowledgedRef.current.conversation === conversation
      ? acknowledgedRef.current.ids
      : null;

    for (const [id, el] of session.observed.entries()) {
      if (!wanted.has(id) || acked?.has(id)) {
        session.observer.unobserve(el);
        session.observed.delete(id);
        if (!wanted.has(id)) session.pending.delete(id);
      }
    }

    for (const id of ids) {
      if (acked?.has(id)) continue;
      const el = document.querySelector<HTMLElement>(`[data-seen-reply="${CSS.escape(id)}"]`);
      if (!el) continue;
      const prior = session.observed.get(id);
      if (prior !== el) {
        if (prior) session.observer.unobserve(prior);
        session.observer.observe(el);
        session.observed.set(id, el);
      }
    }
  }, [conversation, enabled, retry, key]);

  return { error, retry: () => setRetry((value) => value + 1) };
}
