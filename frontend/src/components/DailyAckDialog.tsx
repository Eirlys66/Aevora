/**
 * 「每日首次确认」弹窗。
 *
 * 取消 = 不发送：本组件只回调 onCancel，调用方必须丢弃待发内容，
 * 不能"取消后偷偷再发一次"。
 */

interface Props {
  prompt: string;
  preview: string;
  day: string;
  busy: boolean;
  onConfirm: () => void;
  onCancel: () => void;
}

export default function DailyAckDialog({ prompt, preview, day, busy, onConfirm, onCancel }: Props) {
  return (
    <div className="modal-backdrop" role="dialog" aria-modal="true" aria-labelledby="daily-ack-title">
      <div className="modal">
        <h2 id="daily-ack-title">{prompt}</h2>
        <p className="muted">
          这是 Aevora 今天第一次在「默认同意」下发送消息（{day}）。
          确认后，今天在**任何任务**里发送都不再重复提示；明天会再问一次。
        </p>
        <div className="preview">
          <div className="preview-label">即将发送</div>
          <div className="preview-body">{preview}</div>
        </div>
        <p className="muted small">
          本次确认只覆盖当前提案版本、项目目录与已列出的低风险能力。高风险操作仍需单独确认。
        </p>
        <div className="modal-actions">
          <button type="button" className="btn ghost" onClick={onCancel} disabled={busy}>
            取消，不发送
          </button>
          <button type="button" className="btn primary" onClick={onConfirm} disabled={busy}>
            {busy ? "发送中…" : "继续发送"}
          </button>
        </div>
      </div>
    </div>
  );
}
