import { useCallback, useEffect, useRef, useState } from "react";
import * as api from "./api";
import { DailyAckRequired } from "./api";
import type { ProposalInput, ProposalDraftResult } from "./api";
import DailyAckDialog from "./components/DailyAckDialog";
import DailyArea from "./components/DailyArea";
import DailyPersonaHome from "./components/DailyPersonaHome";
import DailyHomeAlbum from "./components/DailyHomeAlbum";
import DrafterSettings from "./components/DrafterSettings";
import AccessGate from "./components/AccessGate";
import WelcomePage from "./components/WelcomePage";
import Starcore from "./components/Starcore";
import ProjectColumn from "./components/ProjectColumn";
import TaskColumn from "./components/TaskColumn";
import TaskWorkbench from "./components/TaskWorkbench";
import { errorMessage } from "./format";
import type {
  Artifact,
  CapabilityMeta,
  EventItem,
  Message,
  Meta,
  Project,
  Task,
  TaskDetail,
} from "./types";

type View = "projects" | "tasks" | "task";

interface PendingAck {
  authorizationId: string;
  prompt: string;
  day: string;
  content: string;
}

type AppRoute =
  | { page: "home" }
  | { page: "starcore" }
  | { page: "daily-home" }
  | { page: "daily-album" }
  | { page: "daily-persona"; personaId: string; conversationId?: string; messageId?: string; panel?: "models"|"memoryCenter"; memoryKind?: "batch"|"topic"|"material"; item?:string; settings?:"memory" }
  | { page: "workspace" };

