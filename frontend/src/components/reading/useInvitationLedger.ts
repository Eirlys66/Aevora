import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { listDailyPersonas, type DailyPersona } from "../../api/personas";
import {
  getReadingInvitationDetail,
  listReadingInvitations,
  type ReadingInvitation,
  type ReadingInvitationDetailResponse,
  type ReadingInvitationStatus,
} from "../../api/readingInvitations";
import { errorMessage } from "../../format";
import {
  EMPTY_COUNTS,
  PAGE_SIZE,
  groupInvitationsByMonth,
  mergeUniqueInvitations,
  type LedgerDirection,
} from "./invitationLedgerHelpers";

export function useInvitationLedger({
  initialPersonaId,
  initialInvitationId,
  onError,
}: {
  initialPersonaId?: string;
  initialInvitationId?: string;
  onError: (msg: string | null) => void;
}) {
  const [personas, setPersonas] = useState<DailyPersona[]>([]);
  const [personaId, setPersonaId] = useState(initialPersonaId || "");
  const [loadedPersonaId, setLoadedPersonaId] = useState<string | null>(null);
  const [direction, setDirection] = useState<LedgerDirection>("all");
  const [status, setStatus] = useState<ReadingInvitationStatus | "">("");
  const [query, setQuery] = useState("");
  const [items, setItems] = useState<ReadingInvitation[]>([]);
  const [counts, setCounts] = useState(EMPTY_COUNTS);
  const [hasMore, setHasMore] = useState(false);
  const [loadingMore, setLoadingMore] = useState(false);
  const [selectedId, setSelectedId] = useState<string | null>(initialInvitationId || null);
  const [detail, setDetail] = useState<ReadingInvitationDetailResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [loadError, setLoadError] = useState<string | null>(null);
  const listSeqRef = useRef(0);
  const detailSeqRef = useRef(0);
  const personaIdRef = useRef(personaId);
  const selectedIdRef = useRef(selectedId);
  personaIdRef.current = personaId;
  selectedIdRef.current = selectedId;

  const selectInvitation = useCallback((nextId: string | null) => {
    detailSeqRef.current += 1;
    selectedIdRef.current = nextId;
    setSelectedId(nextId);
    // P4C-03 补验: 切换邀请时立刻隐藏不匹配的旧详情
    setDetail((prev) => (prev && nextId && prev.invitation.id === nextId ? prev : null));
  }, []);

  const resetForPersona = useCallback((nextPid: string, nextSelected: string | null = null) => {
    listSeqRef.current += 1;
    detailSeqRef.current += 1;
    personaIdRef.current = nextPid;
    selectedIdRef.current = nextSelected;
    setItems([]);
    setCounts(EMPTY_COUNTS);
    setHasMore(false);
    setLoadingMore(false);
    setLoadedPersonaId(null);
    setLoadError(null);
    setDetail(null);
    setSelectedId(nextSelected);
    setPersonaId(nextPid);
  }, []);

  useEffect(() => {
    if (initialPersonaId && initialPersonaId !== personaIdRef.current) {
      resetForPersona(initialPersonaId, initialInvitationId || null);
      return;
    }
    if (initialInvitationId && initialInvitationId !== selectedIdRef.current) {
      selectInvitation(initialInvitationId);
    }
  }, [initialPersonaId, initialInvitationId, resetForPersona, selectInvitation]);

  useEffect(() => {
    listDailyPersonas()
      .then((ps) => {
        setPersonas(ps);
        setPersonaId((prev) => prev || initialPersonaId || ps[0]?.id || "");
      })
      .catch(() => {});
  }, [initialPersonaId]);

  const loadList = useCallback(async (opts?: { silent?: boolean }) => {
    if (!personaId) return;
    const reqPid = personaId;
    const seq = ++listSeqRef.current;
    setLoadingMore(false);
    if (!opts?.silent) {
      setLoading(true);
      setLoadError(null);
    }
    try {
      const res = await listReadingInvitations({
        persona_id: reqPid, direction, status, q: query, limit: PAGE_SIZE, offset: 0,
      });
      if (listSeqRef.current !== seq || personaIdRef.current !== reqPid) return;
      setItems(res.invitations);
      setCounts(res.counts);
      setHasMore(Boolean(res.has_more));
      setLoadedPersonaId(reqPid);
      setLoadError(null);
      // P4C-04: 指定深链 ID 或已选中 ID 时，绝不因其不在首屏 100 条内而改选第一条
      if (!opts?.silent && !selectedIdRef.current && !initialInvitationId) {
        const fallbackId = res.invitations[0]?.id || null;
        if (fallbackId) {
          selectedIdRef.current = fallbackId;
          setSelectedId(fallbackId);
        }
      }
    } catch (e) {
      if (listSeqRef.current !== seq) return;
      const msg = errorMessage(e);
      if (!opts?.silent) {
        setItems([]);
        setCounts(EMPTY_COUNTS);
        setHasMore(false);
        setLoadedPersonaId(null);
        setDetail(null);
        setSelectedId(null);
        selectedIdRef.current = null;
        setLoadError(msg);
      }
      onError(msg);
    } finally {
      if (listSeqRef.current === seq) setLoading(false);
    }
  }, [personaId, direction, status, query, initialInvitationId, onError]);

  const loadMore = useCallback(async () => {
    if (!personaId || !hasMore || loadingMore) return;
    const reqPid = personaId;
    const seq = listSeqRef.current;
    setLoadingMore(true);
    try {
      const res = await listReadingInvitations({
        persona_id: reqPid, direction, status, q: query, limit: PAGE_SIZE, offset: items.length,
      });
      if (listSeqRef.current !== seq || personaIdRef.current !== reqPid) return;
      setItems((prev) => mergeUniqueInvitations(prev, res.invitations));
      setCounts(res.counts);
      setHasMore(Boolean(res.has_more));
    } catch (e) {
      if (listSeqRef.current === seq) onError(errorMessage(e));
    } finally {
      if (listSeqRef.current === seq) setLoadingMore(false);
    }
  }, [personaId, hasMore, loadingMore, direction, status, query, items.length, onError]);

  const loadDetail = useCallback(async (invId: string | null, pid: string) => {
    const seq = ++detailSeqRef.current;
    if (!pid || !invId) {
      setDetail(null);
      return;
    }
    try {
      const d = await getReadingInvitationDetail(invId, pid);
      if (detailSeqRef.current !== seq) return;
      if (personaIdRef.current !== pid || selectedIdRef.current !== invId) return;
      setDetail(d);
    } catch (e) {
      if (detailSeqRef.current === seq && personaIdRef.current === pid && selectedIdRef.current === invId) {
        setDetail(null);
        onError(errorMessage(e));
      }
    }
  }, [onError]);

  useEffect(() => {
    void loadList();
  }, [loadList]);

  useEffect(() => {
    if (!personaId || !selectedId) {
      setDetail(null);
      return;
    }
    // P4C-04: 深链旧信不在首屏列表时也直接按当前人格加载详情
    void loadDetail(selectedId, personaId);
  }, [personaId, selectedId, loadDetail]);

  useEffect(() => {
    const refresh = () => {
      if (!personaId || loading || document.hidden) return;
      void loadList({ silent: true });
      if (selectedId) void loadDetail(selectedId, personaId);
    };
    window.addEventListener("focus", refresh);
    return () => window.removeEventListener("focus", refresh);
  }, [loadList, loadDetail, personaId, selectedId, loading]);

  const groups = useMemo(() => groupInvitationsByMonth(items), [items]);

  const handleUpdated = useCallback((next: ReadingInvitation) => {
    // P4C-03 补验: 迟到回应只更新列表/同书往来条目；绝不切回或覆盖另一封正在查看的详情与草稿
    if (next.persona_id !== personaIdRef.current) return;
    setItems((prev) => prev.map((it) => (it.id === next.id ? next : it)));
    setDetail((prev) => {
      if (!prev || prev.invitation.persona_id !== personaIdRef.current) return prev;
      const nextHistory = prev.book_history.map((h) => (h.id === next.id ? next : h));
      const isCurrentDetail = prev.invitation.id === next.id && selectedIdRef.current === next.id;
      return {
        ...prev,
        invitation: isCurrentDetail ? next : prev.invitation,
        book_history: nextHistory,
      };
    });
    void loadList({ silent: true });
    if (selectedIdRef.current === next.id) {
      void loadDetail(next.id, personaIdRef.current);
    }
  }, [loadList, loadDetail]);

  const matchesPersona = Boolean(personaId && loadedPersonaId === personaId);
  const visibleDetail =
    personaId && detail && detail.invitation.persona_id === personaId && detail.invitation.id === selectedId
      ? detail
      : null;

  return {
    personas,
    personaId,
    matchesPersona,
    direction,
    setDirection,
    status,
    setStatus,
    query,
    setQuery,
    items,
    counts: matchesPersona ? counts : EMPTY_COUNTS,
    groups: matchesPersona ? groups : [],
    hasMore: matchesPersona && hasMore,
    loadingMore,
    loadMore,
    selectedId,
    setSelectedId: selectInvitation,
    detail: visibleDetail,
    loading,
    loadError,
    switchPersona: (nextPid: string) => resetForPersona(nextPid, null),
    reloadList: () => loadList(),
    handleUpdated,
  };
}
