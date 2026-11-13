import { useState, type FormEvent } from "react";
import type { Project, Task } from "../types";
import { phaseLabel } from "../format";

interface Props {
  project: Project;
  tasks: Task[];
  activeTaskId: string | null;
  onSelect: (task: Task) => void;
  onCreate: (title: string, goal: string) => Promise<void>;
  onBack: () => void;
}

export default function TaskColumn({ project, tasks, activeTaskId, onSelect, onCreate, onBack }: Props) {
  const [title, setTitle] = useState("");
  const [goal, setGoal] = useState("");
  const [busy, setBusy] = useState(false);
  const [open, setOpen] = useState(false);

  async function submit(event: FormEvent) {
    event.preventDefault();
    if (!title.trim() || busy) return;
    setBusy(true);
    try {
      await onCreate(title.trim(), goal.trim());
      setTitle("");
      setGoal("");
      setOpen(false);
    } finally {
      setBusy(false);
    }
  }

  return (
    <section className="col col-tasks">
      <header className="col-head">
        <button type="button" className="btn tiny ghost mobile-only" onClick={onBack}>
          ← 项目
        </button>
        <span className="col-title" title={project.work_root}>
          {project.name}
        </span>
        <button type="button" className="btn tiny" onClick={() => setOpen((v) => !v)}>
          {open ? "收起" : "新建"}
        </button>
      </header>

      <div className="workroot" title={project.work_root}>
        {project.work_root}
      </div>

      {open && (
        <form className="stack pad" onSubmit={submit}>
          <input
            value={title}
            onChange={(e) => setTitle(e.target.value)}
            placeholder="任务标题"
            autoComplete="off"
          />
          <textarea
            value={goal}
            onChange={(e) => setGoal(e.target.value)}
            placeholder="任务目标（可选）"
            rows={2}
          />
          <button type="submit" className="btn primary" disabled={busy || !title.trim()}>
            {busy ? "创建中…" : "创建任务"}
          </button>
        </form>
      )}

      <ul className="list">
        {tasks.map((task) => (
          <li key={task.id}>
            <button
              type="button"
              className={`item ${task.id === activeTaskId ? "active" : ""}`}
              onClick={() => onSelect(task)}
            >
              <span className="item-title">{task.title}</span>
              <span className={`badge phase-${task.phase}`}>{phaseLabel(task.phase)}</span>
            </button>
          </li>
        ))}
        {tasks.length === 0 && <li className="empty">该还没有任务</li>}
      </ul>
    </section>
  );
}
