import { useCallback, useEffect, useRef, useState } from "react";
import { listDailyPersonas, type DailyPersona } from "../../api/personas";
import { patchReadingSpace } from "../../api/reading";
import {
  getOrganizeWorkerState,
  getReadingAutonomyStatus,
  setOrganizeWorkerState,
  updateReadingAutonomyPolicy,
  type ReadingAutonomyPolicy,
  type ReadingAutonomySpaceItem,
  type ReadingAutonomyStatus,
} from "../../api/readingAutonomy";
import { errorMessage } from "../../format";
import ReadingAutonomyQuotaForm from "./ReadingAutonomyQuotaForm";
import ReadingAutonomySpacesSection from "./ReadingAutonomySpacesSection";

const REASON_LABELS: Record<string, string> = {
  ok: "可执行",
  policy_disabled: "未开启",
  door_locked: "关门暂停",
  quiet_hours: "静默时段",
  outside_window: "非允许时段",
  daily_session_limit_reached: "已达次数上限",
  daily_char_limit_reached: "已达正文字数上限",
};

export default function ReadingAutonomyPanel({
  initialPersonaId,
  onError,
}: {
  initialPersonaId?: string;
  onError: (msg: string | null) => void;
}) {
  const [personas, setPersonas] = useState<DailyPersona[]>([]);
  const [personaId, setPersonaId] = useState(initialPersonaId || "");
  const [loadedPersonaId, setLoadedPersonaId] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [status, setStatus] = useState<ReadingAutonomyStatus | null>(null);
  const [draft, setDraft] = useState<ReadingAutonomyPolicy | null>(null);
  const [workerEnabled, setWorkerEnabled] = useState(false);
  const [saving, setSaving] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);
  const reqSeqRef = useRef(0);

  useEffect(() => {
    listDailyPersonas()
      .then((ps) => {
        setPersonas(ps);
        setPersonaId((prev) => prev || initialPersonaId || ps[0]?.id || "");
      })
      .catch(() => {});
    getOrganizeWorkerState()
      .then((r) => setWorkerEnabled(r.enabled))
      .catch(() => {});
  }, [initialPersonaId]);

  const load = useCallback(async (pid: string) => {
    const seq = ++reqSeqRef.current;
    // P4B-06: 切换人格时立即清空旧表单与书目，防止跨人格误保存
    setStatus(null);
    setDraft(null);
    setLoadedPersonaId(null);
    setNotice(null);
    setLoadError(null);
    if (!pid) {
      setLoading(false);
      return;
    }
    setLoading(true);
    try {
      const st = await getReadingAutonomyStatus(pid);
      if (reqSeqRef.current !== seq) return;
      setStatus(st);
      setDraft(st.policy);
      setLoadedPersonaId(pid);
      onError(null);
    } catch (e) {
      if (reqSeqRef.current === seq) {
        const msg = errorMessage(e);
        setLoadError(msg);
        onError(msg);
      }
    } finally {
      if (reqSeqRef.current === seq) setLoading(false);
    }
  }, [onError]);

  useEffect(() => {
    void load(personaId);
  }, [personaId, load]);

  const matchesPersona = Boolean(personaId && loadedPersonaId === personaId && !loading);

  async function savePolicy() {
    if (!personaId || !draft || !matchesPersona) return;
    const reqPersona = personaId;
    const seq = reqSeqRef.current;
    setSaving(true);
    setNotice(null);
    try {
      const st = await updateReadingAutonomyPolicy(reqPersona, {
        enabled: draft.enabled,
        allow_auto_note: draft.allow_auto_note,
        allow_auto_reply: draft.allow_auto_reply,
        allow_daily_mention: draft.allow_daily_mention,
        quiet_hours_respect: draft.quiet_hours_respect,
        allowed_window_enabled: draft.allowed_window_enabled,
        allowed_window_start: draft.allowed_window_start,
        allowed_window_end: draft.allowed_window_end,
        timezone: draft.timezone,
        daily_session_limit: Number(draft.daily_session_limit) || 0,
        daily_char_limit: Number(draft.daily_char_limit) || 0,
        per_session_char_limit: Number(draft.per_session_char_limit) || 0,
      });
      if (reqSeqRef.current !== seq || reqPersona !== personaId) return;
      setStatus(st);
      setDraft(st.policy);
      setLoadedPersonaId(reqPersona);
      setNotice("已保存自主阅读设置与消费上限。");
    } catch (e) {
      if (reqSeqRef.current === seq) onError(errorMessage(e));
    } finally {
      setSaving(false);
    }
  }

  async function toggleSpacePerm(
    sp: ReadingAutonomySpaceItem,
    field: "free_reading_enabled" | "allow_auto_note" | "allow_auto_reply",
  ) {
    if (!matchesPersona) return;
    const reqPersona = personaId;
    const seq = reqSeqRef.current;
    const nextVal = !sp[field];
    try {
      const res = await patchReadingSpace(sp.space_id, { [field]: nextVal });
      if (reqSeqRef.current !== seq || reqPersona !== personaId) return;
      // P4B-04: 只更新对应书目状态，绝不重载覆盖未保存的总开关与额度草稿
      setStatus((prev) => {
        if (!prev) return prev;
        return {
          ...prev,
          eligible_spaces: prev.eligible_spaces.map((item) =>
            item.space_id === sp.space_id
              ? {
                  ...item,
                  free_reading_enabled: Boolean(res.space.free_reading_enabled),
                  allow_auto_note: Boolean(res.space.allow_auto_note ?? item.allow_auto_note),
                  allow_auto_reply: Boolean(res.space.allow_auto_reply ?? item.allow_auto_reply),
                }
              : item,
          ),
        };
      });
    } catch (e) {
      onError(errorMessage(e));
    }
  }

  async function toggleWorker(checked: boolean) {
    try {
      const res = await setOrganizeWorkerState(checked);
      setWorkerEnabled(res.enabled);
    } catch (e) {
      onError(errorMessage(e));
    }
  }

  const u = matchesPersona ? status?.usage_today : null;
  const reasonLabel = matchesPersona
    ? (REASON_LABELS[status?.block_reason || "policy_disabled"] || status?.block_reason || "未开启")
    : (loading ? "加载中…" : loadError ? "加载失败" : "待加载");

  return (
    <div className="rr-scroll">
      <div className="rr-shelf-inner" style={{ maxWidth: 820 }}>
        <section className="rr-panel-card">
          <div className="rr-row" style={{ justifyContent: "space-between", flexWrap: "wrap", gap: 8 }}>
            <div>
              <h2 style={{ margin: 0 }}>自主阅读与消费额度</h2>
              <p className="rr-muted" style={{ margin: "4px 0 0" }}>阅读属于他的自主生活。以下额度只是消费上限，不是必须完成的打卡指标。</p>
            </div>
            <span className={`rr-badge${matchesPersona && status?.allowed_now ? " is-brass" : ""}`}>{reasonLabel}</span>
          </div>
          <div className="rr-row" style={{ flexWrap: "wrap", gap: 10 }}>
            <label className="rr-field" style={{ minWidth: 160 }}>
              选择人格
              <select className="rr-select" value={personaId} onChange={(e) => setPersonaId(e.target.value)}>
                {personas.map((p) => <option key={p.id} value={p.id}>{p.label}</option>)}
              </select>
            </label>
            {u && (
              <div className="rr-muted" style={{ fontSize: 13 }}>
                今日已用：会话 {u.sessions_used}/{u.daily_session_limit} · 阅读正文 {u.chars_used}/{u.daily_char_limit} 字
              </div>
            )}
          </div>
          {loading && <p className="rr-muted" role="status">正在读取当前人格的自主阅读设置…</p>}
          {loadError && !loading && (
            <div className="rr-row" role="alert" style={{ flexWrap: "wrap", gap: 8 }}>
              <span className="rr-muted">无法加载当前人格设置：{loadError}（已停用编辑，避免误改他人配置）</span>
              <button type="button" className="rr-btn" onClick={() => void load(personaId)}>重试</button>
            </div>
          )}
          {matchesPersona && draft && (
            <ReadingAutonomyQuotaForm
              draft={draft}
              saving={saving}
              notice={notice}
              onChange={setDraft}
              onSave={() => void savePolicy()}
            />
          )}
        </section>

        <ReadingAutonomySpacesSection
          spaces={matchesPersona ? (status?.eligible_spaces || []) : []}
          workerEnabled={workerEnabled}
          onToggleSpace={(sp, f) => void toggleSpacePerm(sp, f)}
          onToggleWorker={(c) => void toggleWorker(c)}
        />
      </div>
    </div>
  );
}
