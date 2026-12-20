import "./TrainLandingArt.css";

type Artwork = "welcome-hero" | "soren-carriage" | "astar-carriage";

// Per-artwork toggle as custom /train-dark/{name}-720.webp & -1440.webp illustrations are added.
const DARK_ART_READY: Record<Artwork, boolean> = {
  "welcome-hero": true,
  "soren-carriage": true,
  "astar-carriage": true,
};

/** Decorative art stays separate from live names, links and notification counts. */
export function TrainArtwork({ name, theme = "light", className = "", priority = false }: {
  name: Artwork; theme?: "light" | "dark"; className?: string; priority?: boolean;
}) {
  const useDarkAssets = theme === "dark" && DARK_ART_READY[name];
  const dir = useDarkAssets ? "train-dark" : "train-light";
  const nightGrade = theme === "dark" && !useDarkAssets ? " train-art-night-grade" : "";
  return <picture className={`train-art${nightGrade} ${className}`.trim()} aria-hidden="true">
    <source media="(max-width: 680px)" srcSet={`/${dir}/${name}-720.webp`} />
    <img src={`/${dir}/${name}-1440.webp`} alt="" width="1440" height={name === "welcome-hero" ? 960 : 778}
      loading={priority ? "eager" : "lazy"} fetchPriority={priority ? "high" : "auto"} decoding="async" draggable={false} />
  </picture>;
}

export function TrainEntryIcon({ name, lit = false }: {
  name: "signal" | "daily" | "work" | "creation" | "album" | "reserved"; lit?: boolean;
}) {
  const drawings = {
    signal: <><path d="M27 61h18M31 61V13h8v48M28 19h16M28 53h16" /><path fill="var(--train-icon-fill, var(--train-green))" d="M20 24q0-7 8-7h13q8 0 8 7v20q0 7-8 7H28q-8 0-8-7Z" /><circle className={lit ? "train-signal is-lit" : "train-signal"} cx="35" cy="34" r="10" /><path d="M24 12h23M33 7h6" /></>,
    daily: <><path fill="var(--train-icon-fill, var(--train-green))" d="M13 14q19-8 38 0v44H13Z" /><path fill="var(--train-icon-paper, var(--train-paper))" d="M23 20h18v37H23Z" /><path d="M17 27h4m22 0h4M18 19v19m28-19v19M29 22v23h8V22M11 59h42M8 65h48M16 57V42m32 15V42M13 42h8m22 0h8" /><circle cx="37" cy="49" r="1" /></>,
    work: <><path d="M10 58h44M17 57l4-27 18-14M22 29l12 15" /><path fill="var(--train-brass)" d="m32 17 11-9 11 17-19 5Z" /><path fill="var(--train-icon-paper, var(--train-paper))" d="M27 48h24v7H27Zm-3-8h24v7H24Z" /><path d="M31 43h14m-14 8h16M14 62h39" /></>,
    creation: <><path fill="var(--train-icon-paper, var(--train-paper))" d="m9 19 22 4 23-5v39l-22 5-23-4Z" /><path d="M32 25v35M14 26l12 2m-12 7 11 2m-11 6 8 2M38 28l11-3m-11 11 10-3" /><path fill="var(--train-brass)" d="m41 52 13-23 4 3-13 23-6 4Z" /></>,
    album: <><path fill="var(--train-icon-fill, var(--train-green))" d="m13 12 39-4 5 48-39 4Z" /><path fill="var(--train-icon-paper, var(--train-paper))" d="m19 20 28-3 2 24-28 3Z" /><path d="m23 37 6-8 6 4 6-8 5 10M17 62l38-4M8 17l4 42" /><circle cx="39" cy="24" r="3" /></>,
    reserved: <><path d="m32 12 5 14 15 5-15 5-5 15-5-15-15-5 15-5Z" /><circle cx="32" cy="32" r="24" /><path d="M32 6v7m0 38v7M6 32h7m38 0h7" /></>,
  };
  return <svg className={`train-entry-icon train-icon-${name}`} viewBox="0 0 64 72" fill="none" stroke="currentColor"
    strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">{drawings[name]}</svg>;
}
