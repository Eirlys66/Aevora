import { useEffect, useRef, useState } from "react";
import { getReadingStats, type ReadingStatsResponse } from "../../api/readingMemorial";
import { errorMessage } from "../../format";
import { PartnerReadingTracesCard } from "./PartnerReadingTracesCard";

export default function ReadingStatsPanel({
  personaId,
  onError,
}: {
  personaId: string;
  onError: (msg: string | null) => void;
}) {
  const [stats, setStats] = useState<ReadingStatsResponse | null>(null);
  const seqRef = useRef(0);

  useEffect(() => {
    const seq = ++seqRef.current;
    setStats(null);
    getReadingStats({ persona_id: personaId || undefined })
      .then((res) => {
        if (seq === seqRef.current) setStats(res);
      })
      .catch((e) => {
        if (seq === seqRef.current) onError(errorMessage(e));
      });
  }, [personaId, onError]);

  const humanSec = stats?.human.active_seconds_total || 0;
  const humanLabel = humanSec >= 60 ? `${Math.round(humanSec / 60)} 分钟` : `${humanSec} 秒`;

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 14 }}>
      <div className="mem-stat-grid">
        <div className="mem-stat-card">
          <span className="rr-muted">人类有效阅读</span>
          <span className="mem-stat-val">{humanLabel}</span>
          <small className="rr-muted">精读章节 {stats?.human.deep_read_chapters || 0} 章</small>
        </div>
        <div className="mem-stat-card">
          <span className="rr-muted">人格阅读处理（精读 / 略读）</span>
          <span className="mem-stat-val">{stats?.persona.deep_read_chars || 0} 字</span>
          <small className="rr-muted">
            精读 {stats?.persona.deep_read_paragraphs || 0} 段 / 略读 {stats?.persona.skimmed_count || 0} 次 / 平均耗时 {stats?.persona.avg_latency_ms || 0} ms
          </small>
        </div>
        <div className="mem-stat-card">
          <span className="rr-muted">后台整理（不计入共同阅读）</span>
          <span className="mem-stat-val">{stats?.background_organize.organized_records_count || 0} 条</span>
          <small className="rr-muted">仅记录摘要整理任务，绝不计为双方共同阅读</small>
        </div>
      </div>

      {stats?.book_traces && stats.book_traces.length > 0 && (
        <section className="rr-panel-card" style={{ display: "flex", flexDirection: "column", gap: 10 }}>
          <h3 style={{ margin: 0 }}>他的阅读痕迹</h3>
          {stats.book_traces.map((tr) => (
            <PartnerReadingTracesCard key={tr.space_id} traces={tr} showBookTitle />
          ))}
        </section>
      )}

      {stats && stats.completed_books.length > 0 && (
        <section className="rr-panel-card">
          <h3 style={{ margin: 0 }}>共同读完的书</h3>
          <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
            {stats.completed_books.map((b) => (
              <div key={b.space_id} className="rr-row" style={{ justifyContent: "space-between", flexWrap: "wrap", gap: 6 }}>
                <span>《{b.title}》{b.author ? ` · ${b.author}` : ""}</span>
                <span className="rr-row" style={{ gap: 6 }}>
                  {b.is_first_joint_book && <span className="rr-badge is-brass">第一本共同读完</span>}
                  <span className="rr-muted" style={{ fontSize: 12 }}>{b.joint_completed_at?.slice(0, 10)}</span>
                </span>
              </div>
            ))}
          </div>
        </section>
      )}

      <section className="rr-panel-card">
        <h3 style={{ margin: 0 }}>共同阅读日历（无排名 · 无打卡）</h3>
        {(!stats || stats.calendar_days.length === 0) ? (
          <p className="rr-muted" style={{ margin: 0 }}>暂无阅读活动记录。</p>
        ) : (
          <div className="mem-cal-list">
            {stats.calendar_days.map((d) => (
              <div key={d.date} className={`mem-cal-chip${d.is_joint_day ? " is-joint" : ""}`}>
                <strong>{d.date}</strong> · {d.is_joint_day ? "共同阅读" : d.user_active_seconds > 0 ? "我阅读" : "对方阅读"}
              </div>
            ))}
          </div>
        )}
      </section>
    </div>
  );
}
