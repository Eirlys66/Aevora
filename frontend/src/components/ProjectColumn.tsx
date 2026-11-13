import { useState, type FormEvent } from "react";
import type { Project } from "../types";

interface Props {
  projects: Project[];
  activeId: string | null;
  onSelect: (project: Project) => void;
  onCreate: (name: string, goal: string) => Promise<void>;
}

export default function ProjectColumn({ projects, activeId, onSelect, onCreate }: Props) {
  const [name, setName] = useState("");
  const [goal, setGoal] = useState("");
  const [busy, setBusy] = useState(false);
  const [open, setOpen] = useState(false);

  async function submit(event: FormEvent) {
    event.preventDefault();
    if (!name.trim() || busy) return;
    setBusy(true);
    try {
      await onCreate(name.trim(), goal.trim());
      setName("");
      setGoal("");
      setOpen(false);
    } finally {
      setBusy(false);
    }
  }

  return (
    <aside className="col col-projects">
      <header className="col-head">
        <span className="col-title">项目</span>
        <button type="button" className="btn tiny" onClick={() => setOpen((v) => !v)}>
          {open ? "收起" : "新建"}
        </button>
      </header>

      {open && (
        <form className="stack pad" onSubmit={submit}>
          <input
            value={name}
            onChange={(e) => setName(e.target.value)}
            placeholder="项目名（同时作为目录名）"
            autoComplete="off"
          />
          <textarea
            value={goal}
            onChange={(e) => setGoal(e.target.value)}
            placeholder="项目目标（可选）"
            rows={2}
          />
          <button type="submit" className="btn primary" disabled={busy || !name.trim()}>
            {busy ? "创建中…" : "创建项目"}
          </button>
        </form>
      )}

      <ul className="list">
        {projects.map((project) => (
          <li key={project.id}>
            <button
              type="button"
              className={`item ${project.id === activeId ? "active" : ""}`}
              onClick={() => onSelect(project)}
            >
              <span className="item-title">{project.name}</span>
              <span className="item-sub">{project.goal || "未填写目标"}</span>
            </button>
          </li>
        ))}
        {projects.length === 0 && <li className="empty">还没有项目</li>}
      </ul>
    </aside>
  );
}
