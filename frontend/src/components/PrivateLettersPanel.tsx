import { useCallback, useEffect, useRef, useState } from "react";
import * as api from "../api";
import type { PrivateLetter } from "../api";
import MarkdownMessage from "./MarkdownMessage";

const PAGE = 10;

const STATE_LABELS: Record<string, string> = {
  sealed: "未拆封",
  ready: "可拆封",
  opened: "已拆封",
};

const message = (error: unknown) =>
  error instanceof Error ? error.message : "信箱读取失败，请重试";

type Props = {
  personaId: string;
  onError: (text: string | null) => void;
  onChanged?: () => void;
  /** 待拆封数量上报给记忆中心，用于入口角标（0 时不显示）。 */
  onReadyCount?: (count: number) => void;
};

/**
 * 暗房信箱：AI 写给用户的单向私密信。
 *
 * 页面只做三件事：看信封、拆开、归档/删除。正文只有拆封后才会通过详情接口
 * 返回——列表接口本身不带正文，所以"锁着的信看不到字"这一条由服务端保证，
 * 不靠前端自觉。刷新时机是进入页面、窗口重新聚焦、以及可见信件到点。
 */
export default function PrivateLettersPanel({ personaId, onError, onChanged, onReadyCount }: Props) {
  const [letters, setLetters] = useState<PrivateLetter[]>([]);
  const [readyCount, setReadyCount] = useState(0);
  const [total, setTotal] = useState(0);
  const [offset, setOffset] = useState(0);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState("");
  const [openId, setOpenId] = useState("");
  const [bodies, setBodies] = useState<Record<string, string>>({});
  const [refresh, setRefresh] = useState(0);
  const report = useRef(onError);
  report.current = onError;
  const changed = useRef(onChanged);
  changed.current = onChanged;
  const ready = useRef(onReadyCount);
  ready.current = onReadyCount;

  useEffect(() => {
    setOffset(0);
  }, [personaId]);

  useEffect(() => {
    const controller = new AbortController();
    setLoading(true);
    void api.listPrivateLetters(personaId, PAGE, offset, controller.signal)
      .then((r) => {
        if (controller.signal.aborted) return;
        setLetters(r.letters);
        setTotal(r.total);
        setReadyCount(r.ready_count);
        ready.current?.(r.ready_count);
      })
      .catch((e) => {
        if (!controller.signal.aborted) report.current(message(e));
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoading(false);
      });
    return () => controller.abort();
  }, [personaId, offset, refresh]);

  useEffect(() => {
    // 进入页面已由上面的取数覆盖；这里只补"重新获得焦点"和"可见信件到点"。
    const reload = () => setRefresh((n) => n + 1);
    window.addEventListener("focus", reload);
    const timers = letters
      .filter((letter) => letter.state === "sealed" && letter.unlock_at)
      .map((letter) =>
        window.setTimeout(
          reload,
          Math.min(2_147_000_000, Math.max(1_000, new Date(letter.unlock_at as string).getTime() - Date.now() + 1_500)),
        ),
      );
    return () => {
      window.removeEventListener("focus", reload);
      timers.forEach((id) => window.clearTimeout(id));
    };
  }, [letters]);

  const act = useCallback(async (letter: PrivateLetter, action: "open" | "archive" | "delete") => {
    setBusy(letter.letter_id);
    try {
      if (action === "open") {
        const opened = await api.openPrivateLetter(personaId, letter.letter_id);
        setBodies((old) => ({ ...old, [letter.letter_id]: opened.body ?? "" }));
        setOpenId(letter.letter_id);
      } else if (action === "archive") {
        await api.archivePrivateLetter(personaId, letter.letter_id);
        setOpenId((current) => (current === letter.letter_id ? "" : current));
      } else {
        await api.deletePrivateLetter(personaId, letter.letter_id);
        setOpenId((current) => (current === letter.letter_id ? "" : current));
      }
      setRefresh((n) => n + 1);
      changed.current?.();
    } catch (e) {
      // 竞争失败（例如 AI 刚改期、或刚好被别人拆开）：以服务端状态为准。
      report.current(message(e));
      setRefresh((n) => n + 1);
    } finally {
      setBusy("");
    }
  }, [personaId]);

  const toggleBody = useCallback(async (letter: PrivateLetter) => {
    if (openId === letter.letter_id) {
      setOpenId("");
      return;
    }
    setOpenId(letter.letter_id);
    if (bodies[letter.letter_id] !== undefined) return;
    try {
      const detail = await api.getPrivateLetter(personaId, letter.letter_id);
      setBodies((old) => ({ ...old, [letter.letter_id]: detail.body ?? "" }));
    } catch (e) {
      report.current(message(e));
    }
  }, [personaId, openId, bodies]);

  const disabled = (letter: PrivateLetter) => busy === letter.letter_id;

  return <div className="memory-letters">
    <p className="memory-note">
      {readyCount > 0
        ? `有 ${readyCount} 封信等你拆开。`
        : "这里的信是 AI 主动写给你的；没到显影时间的信，还看不到正文。"}
    </p>
    {loading && !letters.length && <p className="memory-empty">正在打开信箱…</p>}
    {!loading && !letters.length && (
      <p className="memory-empty">信箱是空的。等它想跟你说点什么的时候，信会出现在这里。</p>
    )}
    <ul className="letter-list">
      {letters.map((letter) => {
        const title = letter.title || "未题签";
        const state = letter.state;
        const stamp = state === "opened"
          ? [`写于 ${letter.created_local}`, `于 ${letter.opened_local} 拆封`]
          : state === "sealed"
            ? [`写于 ${letter.created_local}`, `将于 ${letter.unlock_local} 显影`]
            : [`写于 ${letter.created_local}`, "现在可以拆开"];
        return <li key={letter.letter_id} className={`letter-card letter-${state}`}>
          <header>
            <strong>{title}</strong>
            <span className={`letter-state letter-state-${state}`}>{STATE_LABELS[state] ?? state}</span>
          </header>
          <p className="letter-meta">{stamp.map((part) => <span key={part}>{part}</span>)}</p>
          <div className="memory-actions">
            {state === "ready" && <button type="button" disabled={disabled(letter)}
              onClick={() => void act(letter, "open")}>
              {busy === letter.letter_id ? "正在拆…" : "拆开这封信"}
            </button>}
            {state === "opened" && <button type="button" className="daily-secondary"
              onClick={() => void toggleBody(letter)}>
              {openId === letter.letter_id ? "收起正文" : "展开正文"}
            </button>}
            <button type="button" className="daily-secondary" disabled={disabled(letter)}
              onClick={() => void act(letter, "archive")}>归档</button>
            <button type="button" className="daily-secondary" disabled={disabled(letter)}
              onClick={() => void act(letter, "delete")}>删除</button>
          </div>
          {state === "opened" && openId === letter.letter_id && <div className="letter-body">
            {bodies[letter.letter_id] === undefined
              ? <p className="memory-note">正在取信…</p>
              : <MarkdownMessage content={bodies[letter.letter_id]} />}
          </div>}
        </li>;
      })}
    </ul>
    {total > PAGE && <div className="memory-pagination">
      <button type="button" className="daily-secondary" disabled={!offset || loading}
        onClick={() => setOffset(Math.max(0, offset - PAGE))}>上一页</button>
      <span>{total} 封 · 第 {Math.floor(offset / PAGE) + 1} 页</span>
      <button type="button" className="daily-secondary" disabled={offset + letters.length >= total || loading}
        onClick={() => setOffset(offset + PAGE)}>下一页</button>
    </div>}
  </div>;
}
