import { lazy, Suspense, useCallback, useEffect, useRef, useState } from "react";
import * as api from "./api";
import DailyArea from "./components/DailyArea";
import DailyPersonaHome from "./components/DailyPersonaHome";
import DailyHomeAlbum from "./components/DailyHomeAlbum";
import AccessGate from "./components/AccessGate";
import WelcomePage from "./components/WelcomePage";
import Starcore from "./components/Starcore";
import ProjectColumn from "./components/ProjectColumn";
import TaskColumn from "./components/TaskColumn";
import CodexWorkbench from "./components/CodexWorkbench";
import WorkspaceStudioShell from "./components/WorkspaceStudioShell";
import WorkspaceGalleryShell from "./components/WorkspaceGalleryShell";
import { errorMessage } from "./format";
import type { Project, Task } from "./types";

const ReadingRoomShell = lazy(() => import("./components/reading/ReadingRoomShell").catch(() => ({
  default: ({ onBack }: { onBack: () => void }) => (
    <section className="empty" role="alert">
      <p>读书室加载失败，请检查网络或刷新页面。</p>
      <button onClick={() => window.location.reload()}>刷新重试</button>
      <button onClick={onBack}>返回</button>
    </section>
  ),
})));

type View = "projects" | "tasks" | "task";
type WorkspaceTab = "repair" | "studio" | "gallery";

type AppRoute =
  | { page: "home" }
  | { page: "starcore" }
  | { page: "daily-home" }
  | { page: "daily-album" }
  | { page: "reading"; personaId?: string; spaceId?: string; bookId?: string; para?: number; highlightId?: string; bookmarkId?: string; journalId?: string; noticeId?: string; view?: "shelf" | "excerpts" | "autonomy" | "invitations" | "memorial" | "bookshop"; invitationId?: string }
  | { page: "daily-persona"; personaId: string; conversationId?: string; messageId?: string; panel?: "models"|"memoryCenter"|"tools"; memoryKind?: "batch"|"topic"; item?:string; settings?:"memory"; packageId?: string; section?: "experiences"; expTab?: "personal"|"shared"|"proposed"|"inactive" }
  | { page: "workspace"; tab: WorkspaceTab; personaId?: string; creationId?: string };

