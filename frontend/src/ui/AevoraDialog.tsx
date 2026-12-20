import { type ReactNode, useId, useLayoutEffect, useRef } from "react";
import "./theme.css";

type Props = { title: string; eyebrow?: string; description: string; children: ReactNode; onClose: () => void };

/** Native modal keeps keyboard focus and the background inert, including on mobile. */
export default function AevoraDialog({ title, eyebrow, description, children, onClose }: Props) {
  const dialogRef = useRef<HTMLDialogElement>(null);
  const titleId = useId();
  const descriptionId = useId();
  const backdropDown = useRef(false);
  useLayoutEffect(() => {
    const dialog = dialogRef.current!;
    dialog.showModal();
    window.dispatchEvent(new Event('aevora-modal-changed'));
    return () => {dialog.close();window.dispatchEvent(new Event('aevora-modal-changed'));};
  }, []);
  const isOutside = (x: number, y: number) => {
    const rect = dialogRef.current!.getBoundingClientRect();
    return x < rect.left || x > rect.right || y < rect.top || y > rect.bottom;
  };

  return <dialog ref={dialogRef} className="aevora-ui aevora-dialog" aria-labelledby={titleId} aria-describedby={descriptionId}
    onCancel={(event) => { event.preventDefault(); onClose(); }}
    onKeyDown={(event) => {
      if (event.key !== "Tab") return;
      const controls = [...event.currentTarget.querySelectorAll<HTMLElement>('button:not(:disabled), input:not(:disabled), select:not(:disabled), textarea:not(:disabled), a[href], [tabindex]:not([tabindex="-1"])')]
        .filter((element) => element.getClientRects().length > 0);
      const first = controls[0], last = controls[controls.length - 1];
      if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last?.focus(); }
      else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first?.focus(); }
    }}
    onPointerDown={(event) => { backdropDown.current = event.target === event.currentTarget && isOutside(event.clientX, event.clientY); }}
    onPointerUp={(event) => {
      if (backdropDown.current && event.target === event.currentTarget && isOutside(event.clientX, event.clientY)) onClose();
      backdropDown.current = false;
    }} onPointerCancel={() => { backdropDown.current = false; }}>
    <header className="aevora-dialog-heading">
      <div className="aevora-dialog-atmosphere" aria-hidden="true" />
      <div className="aevora-heading-row">
        <span className="aevora-heading-symbol" aria-hidden="true">✧</span>
        <div>{eyebrow && <span className="aevora-eyebrow">{eyebrow}</span>}<h2 id={titleId}>{title}</h2></div>
        <button type="button" className="aevora-icon-button" aria-label={`关闭${title}`} onClick={onClose} autoFocus>
          <svg viewBox="0 0 24 24" aria-hidden="true"><path d="m7 7 10 10M17 7 7 17" /></svg>
        </button>
      </div>
      <p id={descriptionId}>{description}</p>
    </header>
    <div className="aevora-dialog-content">{children}</div>
  </dialog>;
}
