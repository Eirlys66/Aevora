import { useLayoutEffect, useRef } from "react";
import type { AevoraTheme } from "./theme";
import "./ThemeSwitch.css";

type Props = { theme: AevoraTheme; onChange: (theme: AevoraTheme) => void };
type Controller = { sync: (theme: AevoraTheme) => void; dispose: () => void };

function mountSwitch(button: HTMLButtonElement, initial: AevoraTheme, onChange: (theme: AevoraTheme) => void): Controller {
  const clamp = (n: number) => Math.max(0, Math.min(1, n));
  const mix = (a: number, b: number, p: number) => a + (b - a) * p;
  const color = (a: number[], b: number[], p: number) => `rgb(${a.map((v, i) => Math.round(mix(v, b[i], p))).join(",")})`;
  const reduced = matchMedia("(prefers-reduced-motion: reduce)");
  const reduceMotion = () => reduced.matches || button.closest('[data-motion="reduce"]') !== null;
  const moon: { x: number; y: number }[] = [], sun: { x: number; y: number }[] = [];
  for (let y = 23; y <= 77; y += 4.6) for (let x = 23; x <= 77; x += 4.6) {
    if (Math.hypot(x - 49, y - 51) < 27 && Math.hypot(x - 61, y - 41) > 25) moon.push({ x, y });
  }
  for (let y = 39; y <= 61; y += 4.3) for (let x = 39; x <= 61; x += 4.3) {
    if (Math.hypot(x - 50, y - 50) < 12) sun.push({ x, y });
  }
  for (let ray = 0; ray < 8; ray++) for (let step = 0; step < 5; step++) {
    const angle = ray * Math.PI / 4, radius = 20 + step * 2.6;
    sun.push({ x: 50 + Math.cos(angle) * radius, y: 50 + Math.sin(angle) * radius });
  }
  const icon = button.querySelector<SVGSVGElement>(".celestial-mark")!;
  const thumb = button.querySelector<HTMLElement>(".thumb")!;
  const ns = "http://www.w3.org/2000/svg", count = Math.max(moon.length, sun.length);
  const dots = Array.from({ length: count }, (_, i) => {
    const dot = document.createElementNS(ns, "circle");
    dot.setAttribute("r", String(i % 7 === 0 ? 1.65 : 1.35));
    return dot;
  });
  const star = document.createElementNS(ns, "path");
  star.setAttribute("d", "M73 20v10m-5-5h10M81 37v5m-2.5-2.5h5");
  icon.replaceChildren(...dots, star);
  let committed = initial === "light" ? 1 : 0, progress = committed, frame = 0;
  let pointer: { id: number; x: number; start: number; moved: boolean } | null = null;
  function paint(p: number, dragging = false, direction = 1) {
    progress = clamp(p);
    const scatter = reduceMotion() ? 0 : Math.sin(Math.PI * progress);
    button.style.setProperty("--p", progress.toFixed(5));
    if (progress === 0) button.style.removeProperty("--edge-boost");
    else button.style.setProperty("--edge-boost", `brightness(${1 + progress})`);
    button.style.setProperty("--edge-color", color([198, 185, 232], [209, 192, 221], progress));
    button.style.setProperty("--edge-offset", String(-54 + 49 * progress + direction * scatter * 7));
    button.style.setProperty("--glow", dragging ? String(.72 + .20 * scatter) : ".62");
    button.style.borderColor = color([78, 73, 97], [205, 192, 207], progress);
    thumb.style.borderColor = color([121, 111, 143], [219, 201, 172], progress);
    thumb.style.boxShadow = `inset 0 1px 0 #ffffff59,0 4px 12px rgba(20,18,35,${.16 - progress * .07})`;
    button.classList.toggle("is-dragging", dragging);
    icon.style.color = color([237, 232, 245], [157, 120, 68], progress);
    dots.forEach((dot, i) => {
      const a = moon[Math.floor(i * moon.length / count)], b = sun[Math.floor(i * sun.length / count)];
      const angle = i * 2.399963, excursion = scatter * (8 + (i % 5) * 2.1);
      dot.setAttribute("cx", (mix(a.x, b.x, progress) + Math.cos(angle) * excursion).toFixed(2));
      dot.setAttribute("cy", (mix(a.y, b.y, progress) + Math.sin(angle) * excursion).toFixed(2));
      dot.style.opacity = String(1 - scatter * (.16 + (i % 3) * .08));
    });
    star.style.opacity = String((1 - progress) ** 3 * .8);
  }
  function settle(value: number, commit = true) {
    cancelAnimationFrame(frame);
    const start = progress, delta = value - start;
    if (commit) { committed = value; onChange(value ? "light" : "dark"); }
    if (reduceMotion() || document.hidden || Math.abs(delta) < .001) { paint(value); return; }
    const began = performance.now();
    const tick = (now: number) => {
      const t = clamp((now - began) / 420);
      paint(start + delta * (1 - (1 - t) ** 3), t < 1, Math.sign(delta) || 1);
      if (t < 1) frame = requestAnimationFrame(tick);
    };
    frame = requestAnimationFrame(tick);
  }
  const down = (event: PointerEvent) => {
    if ((event.pointerType === "mouse" && event.button !== 0) || !event.isPrimary || pointer) return;
    cancelAnimationFrame(frame);
    pointer = { id: event.pointerId, x: event.clientX, start: progress, moved: false };
    button.setPointerCapture(event.pointerId); paint(progress, true);
  };
  const move = (event: PointerEvent) => {
    if (!pointer || pointer.id !== event.pointerId) return;
    const dx = event.clientX - pointer.x;
    if (Math.abs(dx) > 4) pointer.moved = true;
    if (pointer.moved) paint(pointer.start + dx / 62, true, Math.sign(dx) || 1);
  };
  const up = (event: PointerEvent) => {
    if (!pointer || pointer.id !== event.pointerId) return;
    const value = pointer.moved ? (progress >= .5 ? 1 : 0) : 1 - committed;
    pointer = null; button.releasePointerCapture(event.pointerId); settle(value);
  };
  const cancel = () => { if (pointer) { pointer = null; settle(committed, false); } };
  const click = (event: MouseEvent) => { if (event.detail === 0) settle(1 - committed); };
  const key = (event: KeyboardEvent) => {
    if (![" ", "Enter", "ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return;
    event.preventDefault(); pointer = null;
    settle(["ArrowLeft", "Home"].includes(event.key) ? 0 : ["ArrowRight", "End"].includes(event.key) ? 1 : 1 - committed);
  };
  const pause = () => { cancelAnimationFrame(frame); pointer = null; paint(committed); };
  const visibility = () => { if (document.hidden) pause(); };
  button.addEventListener("pointerdown", down); button.addEventListener("pointermove", move);
  button.addEventListener("pointerup", up); button.addEventListener("pointercancel", cancel);
  button.addEventListener("lostpointercapture", cancel); button.addEventListener("click", click);
  button.addEventListener("keydown", key); reduced.addEventListener("change", pause);
  document.addEventListener("visibilitychange", visibility);
  paint(committed);
  return {
    sync(theme) { const value = theme === "light" ? 1 : 0; if (value !== committed) { committed = value; pointer = null; settle(value, false); } },
    dispose() {
      cancelAnimationFrame(frame);
      button.removeEventListener("pointerdown", down); button.removeEventListener("pointermove", move);
      button.removeEventListener("pointerup", up); button.removeEventListener("pointercancel", cancel);
      button.removeEventListener("lostpointercapture", cancel); button.removeEventListener("click", click);
      button.removeEventListener("keydown", key); reduced.removeEventListener("change", pause);
      document.removeEventListener("visibilitychange", visibility); icon.replaceChildren();
    },
  };
}

export default function ThemeSwitch({ theme, onChange }: Props) {
  const button = useRef<HTMLButtonElement>(null), controller = useRef<Controller | null>(null);
  const callback = useRef(onChange); callback.current = onChange;
  const initial = useRef(theme);
  useLayoutEffect(() => {
    const mounted = mountSwitch(button.current!, initial.current, (next) => callback.current(next));
    controller.current = mounted;
    return () => { mounted.dispose(); controller.current = null; };
  }, []);
  useLayoutEffect(() => { controller.current?.sync(theme); }, [theme]);
  return <button ref={button} type="button" className="aevora-theme-switch" role="switch" aria-label="深色模式" aria-checked={theme === "dark"}>
    <span className="track-night" aria-hidden="true"><i /><i /><i /></span>
    <span className="track-day" aria-hidden="true"><span className="dawn-haze" /></span>
    <span className="thumb" aria-hidden="true"><span className="thumb-wash" />
      <svg className="edge edge-bloom" viewBox="0 0 88 88"><rect x="3" y="3" width="82" height="82" rx="26" pathLength="100" /></svg>
      <svg className="edge edge-fine" viewBox="0 0 88 88"><rect x="3" y="3" width="82" height="82" rx="26" pathLength="100" /></svg>
      <svg className="celestial-mark" viewBox="0 0 100 100" />
    </span>
  </button>;
}