function readRoute(): AppRoute {
  const [route, query = ""] = window.location.hash.replace(/^#/, "").split("?");
  if (route === "/daily" || route === "/daily/") return { page: "daily-home" };
  if (route === "/starcore") return { page: "starcore" };
  if (route === "/workspace") return { page: "workspace" };
  if (route === "/daily/album") return { page: "daily-album" };
  if (route.startsWith("/daily/")) {
    try {
      const personaId = decodeURIComponent(route.slice("/daily/".length));
      const params = new URLSearchParams(query);
      if (personaId) return { page: "daily-persona", personaId, conversationId: params.get("conversation") || undefined, messageId: params.get("message") || undefined, panel: ["models","memoryCenter"].includes(params.get("panel")??"") ? params.get("panel") as "models"|"memoryCenter" : undefined, memoryKind: ["batch","topic","material"].includes(params.get("kind")??"") ? params.get("kind") as "batch"|"topic"|"material" : undefined, item: params.get("item")||undefined, settings: params.get("settings")==="memory"?"memory":undefined };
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
  const [meta, setMeta] = useState<Meta | null>(null);
  const [projects, setProjects] = useState<Project[]>([]);
  const [activeProject, setActiveProject] = useState<Project | null>(null);
  const [tasks, setTasks] = useState<Task[]>([]);
  const [activeTaskId, setActiveTaskId] = useState<string | null>(null);
  const [detail, setDetail] = useState<TaskDetail | null>(null);
  const [messages, setMessages] = useState<Message[]>([]);
  const [events, setEvents] = useState<EventItem[]>([]);
  const [artifacts, setArtifacts] = useState<Artifact[]>([]);
  const [view, setView] = useState<View>("projects");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [pendingAck, setPendingAck] = useState<PendingAck | null>(null);
  const [route, setRoute] = useState<AppRoute>(readRoute);
  const area = route.page === "home" ? "home" : route.page === "workspace" ? "workspace" : "daily";
  // 起草模型配置：入口放顶栏（工作区），因为它不属于某个任务/项目。
  const [showDrafterSettings, setShowDrafterSettings] = useState(false);

  const refreshRef = useRef<() => void>(() => {});

  useEffect(() => {
    const syncRoute = () => setRoute(readRoute());
    window.addEventListener("hashchange", syncRoute);
    return () => window.removeEventListener("hashchange", syncRoute);
  }, []);

  // ── 加载 ────────────────────────────────────────────────
  const loadProjects = useCallback(async () => {
    try {
      setProjects(await api.listProjects());
    } catch (err) {
      setError(errorMessage(err));
    }
  }, []);

  const refreshTask = useCallback(async (taskId: string) => {
    try {
      const [taskDetail, taskMessages, taskEvents, taskArtifacts] = await Promise.all([
        api.getTask(taskId),
        api.listMessages(taskId),
        api.listEvents(taskId, 0, 300),
        api.listTaskArtifacts(taskId),
      ]);
      setDetail(taskDetail);
      setMessages(taskMessages);
      setEvents(taskEvents.events);
      setArtifacts(taskArtifacts);
    } catch (err) {
      setError(errorMessage(err));
    }
  }, []);

  useEffect(() => {
    if (route.page !== "workspace") return;
    void loadProjects();
    api
      .getMeta()
      .then(setMeta)
      .catch(() => {
        /* 元信息缺失不阻塞主流程 */
      });
  }, [loadProjects, route.page]);

  useEffect(() => {
    refreshRef.current = () => {
      if (activeTaskId) void refreshTask(activeTaskId);
    };
  }, [activeTaskId, refreshTask]);

  // ── SSE：只做"有新事件"通知，权威数据仍靠 REST 查询 ──────
  useEffect(() => {
    if (!activeTaskId || route.page !== "workspace") return;
    const controller = new AbortController();
    let timer: number | null = null;
    let cursor = 0;
    let stopped = false;
    const refreshSoon = () => {
      if (timer !== null) return;
      timer = window.setTimeout(() => {
        timer = null;
        refreshRef.current();
      }, 300);
    };
    const wait = () => new Promise<void>((resolve) => window.setTimeout(resolve, 1200));
    void (async () => {
      while (!stopped) {
        try {
          await api.streamTaskEvents(activeTaskId, cursor, controller.signal, (seq) => {
            cursor = seq;
            refreshSoon();
          });
          if (!stopped) await wait();
        } catch {
          if (!stopped) await wait();
        }
      }
    })();
    return () => {
      stopped = true;
      controller.abort();
      if (timer !== null) window.clearTimeout(timer);
    };
  }, [activeTaskId, route.page]);

  // ── 选择 ────────────────────────────────────────────────
  const selectProject = useCallback(async (project: Project) => {
    setActiveProject(project);
    setActiveTaskId(null);
    setDetail(null);
    setMessages([]);
    setEvents([]);
    setArtifacts([]);
    setView("tasks");
    try {
      setTasks(await api.listTasks(project.id));
    } catch (err) {
      setError(errorMessage(err));
    }
  }, []);

  const selectTask = useCallback(
    async (task: Task) => {
      setActiveTaskId(task.id);
      setView("task");
      await refreshTask(task.id);
    },
    [refreshTask],
  );

  // ── 创建 ────────────────────────────────────────────────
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
      try {
        const task = await api.createTask(activeProject.id, title, goal);
        setTasks(await api.listTasks(activeProject.id));
        await selectTask(task);
      } catch (err) {
        setError(errorMessage(err));
        throw err;
      }
    },
    [activeProject, selectTask],
  );

  // ── 消息与每日确认 ──────────────────────────────────────
  const handleSend = useCallback(
    async (content: string): Promise<boolean> => {
      if (!activeTaskId) return false;
      try {
        await api.sendMessage(activeTaskId, content);
        await refreshTask(activeTaskId);
        return true;
      } catch (err) {
        if (err instanceof DailyAckRequired) {
          // 不发送：等服务端确认。取消时调用方丢弃草稿。
          setPendingAck({
            authorizationId: err.authorizationId,
            prompt: err.prompt,
            day: err.day,
            content,
          });
          return false;
        }
        throw err;
      }
    },
    [activeTaskId, refreshTask],
  );

  /**
   * 请模型回一句。
   *
   * 与 handleSend 分开，是因为它们失败后的语义完全不同：发消息失败要保住草稿、
   * 可能还要走每日确认；回复失败只是"这条没有回应"，消息本身早就在库里了。
   * 合成一个函数的话，回复超时会表现成"消息没发出去"，用户会再发一遍。
   */
  const handleReply = useCallback(async () => {
    if (!activeTaskId) return;
    await api.requestTaskReply(activeTaskId);
    await refreshTask(activeTaskId);
  }, [activeTaskId, refreshTask]);

  const confirmAck = useCallback(async () => {
    if (!pendingAck || !activeTaskId) return;
    setBusy(true);
    try {
      await api.sendMessage(activeTaskId, pendingAck.content, pendingAck.authorizationId);
      setPendingAck(null);
      await refreshTask(activeTaskId);
      // 确认后再补一句回复：这条消息和平时发的一样，也该有人接话。
      // 回复失败不算确认失败——消息已经发出去了，所以只提示、不回滚。
      try {
        await api.requestTaskReply(activeTaskId);
        await refreshTask(activeTaskId);
      } catch (err) {
        setError(errorMessage(err));
      }
    } catch (err) {
      setError(errorMessage(err));
    } finally {
      setBusy(false);
    }
  }, [pendingAck, activeTaskId, refreshTask]);

  // ── 提案与授权 ──────────────────────────────────────────
  const handleConfirmProposal = useCallback(
    async (proposalId: string) => {
      setBusy(true);
      try {
        await api.confirmProposal(proposalId);
        if (activeTaskId) await refreshTask(activeTaskId);
      } catch (err) {
        setError(errorMessage(err));
      } finally {
        setBusy(false);
      }
    },
    [activeTaskId, refreshTask],
  );

  const handleConsent = useCallback(
    async (proposalId: string) => {
      setBusy(true);
      try {
        const result = await api.grantDefaultConsent(proposalId);
        if (result.excluded_high_risk.length > 0) {
          setError(
            `默认同意已生效，但以下高风险能力未被覆盖，仍需单独确认：${result.excluded_high_risk.join("、")}`,
          );
        }
        if (activeTaskId) await refreshTask(activeTaskId);
      } catch (err) {
        setError(errorMessage(err));
      } finally {
        setBusy(false);
      }
    },
    [activeTaskId, refreshTask],
  );

  const handleNewProposal = useCallback(
    async (input: ProposalInput) => {
      if (!activeTaskId) return;
      setBusy(true);
      try {
        await api.createProposal(activeTaskId, input);
        await refreshTask(activeTaskId);
      } catch (err) {
        setError(errorMessage(err));
        throw err;
      } finally {
        setBusy(false);
      }
    },
    [activeTaskId, refreshTask],
  );

  /**
   * 让模型起草提案。
   *
   * 两件刻意不做的事：
   * - 不 setError：草稿失败时用户正在填的表单必须留着，错误由工作台贴在
   *   提案表单旁边显示（proposalError），弹到页面顶部会让人以为整页废了。
   * - 不 setBusy：起草最长 180 秒，置全局 busy 会把讨论、产物、提案编辑
   *   一起冻住。进行中状态由工作台自己的 drafting 管，只禁用那一个按钮。
   */
  const handleDraftProposal = useCallback(async (): Promise<ProposalDraftResult> => {
    if (!activeTaskId) throw new Error("请先选择一个任务");
    return api.draftProposal(activeTaskId);
  }, [activeTaskId]);

  const handleAccept = useCallback(async () => {
    if (!activeTaskId) return;
    setBusy(true);
    try {
      await api.acceptTask(activeTaskId);
      await refreshTask(activeTaskId);
    } catch (err) {
      setError(errorMessage(err));
    } finally {
      setBusy(false);
    }
  }, [activeTaskId, refreshTask]);

  const handleCancelJob = useCallback(
    async (jobId: string) => {
      if (!activeTaskId) return;
      setBusy(true);
      try {
        await api.cancelJob(activeTaskId, jobId);
        await refreshTask(activeTaskId);
      } catch (err) {
        setError(errorMessage(err));
      } finally {
        setBusy(false);
      }
    },
    [activeTaskId, refreshTask],
  );

  // ── 产物 ────────────────────────────────────────────────
  const handleUpload = useCallback(
    async (files: File[]) => {
      if (!activeTaskId || !activeProject) return;
      try {
        // 顺序上传：2 核小机的带宽与磁盘经不起并发写；
        // 首个失败即停，但已成功的那些保留（刷新后能看到真实结果）。
        for (const file of files) {
          await api.uploadArtifact(activeProject.id, activeTaskId, file);
        }
      } finally {
        await refreshTask(activeTaskId);
      }
    },
    [activeProject, activeTaskId, refreshTask],
  );

  // ── 派生 ────────────────────────────────────────────────
  const capabilityMeta: Record<string, CapabilityMeta> = meta?.capabilities.capabilities ?? {};
  const lowRisk = new Set(meta?.capabilities.low_risk ?? []);
  const highRisk = new Set(meta?.capabilities.high_risk ?? []);

  return (
    <div className="app">
      {route.page === "workspace" && <header className="topbar">
        <a className="brand brand-home" href="#/home" aria-label="Aevora 首页">Aevora</a>
        <nav className="area-nav" aria-label="区域">
          <button onClick={() => navigate("/home")}>首页</button>
          <button className={area === "daily" ? "active" : ""} onClick={() => navigate("/daily")}>日常区</button>
          <button className={area === "workspace" ? "active" : ""} onClick={() => navigate("/workspace")}>工作区</button>
        </nav>
        <span className="spacer" />
        {area === "workspace" && meta && (
          <>
            <span className="muted small">
              执行器 {meta.executors.registered.join(" / ")} · 时区 {meta.owner.timezone}
            </span>
            <button
              type="button"
              className="btn tiny"
              onClick={() => setShowDrafterSettings(true)}
              title="配置提案起草用的模型"
            >
              模型配置
            </button>
          </>
        )}
      </header>}

      {route.page === "home" ? <WelcomePage /> : route.page === "starcore" ? <Starcore /> : route.page === "daily-home" ? <DailyPersonaHome
        onOpenPersona={(personaId) => navigate(`/daily/${encodeURIComponent(personaId)}`)}
      /> : route.page === "daily-album" ? <DailyHomeAlbum
        onOpenMessage={(personaId, conversationId, messageId) => navigate(`/daily/${encodeURIComponent(personaId)}?${new URLSearchParams({ conversation: conversationId, message: messageId })}`)}
      /> : route.page === "daily-persona" ? <DailyArea
        key={`${route.personaId}:${route.conversationId ?? ""}:${route.messageId ?? ""}:${route.panel??""}:${route.item??""}:${route.settings??""}`}
        personaId={route.personaId}
        initialConversationId={route.conversationId}
        initialMessageId={route.messageId}
        initialPanel={route.panel} initialMemoryKind={route.memoryKind} initialMemoryId={route.item} initialSettings={route.settings}
        onBack={() => navigate("/daily")}
        onError={setError}
      /> : <div className={`cols view-${view}`}>
        <ProjectColumn
          projects={projects}
          activeId={activeProject?.id ?? null}
          onSelect={(project) => void selectProject(project)}
          onCreate={handleCreateProject}
        />

        {activeProject ? (
          <TaskColumn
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
          <TaskWorkbench
            detail={detail}
            messages={messages}
            events={events}
            artifacts={artifacts}
            maxUploadBytes={meta?.artifacts?.max_upload_bytes ?? 25 * 1024 * 1024}
            capabilityMeta={capabilityMeta}
            lowRisk={lowRisk}
            highRisk={highRisk}
            busy={busy}
            onSend={handleSend}
            onReply={handleReply}
            onConfirm={handleConfirmProposal}
            onConsent={handleConsent}
            onNewProposal={handleNewProposal}
            onDraftProposal={handleDraftProposal}
            onAccept={handleAccept}
            onCancelJob={handleCancelJob}
            onUpload={handleUpload}
            onBack={() => setView("tasks")}
          />
        ) : (
          <main className="col col-workbench placeholder">
            <p className="empty">
              选择一个任务开始。讨论阶段只能对话与提交提案；确认提案之后才会有作业。
            </p>
            {meta && (
              <ul className="boundaries">
                {meta.release_1_boundaries.map((line) => (
                  <li key={line}>{line}</li>
                ))}
              </ul>
            )}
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

      {route.page === "workspace" && showDrafterSettings && (
        <DrafterSettings onClose={() => setShowDrafterSettings(false)} />
      )}

      {route.page === "workspace" && pendingAck && (
        <DailyAckDialog
          prompt={pendingAck.prompt}
          preview={pendingAck.content}
          day={pendingAck.day}
          busy={busy}
          onConfirm={() => void confirmAck()}
          onCancel={() => setPendingAck(null)}
        />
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