function readRoute(): AppRoute {
  const [route, query = ""] = window.location.hash.replace(/^#/, "").split("?");
  if (route === "/daily" || route === "/daily/") return { page: "daily-home" };
  if (route === "/starcore") return { page: "starcore" };
  if (route === "/workspace" || route === "/workspace/" || route === "/workspace/repair") {
    const params = new URLSearchParams(query);
    const tabParam = params.get("tab");
    const tab: WorkspaceTab = tabParam === "studio" || tabParam === "gallery" ? tabParam : "repair";
    return {
      page: "workspace",
      tab,
      personaId: params.get("persona") || undefined,
      creationId: params.get("creation") || undefined,
    };
  }
  if (route === "/workspace/studio") {
    const params = new URLSearchParams(query);
    return {
      page: "workspace",
      tab: "studio",
      personaId: params.get("persona") || undefined,
      creationId: params.get("creation") || undefined,
    };
  }
  if (route === "/workspace/gallery") return { page: "workspace", tab: "gallery" };
  if (route === "/daily/album") return { page: "daily-album" };
  if (route === "/reading" || route === "/reading/") {
    const params = new URLSearchParams(query);
    const rawPara = params.get("para");
    const parsedPara = rawPara !== null && /^\d+$/.test(rawPara) ? Number(rawPara) : undefined;
    return {
      page: "reading",
      personaId: params.get("persona") || undefined,
      spaceId: params.get("space") || undefined,
      bookId: params.get("book") || undefined,
      para: parsedPara,
      highlightId: params.get("highlight") || undefined,
      bookmarkId: params.get("bookmark") || undefined,
      journalId: params.get("journal") || undefined,
      noticeId: params.get("notice") || undefined,
      view: (["shelf", "excerpts", "autonomy", "invitations", "memorial", "bookshop"].includes(params.get("view") || "") ? params.get("view") : undefined) as "shelf" | "excerpts" | "autonomy" | "invitations" | "memorial" | "bookshop" | undefined,
      invitationId: params.get("invitation") || undefined,
    };
  }
  if (route.startsWith("/daily/")) {
    try {
      const personaId = decodeURIComponent(route.slice("/daily/".length));
      const params = new URLSearchParams(query);
      const rawPanel = params.get("panel") ?? "";
      const rawExpTab = params.get("exp_tab") ?? "";
      const expTab = (["personal", "shared", "proposed", "inactive"].includes(rawExpTab)
        ? rawExpTab
        : undefined) as "personal" | "shared" | "proposed" | "inactive" | undefined;
      if (personaId) return {
        page: "daily-persona",
        personaId,
        conversationId: params.get("conversation") || undefined,
        messageId: params.get("message") || undefined,
        panel: ["models", "memoryCenter", "tools"].includes(rawPanel) ? rawPanel as "models" | "memoryCenter" | "tools" : undefined,
        memoryKind: ["batch", "topic"].includes(params.get("kind") ?? "") ? params.get("kind") as "batch" | "topic" : undefined,
        item: params.get("item") || undefined,
        settings: params.get("settings") === "memory" ? "memory" : undefined,
        packageId: params.get("package_id") || undefined,
        section: params.get("section") === "experiences" ? "experiences" : undefined,
        expTab,
      };
    } catch {
      return { page: "daily-home" };
    }
  }
  return { page: "home" };
}

function navigate(path: string) {
  window.location.hash = path;
}

function WorkspaceApp() {
  const [projects, setProjects] = useState<Project[]>([]);
  const [activeProject, setActiveProject] = useState<Project | null>(null);
  const [tasks, setTasks] = useState<Task[]>([]);
  const [activeTaskId, setActiveTaskId] = useState<string | null>(null);
  const [detail, setDetail] = useState<Task | null>(null);
  const [view, setView] = useState<View>("projects");
  const [error, setError] = useState<string | null>(null);
  const [workspaceFocus, setWorkspaceFocus] = useState(false);
  const [route, setRoute] = useState<AppRoute>(readRoute);
  const area = route.page === "home" ? "home" : route.page === "workspace" ? "workspace" : "daily";
  const workspaceTab: WorkspaceTab = route.page === "workspace" ? route.tab : "repair";

  useEffect(() => {
    const syncRoute = () => setRoute(readRoute());
    window.addEventListener("hashchange", syncRoute);
    return () => window.removeEventListener("hashchange", syncRoute);
  }, []);

  const loadProjects = useCallback(async () => {
    try {
      setProjects(await api.listProjects());
    } catch (err) {
      setError(errorMessage(err));
    }
  }, []);

  const activeProjectRef = useRef<string | null>(null);
  const projectSeqRef = useRef(0);
  const activeTaskRef = useRef<string | null>(null);

  const refreshTask = useCallback(async (taskId: string) => {
    try {
      const taskDetail = await api.getTask(taskId);
      if (activeTaskRef.current !== taskId) return;
      setDetail(taskDetail);
    } catch (err) {
      setError(errorMessage(err));
    }
  }, []);

  useEffect(() => {
    if (route.page !== "workspace" || route.tab !== "repair") return;
    void loadProjects();
  }, [loadProjects, route]);

  const selectProject = useCallback(async (project: Project) => {
    const seq = ++projectSeqRef.current;
    activeProjectRef.current = project.id;
    setActiveProject(project);
    activeTaskRef.current = null;
    setActiveTaskId(null);
    setDetail(null);
    setTasks([]);
    setView("tasks");
    try {
      const nextTasks = await api.listTasks(project.id);
      if (activeProjectRef.current !== project.id || projectSeqRef.current !== seq) return;
      setTasks(nextTasks);
    } catch (err) {
      if (activeProjectRef.current !== project.id || projectSeqRef.current !== seq) return;
      setError(errorMessage(err));
    }
  }, []);

  const selectTask = useCallback(
    async (task: Task) => {
      activeTaskRef.current = task.id;
      setActiveTaskId(task.id);
      setView("task");
      await refreshTask(task.id);
    },
    [refreshTask],
  );

  const handleCreateProject = useCallback(
    async (name: string, goal: string) => {
      try {
        const project = await api.createProject(name, goal);
        await loadProjects();
        await selectProject(project);
      } catch (err) {
        setError(errorMessage(err));
        throw err;
      }
    },
    [loadProjects, selectProject],
  );

  const handleCreateTask = useCallback(
    async (title: string, goal: string) => {
      if (!activeProject) return;
      const targetProjectId = activeProject.id;
      const reqSeq = projectSeqRef.current;
      try {
        const task = await api.createTask(targetProjectId, title, goal);
        if (activeProjectRef.current !== targetProjectId || projectSeqRef.current !== reqSeq) {
          return;
        }
        const nextTasks = await api.listTasks(targetProjectId);
        if (activeProjectRef.current !== targetProjectId || projectSeqRef.current !== reqSeq) {
          return;
        }
        setTasks(nextTasks);
        await selectTask(task);
      } catch (err) {
        if (activeProjectRef.current !== targetProjectId || projectSeqRef.current !== reqSeq) {
          return;
        }
        setError(errorMessage(err));
        throw err;
      }
    },
    [activeProject, selectTask],
  );

  return (
    <div className="app">
      {route.page === "workspace" && <header className="topbar">
        <a className="brand brand-home" href="#/home" aria-label="Aevora 首页">Aevora</a>
        <nav className="area-nav" aria-label="区域">
          <button onClick={() => navigate("/home")}>首页</button>
          <button className={area === "daily" ? "active" : ""} onClick={() => navigate("/daily")}>日常区</button>
          <button className={area === "workspace" ? "active" : ""} onClick={() => navigate("/workspace/repair")}>工作区</button>
        </nav>
        <nav className="workspace-tabs" aria-label="工作区页签">
          <button
            type="button"
            className={workspaceTab === "repair" ? "active" : ""}
            onClick={() => navigate("/workspace/repair")}
          >
            我的修理区
          </button>
          <button
            type="button"
            className={workspaceTab === "studio" ? "active" : ""}
            onClick={() => navigate("/workspace/studio")}
          >
            人格工作室
          </button>
          <button
            type="button"
            className={workspaceTab === "gallery" ? "active" : ""}
            onClick={() => navigate("/workspace/gallery")}
          >
            作品馆
          </button>
        </nav>
        <span className="spacer" />
        <span className="muted small">test 分支</span>
      </header>}

      {route.page === "home" ? <WelcomePage /> : route.page === "starcore" ? <Starcore /> : route.page === "daily-home" ? <DailyPersonaHome
        onOpenPersona={(personaId) => navigate(`/daily/${encodeURIComponent(personaId)}`)}
      /> : route.page === "reading" ? <Suspense fallback={<p role="status">正在加载读书室…</p>}>
      <ReadingRoomShell
        personaId={route.personaId}
        initialSpaceId={route.spaceId}
        initialBookId={route.bookId}
        initialPara={route.para}
        initialHighlightId={route.highlightId}
        initialBookmarkId={route.bookmarkId}
        initialJournalId={route.journalId}
        initialNoticeId={route.noticeId}
        initialView={route.view}
        initialInvitationId={route.invitationId}
        onBack={() => navigate(route.personaId ? `/daily/${encodeURIComponent(route.personaId)}` : "/daily")}
      />
      </Suspense> : route.page === "daily-album" ? <DailyHomeAlbum
        onOpenMessage={(personaId, conversationId, messageId) => navigate(`/daily/${encodeURIComponent(personaId)}?${new URLSearchParams({ conversation: conversationId, message: messageId })}`)}
      /> : route.page === "daily-persona" ? <DailyArea
        key={`${route.personaId}:${route.conversationId ?? ""}:${route.messageId ?? ""}:${route.panel??""}:${route.item??""}:${route.settings??""}:${route.packageId??""}:${route.section??""}:${route.expTab??""}`}
        personaId={route.personaId}
        initialConversationId={route.conversationId}
        initialMessageId={route.messageId}
        initialPanel={route.panel} initialMemoryKind={route.memoryKind} initialMemoryId={route.item} initialSettings={route.settings}
        initialPackageId={route.packageId} initialSection={route.section} initialExpTab={route.expTab}
        onBack={() => navigate("/daily")}
        onError={setError}
      /> : workspaceTab === "studio" ? <WorkspaceStudioShell initialPersonaId={route.personaId} initialCreationId={route.creationId} /> : workspaceTab === "gallery" ? <WorkspaceGalleryShell /> : <div className={`cols view-${view}${workspaceFocus ? " cols-focused" : ""}`}>
        <ProjectColumn
          projects={projects}
          activeId={activeProject?.id ?? null}
          onSelect={(project) => void selectProject(project)}
          onCreate={handleCreateProject}
        />

        {activeProject ? (
          <TaskColumn
            codexMode={true}
            project={activeProject}
            tasks={tasks}
            activeTaskId={activeTaskId}
            onSelect={(task) => void selectTask(task)}
            onCreate={handleCreateTask}
            onBack={() => setView("projects")}
          />
        ) : (
          <section className="col col-tasks placeholder">
            <p className="empty">先选择或创建一个项目</p>
          </section>
        )}

        {detail ? (
          <CodexWorkbench
            key={detail.id}
            taskId={detail.id}
            title={detail.title}
            onBack={() => setView("tasks")}
            focused={workspaceFocus}
            onToggleFocus={() => setWorkspaceFocus((v) => !v)}
          />
        ) : (
          <main className="col col-workbench placeholder">
            <p className="empty">
              选择或创建一个任务，直接和 Codex 讨论、修改与测试日常区代码。
            </p>
          </main>
        )}
      </div>}

      {error && (
        <div className="toast" role="alert">
          <span>{error}</span>
          <button type="button" className="btn tiny ghost" onClick={() => setError(null)}>
            关闭
          </button>
        </div>
      )}
    </div>
  );
}

export default function App() {
  const [access, setAccess] = useState<boolean | null>(null);
  const [authenticated, setAuthenticated] = useState(false);
  const [accessError, setAccessError] = useState("");
  useEffect(() => {
    api.getAccessStatus().then(async (status) => {
      setAccess(status.token_required);
      if (!status.token_required) { setAuthenticated(true); return; }
      if (api.getApiToken()) {
        try { await api.getMeta(); setAuthenticated(true); }
        catch { api.setApiToken(""); }
      }
    }).catch((error) => {
      setAccess(false);
      setAccessError(error instanceof api.ApiError && error.code === "access_token_not_configured"
        ? "服务器尚未配置访问令牌。请先在服务器设置 AEVORA_API_TOKEN。"
        : "无法连接 Aevora API，请确认服务已启动。");
    });
  }, []);
  if (access === null) return <main className="access-gate"><p>正在连接 Aevora…</p></main>;
  if (accessError) return <main className="access-gate"><form><div className="daily-eyebrow">AEVORA</div><h1>暂时无法连接</h1><p>{accessError}</p></form></main>;
  if (access && !authenticated) return <AccessGate onAuthenticated={() => setAuthenticated(true)} />;
  return <WorkspaceApp />;
}
