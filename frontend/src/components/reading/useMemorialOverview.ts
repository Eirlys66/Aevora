import { useCallback, useEffect, useRef, useState } from "react";
import { listDailyPersonas, type DailyPersona } from "../../api/personas";
import {
  getReadingMemorialPage,
  listReadingMemorials,
  type ReadingMemorialBookItem,
  type ReadingMemorialPageResponse,
} from "../../api/readingMemorial";
import { errorMessage } from "../../format";

export function useMemorialOverview({
  initialPersonaId,
  initialSpaceId,
  onError,
}: {
  initialPersonaId?: string;
  initialSpaceId?: string;
  onError: (msg: string | null) => void;
}) {
  const [personas, setPersonas] = useState<DailyPersona[]>([]);
  const [personaId, setPersonaId] = useState(initialPersonaId || "");
  const [tab, setTab] = useState<"memorial" | "stats" | "export">("memorial");
  const [books, setBooks] = useState<ReadingMemorialBookItem[]>([]);
  const [selectedSpaceId, setSelectedSpaceId] = useState<string | null>(initialSpaceId || null);
  const [detail, setDetail] = useState<ReadingMemorialPageResponse | null>(null);
  const [loadingDetail, setLoadingDetail] = useState(false);
  const [includeHidden, setIncludeHidden] = useState(false);

  const personaIdRef = useRef(personaId);
  const selectedSpaceIdRef = useRef<string | null>(selectedSpaceId);
  const booksSeqRef = useRef(0);
  const detailSeqRef = useRef(0);

  personaIdRef.current = personaId;
  selectedSpaceIdRef.current = selectedSpaceId;

  useEffect(() => {
    listDailyPersonas()
      .then((ps) => {
        setPersonas(ps);
        setPersonaId((prev) => prev || initialPersonaId || ps[0]?.id || "");
      })
      .catch(() => {});
  }, [initialPersonaId]);

  const selectPersona = useCallback((nextPid: string) => {
    booksSeqRef.current += 1;
    detailSeqRef.current += 1;
    personaIdRef.current = nextPid;
    selectedSpaceIdRef.current = null;
    setPersonaId(nextPid);
    setBooks([]);
    setSelectedSpaceId(null);
    setDetail(null);
    setLoadingDetail(false);
  }, []);

  const selectSpace = useCallback((nextSpaceId: string | null) => {
    if (nextSpaceId === selectedSpaceIdRef.current) return;
    detailSeqRef.current += 1;
    selectedSpaceIdRef.current = nextSpaceId;
    setSelectedSpaceId(nextSpaceId);
    setDetail(null);
    setLoadingDetail(Boolean(nextSpaceId));
  }, []);

  const loadBooks = useCallback(async () => {
    const reqPid = personaIdRef.current;
    if (!reqPid) return;
    const seq = ++booksSeqRef.current;
    try {
      const res = await listReadingMemorials(reqPid);
      if (seq !== booksSeqRef.current || reqPid !== personaIdRef.current) return;
      setBooks(res.books);
      const prev = selectedSpaceIdRef.current;
      let nextSel: string | null = null;
      if (prev && res.books.some((b) => b.space_id === prev)) {
        nextSel = prev;
      } else if (initialSpaceId && res.books.some((b) => b.space_id === initialSpaceId)) {
        nextSel = initialSpaceId;
      } else {
        nextSel = res.books[0]?.space_id || null;
      }
      if (nextSel !== prev) {
        detailSeqRef.current += 1;
        selectedSpaceIdRef.current = nextSel;
        setDetail(null);
      }
      setSelectedSpaceId(nextSel);
    } catch (e) {
      if (seq === booksSeqRef.current && reqPid === personaIdRef.current) onError(errorMessage(e));
    }
  }, [initialSpaceId, onError]);

  const loadDetail = useCallback(async (spaceOverride?: string | null) => {
    const reqPid = personaIdRef.current;
    const reqSpace = spaceOverride !== undefined ? spaceOverride : selectedSpaceIdRef.current;
    if (!reqSpace) {
      setDetail(null);
      setLoadingDetail(false);
      return;
    }
    const seq = ++detailSeqRef.current;
    setLoadingDetail(true);
    try {
      const res = await getReadingMemorialPage(reqSpace, includeHidden);
      if (seq !== detailSeqRef.current || reqSpace !== selectedSpaceIdRef.current || reqPid !== personaIdRef.current) {
        return;
      }
      setDetail(res);
    } catch (e) {
      if (seq === detailSeqRef.current && reqSpace === selectedSpaceIdRef.current && reqPid === personaIdRef.current) {
        setDetail(null);
        onError(errorMessage(e));
      }
    } finally {
      if (seq === detailSeqRef.current) setLoadingDetail(false);
    }
  }, [includeHidden, onError]);

  useEffect(() => {
    if (!personaId) return;
    void loadBooks();
  }, [personaId, loadBooks]);

  useEffect(() => {
    if (tab === "memorial" && selectedSpaceId) {
      void loadDetail(selectedSpaceId);
    }
  }, [tab, selectedSpaceId, loadDetail]);

  const reloadBoth = useCallback(async () => {
    await Promise.all([loadBooks(), loadDetail()]);
  }, [loadBooks, loadDetail]);

  const visibleDetail = detail && selectedSpaceId && detail.space_id === selectedSpaceId ? detail : null;

  return {
    personas,
    personaId,
    selectPersona,
    tab,
    setTab,
    books,
    selectedSpaceId,
    selectSpace,
    detail: visibleDetail,
    loadingDetail,
    includeHidden,
    setIncludeHidden,
    reloadBoth,
  };
}
