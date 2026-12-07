// Copyright 2026 Tauric Research
// SPDX-License-Identifier: Apache-2.0

import { For, Show, batch, createEffect, createMemo, createSignal, onCleanup, onMount } from "solid-js";
import { AuthGate } from "./components/AuthGate.tsx";
import { FeedbackLayer } from "./components/FeedbackLayer.tsx";
import { SpinnerIcon } from "./components/Icons.tsx";
import { InviteAcceptView } from "./components/InviteAcceptView.tsx";
import { LanguageSwitcher } from "./components/LanguageSwitcher.tsx";
import { LegalView } from "./components/LegalView.tsx";
import { LoadingSkeleton } from "./components/RunProgress.tsx";
import { NewResearchView, SessionView } from "./components/SessionView.tsx";
import { SettingsView } from "./components/SettingsView.tsx";
import { SourcesRail } from "./components/SourcesRail.tsx";
import { validateFilesForUpload } from "./lib/attachments.ts";
import { pushToast, requestConfirm } from "./lib/feedback.ts";
import {
  ApiError,
  answerRun,
  cancelRun,
  createRun,
  createSession,
  deleteAttachment,
  deleteSession,
  downloadReportMarkdown,
  getAuthConfig,
  getMe,
  getReport,
  getRun,
  getRunSources,
  getSession,
  listIdeas,
  listSessions,
  listWorkspaces,
  logout,
  makeRequestKey,
  renameSession,
  retryRun,
  streamRunEvents,
  uploadAttachment,
} from "./lib/api.ts";
import {
  errorLabel,
  formatNumber,
  locale,
  roleLabel,
  statusLabel,
  syncDocumentLocale,
  t,
  type UiError,
} from "./lib/i18n.ts";
import type { MessageKey } from "./lib/messages.ts";
import { type AppRoute, navigateTo, parseRoute } from "./lib/router.ts";
import { createSessionListLoader, type SessionListScope } from "./lib/session-list.ts";
import type {
  AttachmentRef,
  AuthConfig,
  AuthResponse,
  ClarificationAnswer,
  ConnectionState,
  HostedEventFrame,
  IdeaLibrary,
  IdeaSummary,
  LatestRunRef,
  PlanItemData,
  ReportPayload,
  RunRecord,
  RunSourcesResponse,
  SessionMeta,
  SessionSummary,
  User,
  Workspace,
} from "./lib/types.ts";

export function App() {
  const [route, setRoute] = createSignal<AppRoute>(parseRoute(window.location.pathname));
  const [authConfig, setAuthConfig] = createSignal<AuthConfig>({
    firebase: null,
    dev_auth_enabled: false,
  });
  const [user, setUser] = createSignal<User | null>(null);
  const [councilAvailable, setCouncilAvailable] = createSignal(false);
  const [council, setCouncil] = createSignal(false);
  const [booting, setBooting] = createSignal(true);
  const [pendingInviteToken, setPendingInviteToken] = createSignal<string | null>(null);

  const [workspaces, setWorkspaces] = createSignal<Workspace[]>([]);
  const [sessions, setSessions] = createSignal<SessionSummary[]>([]);
  const [activeSession, setActiveSession] = createSignal<SessionMeta | null>(null);
  const [sessionRuns, setSessionRuns] = createSignal<RunRecord[]>([]);
  const [reportsByRunId, setReportsByRunId] = createSignal<Record<string, ReportPayload>>({});
  const [trail, setTrail] = createSignal<Pick<RunSourcesResponse, "sources" | "publications">>({ sources: [], publications: [] });
  const [events, setEvents] = createSignal<HostedEventFrame[]>([]);
  const [livePhaseByRun, setLivePhaseByRun] = createSignal<Record<string, string>>({});
  const [livePlanByRun, setLivePlanByRun] = createSignal<Record<string, PlanItemData[]>>({});
  const [selectedSourceIndex, setSelectedSourceIndex] = createSignal<number | null>(null);
  const [railTab, setRailTab] = createSignal<"sources" | "activity">("sources");
  const [connectionState, setConnectionState] = createSignal<ConnectionState>("idle");
  const [mobileNavOpen, setMobileNavOpen] = createSignal(false);

  const [newDraft, setNewDraft] = createSignal("");
  const [newMode, setNewMode] = createSignal("auto");
  const [followDraft, setFollowDraft] = createSignal("");
  const [followMode, setFollowMode] = createSignal("auto");
  const [ideas, setIdeas] = createSignal<IdeaSummary[]>([]);
  const [ideasLoading, setIdeasLoading] = createSignal(false);
  const [ideasFailed, setIdeasFailed] = createSignal(false);
  const [ideaId, setIdeaId] = createSignal<string | null>(null);
  const [newAttachments, setNewAttachments] = createSignal<AttachmentRef[]>([]);
  const [followAttachments, setFollowAttachments] = createSignal<AttachmentRef[]>([]);
  const [uploadingTarget, setUploadingTarget] = createSignal<"new" | "follow" | null>(null);
  const [uploadingFiles, setUploadingFiles] = createSignal<string[]>([]);
  const [deletingSessionId, setDeletingSessionId] = createSignal<string | null>(null);
  const [submitting, setSubmitting] = createSignal(false);
  const [actionBusyRunId, setActionBusyRunId] = createSignal<string | null>(null);
  const [bannerError, setBannerError] = createSignal<UiError | null>(null);
  const [composerError, setComposerError] = createSignal<UiError | null>(null);

  createEffect(() => {
    const loc = locale();
    syncDocumentLocale(loc);
    const r = route();
    let page: string | null = null;
    if (r.kind === "legal") {
      page = t(`legal.${r.page}`);
    } else if (!booting() && !user()) {
      page = t("title.signIn");
    } else if (r.kind === "settings") {
      page = t("title.settings");
    } else if (r.kind === "invite") {
      page = t("title.invite");
    } else if (r.kind === "session") {
      const title = activeSession()?.title?.trim();
      if (title) page = title;
    }
    document.title = page ? t("title.page", { page }) : t("document.title");
  });

  let streamAbort: AbortController | null = null;
  let ideaLoadGen = 0;
  let sessionLoadGen = 0;
  let sourcesLoadGen = 0;
  let clarificationLoadGen = 0;
  let loadedSessionsScope: SessionListScope | null = null;
  let pendingSubmission: { input: string; key: string } | undefined;
  let pendingFollowUp: { input: string; key: string } | undefined;
  let pendingRetry: { input: string; key: string } | undefined;
  const removingAttachmentIds = new Set<string>();

  function abortStream() {
    clarificationLoadGen += 1;
    if (streamAbort) {
      streamAbort.abort();
      streamAbort = null;
    }
    setConnectionState("idle");
  }

  function resetSessionState() {
    abortStream();
    sourcesLoadGen += 1;
    setActiveSession(null);
    setSessionRuns([]);
    setReportsByRunId({});
    setTrail({ sources: [], publications: [] });
    setEvents([]);
    setLivePhaseByRun({});
    setLivePlanByRun({});
    setSelectedSourceIndex(null);
    setFollowDraft("");
    setFollowAttachments([]);
  }

  function clearWorkspaceState() {
    resetSessionState();
    loadedSessionsScope = null;
    sessionList.reset();
    setNewDraft("");
    setNewAttachments([]);
    setUploadingTarget(null);
    setDeletingSessionId(null);
    setComposerError(null);
    setBannerError(null);
  }

  function markUnauthorized() {
    abortStream();
    setUser(null);
  }

  async function loadIdeas(workspaceId: string) {
    const gen = ++ideaLoadGen;
    setIdeasLoading(true);
    setIdeasFailed(false);
    try {
      const items = await listIdeas(workspaceId);
      if (gen === ideaLoadGen) setIdeas(items);
    } catch (err) {
      if (gen !== ideaLoadGen) return;
      if (err instanceof ApiError && err.status === 401) {
        markUnauthorized();
      } else {
        setIdeasFailed(true);
      }
    } finally {
      if (gen === ideaLoadGen) setIdeasLoading(false);
    }
  }

  function reloadIdeas() {
    const wid = currentWorkspaceId();
    if (user() && wid) void loadIdeas(wid);
  }

  const ideaLibrary = createMemo<IdeaLibrary>(() => ({
    items: ideas(),
    loading: ideasLoading(),
    failed: ideasFailed(),
    reload: reloadIdeas,
  }));

  function reportActionError(err: unknown, fallback: MessageKey, toComposer = false) {
    if (err instanceof ApiError && err.status === 401) {
      markUnauthorized();
      return;
    }
    const msg = err instanceof ApiError ? err : fallback;
    if (toComposer) {
      setComposerError(msg);
    } else {
      setBannerError(msg);
    }
  }

  function applyRoute(next: AppRoute, replace = false) {
    navigateTo(next, replace);
    setRoute(next);
    setMobileNavOpen(false);
  }

  const currentWorkspaceId = createMemo(() => {
    const r = route();
    if (r.kind === "workspace" || r.kind === "session" || r.kind === "settings") {
      return r.workspaceId;
    }
    return workspaces()[0]?.id ?? null;
  });

  const currentWorkspace = createMemo(
    () => workspaces().find((w) => w.id === currentWorkspaceId()) ?? null,
  );

  const sidebarUserId = createMemo(() => user()?.id);
  const sidebarWorkspaceId = createMemo(() =>
    route().kind === "invite" ? null : currentWorkspaceId(),
  );
  const sidebarScope = createMemo<SessionListScope | null>(() => {
    const userId = sidebarUserId();
    const workspaceId = sidebarWorkspaceId();
    return userId && workspaceId ? { userId, workspaceId } : null;
  });
  const sessionList = createSessionListLoader(
    sidebarScope,
    listSessions,
    setSessions,
    (error, reason) => {
      if (reason === "load") loadedSessionsScope = null;
      if (reason !== "poll" || (error instanceof ApiError && error.status === 401)) {
        void handleUnauthorizedOrAccessLost(error);
      }
    },
  );

  createEffect(() => {
    ideaLoadGen += 1;
    setIdeas([]);
    setIdeasLoading(false);
    setIdeasFailed(false);
    reloadIdeas();
  });

  async function handleUnauthorizedOrAccessLost(err: unknown) {
    if (err instanceof ApiError && err.status === 401) {
      markUnauthorized();
      return;
    }
    if (err instanceof ApiError && err.status === 404) {
      clearWorkspaceState();
      setBannerError("app.accessLost");
      const list = await listWorkspaces().catch(() => []);
      setWorkspaces(list);
      if (list.length > 0) {
        applyRoute({ kind: "workspace", workspaceId: list[0].id }, true);
      } else {
        applyRoute({ kind: "home" }, true);
      }
      return;
    }
    setBannerError(err instanceof ApiError ? err : "app.requestFailed");
  }

  async function refreshWorkspacesAndLand(preferredWorkspaceId?: string) {
    const list = await listWorkspaces();
    batch(() => {
      setWorkspaces(list);
      const pending = pendingInviteToken();
      if (pending) {
        setPendingInviteToken(null);
        applyRoute({ kind: "invite", token: pending }, true);
        return;
      }
      if (preferredWorkspaceId && list.some((w) => w.id === preferredWorkspaceId)) {
        applyRoute({ kind: "workspace", workspaceId: preferredWorkspaceId }, true);
        return;
      }
      const r = route();
      if ((r.kind === "invite" || r.kind === "legal") && !preferredWorkspaceId) {
        return;
      }
      if (
        (r.kind === "workspace" || r.kind === "session" || r.kind === "settings") &&
        list.some((w) => w.id === r.workspaceId)
      ) {
        return;
      }
      if (list.length > 0) {
        applyRoute({ kind: "workspace", workspaceId: list[0].id }, true);
      } else {
        applyRoute({ kind: "home" }, true);
      }
    });
  }

  async function loadMissingReports(
    workspaceId: string,
    runs: RunRecord[],
    isStale: () => boolean,
  ) {
    const existing = reportsByRunId();
    const missing = runs.filter((r) => r.status === "completed" && !existing[r.id]);
    if (missing.length === 0) {
      return;
    }
    const results = await Promise.allSettled(
      missing.map(async (r) => [r.id, await getReport(workspaceId, r.id)] as const),
    );
    if (isStale()) {
      return;
    }
    const loaded: Record<string, ReportPayload> = {};
    for (const outcome of results) {
      if (outcome.status === "fulfilled") {
        loaded[outcome.value[0]] = outcome.value[1];
      } else {
        const err = outcome.reason;
        if (err instanceof ApiError && err.status === 401) {
          markUnauthorized();
          return;
        }
        setBannerError(err instanceof ApiError ? err : "app.loadReportFailed");
      }
    }
    if (Object.keys(loaded).length > 0) {
      setReportsByRunId((prev) => ({ ...prev, ...loaded }));
    }
  }

  function syncSidebarLatestRun(scope: SessionListScope | null, sessionId: string, run: LatestRunRef) {
    sessionList.update(scope, (prev) =>
      prev.map((s) =>
        s.id === sessionId
          ? {
              ...s,
              latest_run: {
                id: run.id,
                status: run.status,
                session_seq: run.session_seq,
              },
            }
          : s,
      ),
    );
  }

  async function hydrateSession(workspaceId: string, sessionId: string) {
    const gen = ++sessionLoadGen;
    resetSessionState();
    setComposerError(null);
    setBannerError(null);

    try {
      const detail = await getSession(workspaceId, sessionId);
      if (gen !== sessionLoadGen) {
        return;
      }
      setActiveSession(detail.session);
      setSessionRuns(detail.runs);
      void loadMissingReports(workspaceId, detail.runs, () => gen !== sessionLoadGen);
      const latest = detail.runs[detail.runs.length - 1];
      if (latest) {
        const active = latest.status === "queued" || latest.status === "running";
        startRunStream(workspaceId, sessionId, latest.id, latest.cursor, !active);
        const srcGen = ++sourcesLoadGen;
        const srcData = await getRunSources(workspaceId, latest.id).catch(() => null);
        if (gen === sessionLoadGen && srcGen === sourcesLoadGen && srcData) {
          setTrail({ sources: srcData.sources, publications: srcData.publications ?? [] });
        }
      }
    } catch (err) {
      if (gen !== sessionLoadGen) {
        return;
      }
      await handleUnauthorizedOrAccessLost(err);
    }
  }

  async function refreshClarification(workspaceId: string, runId: string) {
    const gen = ++clarificationLoadGen;
    try {
      const snapshot = await getRun(workspaceId, runId);
      if (gen !== clarificationLoadGen) return;
      setSessionRuns((prev) =>
        prev.map((run) => {
          if (run.id !== runId || run.cancel_requested_at || !["queued", "running"].includes(run.status)) {
            return run;
          }
          if (
            run.pending_clarification?.request_id === snapshot.pending_clarification?.request_id &&
            run.waiting_for_answer === snapshot.waiting_for_answer
          ) {
            return run;
          }
          return {
            ...run,
            waiting_for_answer: snapshot.waiting_for_answer,
            pending_clarification: snapshot.pending_clarification,
          };
        }),
      );
    } catch (err) {
      if (gen === clarificationLoadGen) await handleUnauthorizedOrAccessLost(err);
    }
  }

  function startRunStream(
    workspaceId: string,
    sessionId: string,
    runId: string,
    snapshotCursor = 0,
    replayOnly = false,
  ) {
    abortStream();
    const ac = new AbortController();
    streamAbort = ac;
    const scope = sidebarScope();

    void streamRunEvents({
      workspaceId,
      runId,
      replayOnly,
      signal: ac.signal,
      onConnectionState: (state) => {
        if (!ac.signal.aborted) {
          const wasReconnecting = connectionState() === "reconnecting";
          setConnectionState(state === "closed" ? "idle" : state);
          if (state === "live" && wasReconnecting && !replayOnly) {
            void refreshClarification(workspaceId, runId);
          }
        }
      },
      onEvent: (frame) => {
        if (
          ac.signal.aborted ||
          (frame.kind === "clarification_changed" && frame.seq <= snapshotCursor)
        ) {
          return;
        }
        setEvents((prev) => [...prev, frame]);
        if (replayOnly) {
          return;
        }
        if (frame.kind === "phase") {
          const label = String(frame.data.label || "");
          setLivePhaseByRun((prev) => ({ ...prev, [runId]: label }));
          if (label && label !== "queued") {
            setSessionRuns((prev) =>
              prev.map((r) => (r.id === runId && r.status === "queued" ? { ...r, status: "running" } : r)),
            );
            const latest = sessions().find((s) => s.id === sessionId)?.latest_run;
            if (latest?.id === runId && latest.status === "queued") {
              syncSidebarLatestRun(scope, sessionId, { ...latest, status: "running" });
            }
          }
        } else if (frame.kind === "plan" && Array.isArray(frame.data.items)) {
          setLivePlanByRun((prev) => ({
            ...prev,
            [runId]: frame.data.items as PlanItemData[],
          }));
        } else if (frame.kind === "clarification_changed") {
          void refreshClarification(workspaceId, runId);
        } else if (frame.kind === "source") {
          const srcGen = ++sourcesLoadGen;
          void getRunSources(workspaceId, runId)
            .then((srcData) => {
              if (!ac.signal.aborted && srcGen === sourcesLoadGen) {
                setTrail({ sources: srcData.sources, publications: srcData.publications ?? [] });
              }
            })
            .catch(() => {});
        } else if (frame.kind === "done") {
          clarificationLoadGen += 1;
          clearClarification(runId);
          void sessionList.refresh(scope, "completed");
          void (async () => {
            try {
              const [detail, srcData] = await Promise.all([
                getSession(workspaceId, sessionId),
                getRunSources(workspaceId, runId).catch(() => null),
              ]);
              if (ac.signal.aborted) {
                return;
              }
              setActiveSession(detail.session);
              setSessionRuns(detail.runs);
              if (srcData) {
                sourcesLoadGen += 1;
                setTrail({ sources: srcData.sources, publications: srcData.publications ?? [] });
              }
              await loadMissingReports(workspaceId, detail.runs, () => ac.signal.aborted);
              const finished = detail.runs.find((r) => r.id === runId);
              if (finished?.status === "completed") {
                pushToast(t("toast.runFinished"), "success");
              } else if (finished?.status === "failed") {
                pushToast(t("toast.runFailed"), "error");
              }
            } catch (err) {
              if (!ac.signal.aborted) {
                await handleUnauthorizedOrAccessLost(err);
              }
            }
          })();
        }
      },
      onFatalError: (err) => {
        if (ac.signal.aborted) {
          return;
        }
        if (err.code === "cursor_expired") {
          void hydrateSession(workspaceId, sessionId);
          return;
        }
        void handleUnauthorizedOrAccessLost(err);
      },
    });
  }

  onMount(() => {
    const initial = parseRoute(window.location.pathname);
    if (initial.kind === "invite") {
      setPendingInviteToken(initial.token);
    }
    const onPop = () => {
      const next = parseRoute(window.location.pathname);
      if (!user() && next.kind === "invite") {
        setPendingInviteToken(next.token);
      }
      setRoute(next);
    };
    window.addEventListener("popstate", onPop);
    onCleanup(() => {
      window.removeEventListener("popstate", onPop);
      abortStream();
      sessionList.reset();
    });

    void (async () => {
      try {
        const cfg = await getAuthConfig().catch(() => ({
          firebase: null,
          dev_auth_enabled: false,
        }));
        setAuthConfig(cfg);
        const me = await getMe();
        setUser(me.user);
        setCouncilAvailable(!!me.council_available);
        try {
          await refreshWorkspacesAndLand();
        } catch (err) {
          reportActionError(err, "app.loadWorkspacesFailed");
        }
      } catch (err) {
        setUser(null);
        if (!(err instanceof ApiError && err.status === 401)) {
          setBannerError(err instanceof ApiError ? err : "app.connectionFailed");
        }
      } finally {
        setBooting(false);
      }
    })();
  });

  createEffect(() => {
    const scope = sidebarScope();
    const r = route();
    setIdeaId(null);
    if (loadedSessionsScope !== scope) {
      loadedSessionsScope = scope;
      sessionList.reset();
      if (scope) void sessionList.refresh(scope, "load");
    }
    if (!scope) return;

    if (r.kind === "session") {
      void hydrateSession(r.workspaceId, r.sessionId);
    } else {
      sessionLoadGen += 1;
      resetSessionState();
    }
  });

  // The sidebar renders the listSessions snapshot. Runs advance on the server with
  // no stream on this page, so poll while any listed run is still queued or running.
  const anyRunActive = createMemo(() =>
    sessions().some(
      (s) => s.latest_run?.status === "queued" || s.latest_run?.status === "running",
    ),
  );

  createEffect(() => {
    const scope = sidebarScope();
    if (!scope || !anyRunActive()) return;
    const timer = window.setInterval(() => {
      void sessionList.refresh(scope, "poll");
    }, 4000);
    onCleanup(() => window.clearInterval(timer));
  });

  async function onAuthenticated(auth: AuthResponse) {
    setUser(auth.user);
    if (auth.council_available !== undefined) {
      setCouncilAvailable(!!auth.council_available);
    } else {
      const me = await getMe().catch(() => null);
      setCouncilAvailable(!!me?.council_available);
    }
    await refreshWorkspacesAndLand();
  }

  async function onSignOut() {
    abortStream();
    sessionList.reset();
    await logout().catch(() => {});
    clearWorkspaceState();
    setUser(null);
    setWorkspaces([]);
    pendingSubmission = undefined;
    applyRoute({ kind: "home" }, true);
  }

  function onSwitchWorkspace(nextWid: string) {
    if (!nextWid || nextWid === currentWorkspaceId()) {
      return;
    }
    clearWorkspaceState();
    applyRoute({ kind: "workspace", workspaceId: nextWid });
  }

  async function onUploadFiles(files: File[], target: "new" | "follow") {
    const w = currentWorkspace();
    const s = target === "follow" ? activeSession() : null;
    if (!w || !files.length || uploadingTarget()) {
      return;
    }
    if (target === "follow" && !s) {
      return;
    }
    const existing = target === "new" ? newAttachments() : followAttachments();
    const checked = validateFilesForUpload(files, existing.length);
    if (checked.error) {
      if (checked.error.code === "limit") {
        setComposerError("app.attachmentLimit");
      } else if (checked.error.code === "empty") {
        setComposerError(new Error(t("app.attachmentEmpty", { filename: checked.error.filename })));
      } else if (checked.error.code === "unsupported") {
        setComposerError(
          new Error(t("app.attachmentUnsupported", { filename: checked.error.filename })),
        );
      } else {
        setComposerError(
          new Error(
            t("app.attachmentTooLarge", {
              filename: checked.error.filename,
              max: checked.error.maxLabel,
            }),
          ),
        );
      }
      return;
    }
    setUploadingTarget(target);
    setUploadingFiles(checked.valid.map((f) => f.name));
    setComposerError(null);
    const appendUploaded = (item: AttachmentRef) => {
      if (
        currentWorkspaceId() === w.id &&
        (target === "new" || activeSession()?.id === s?.id)
      ) {
        if (target === "new") {
          setNewAttachments((prev) => [...prev, item]);
        } else {
          setFollowAttachments((prev) => [...prev, item]);
        }
      }
    };
    try {
      for (const file of checked.valid) {
        const ref = await uploadAttachment(w.id, file, s?.id);
        appendUploaded(ref);
        setUploadingFiles((prev) => {
          const idx = prev.indexOf(file.name);
          return idx >= 0 ? [...prev.slice(0, idx), ...prev.slice(idx + 1)] : prev;
        });
      }
    } catch (err) {
      reportActionError(err, "app.attachFailed", true);
    } finally {
      setUploadingTarget(null);
      setUploadingFiles([]);
    }
  }

  async function onRemoveAttachment(attachmentId: string, target: "new" | "follow") {
    const w = currentWorkspace();
    if (!w || removingAttachmentIds.has(attachmentId)) {
      return;
    }
    removingAttachmentIds.add(attachmentId);
    setComposerError(null);
    try {
      await deleteAttachment(w.id, attachmentId);
      if (target === "new") {
        setNewAttachments((prev) => prev.filter((a) => a.id !== attachmentId));
      } else {
        setFollowAttachments((prev) => prev.filter((a) => a.id !== attachmentId));
      }
    } catch (err) {
      reportActionError(err, "app.removeAttachmentFailed", true);
    } finally {
      removingAttachmentIds.delete(attachmentId);
    }
  }

  async function onDeleteSession(sessionId: string, title: string) {
    const w = currentWorkspace();
    const scope = sidebarScope();
    if (!w || deletingSessionId()) {
      return;
    }
    const confirmed = await requestConfirm({
      title: t("feedback.confirmDeleteSession"),
      message: t("app.deleteSessionConfirm", { title }),
      confirmLabel: t("session.delete"),
      cancelLabel: t("feedback.cancel"),
      danger: true,
    });
    if (!confirmed) {
      return;
    }
    setDeletingSessionId(sessionId);
    setBannerError(null);
    try {
      await deleteSession(w.id, sessionId);
      if (sidebarScope() !== scope) return;
      sessionList.update(scope, (prev) => prev.filter((s) => s.id !== sessionId));
      const r = route();
      if (r.kind === "session" && r.sessionId === sessionId) {
        resetSessionState();
        applyRoute({ kind: "workspace", workspaceId: w.id }, true);
      }
    } catch (err) {
      if (err instanceof ApiError && (err.status === 401 || err.status === 404)) {
        await handleUnauthorizedOrAccessLost(err);
      } else {
        setBannerError(err instanceof ApiError ? err : "app.deleteSessionFailed");
      }
    } finally {
      setDeletingSessionId(null);
    }
  }

  async function onRenameSession(sessionId: string, title: string): Promise<boolean> {
    const w = currentWorkspace();
    const scope = sidebarScope();
    if (!w) {
      return false;
    }
    setBannerError(null);
    try {
      const updated = await renameSession(w.id, sessionId, title);
      if (sidebarScope() !== scope) return true;
      setActiveSession((prev) =>
        prev && prev.id === sessionId ? { ...prev, ...updated } : prev,
      );
      sessionList.update(scope, (prev) =>
        prev.map((s) => (s.id === sessionId ? { ...s, title: updated.title } : s)),
      );
      return true;
    } catch (err) {
      if (err instanceof ApiError && (err.status === 401 || err.status === 404)) {
        await handleUnauthorizedOrAccessLost(err);
      } else {
        setBannerError("session.renameFailed");
      }
      return false;
    }
  }

  function reportSubmissionError(err: unknown, fallback: MessageKey, wid: string, sid?: string) {
    if (err instanceof ApiError && err.code === "idea_unavailable") {
      if (wid === currentWorkspaceId() && activeSession()?.id === sid) {
        setIdeaId(null);
        setComposerError("ideas.unavailable");
        reloadIdeas();
      }
      return;
    }
    reportActionError(err, fallback, true);
  }

  async function onSubmitNewResearch() {
    const w = currentWorkspace();
    const scope = sidebarScope();
    const q = newDraft().trim();
    if (!w || submitting() || uploadingTarget()) {
      return;
    }
    if (!q) {
      setComposerError("app.researchQuestionRequired");
      return;
    }
    setSubmitting(true);
    setComposerError(null);
    const mode = newMode();
    const attachmentIds = newAttachments().map((a) => a.id);
    const selectedIdeaId = ideaId();
    const useCouncil = councilAvailable() && council();
    const input = JSON.stringify([w.id, q, mode, attachmentIds, selectedIdeaId, useCouncil]);
    if (pendingSubmission?.input !== input) {
      pendingSubmission = { input, key: makeRequestKey() };
    }
    try {
      const res = await createSession(w.id, {
        question: q,
        request_key: pendingSubmission.key,
        mode,
        attachment_ids: attachmentIds.length > 0 ? attachmentIds : undefined,
        idea_id: selectedIdeaId ?? undefined,
        council: useCouncil || undefined,
      });
      pendingSubmission = undefined;
      if (scope && sidebarScope() === scope) {
        loadedSessionsScope = scope;
        void sessionList.refresh(scope, "load");
        setNewDraft("");
        setNewAttachments([]);
        setIdeaId(null);
        applyRoute({ kind: "session", workspaceId: w.id, sessionId: res.session.id });
      }
    } catch (err) {
      reportSubmissionError(err, "app.submitResearchFailed", w.id);
    } finally {
      setSubmitting(false);
    }
  }

  async function onSubmitFollowUp() {
    const w = currentWorkspace();
    const s = activeSession();
    const scope = sidebarScope();
    const q = followDraft().trim();
    if (!w || !s || submitting() || uploadingTarget()) {
      return;
    }
    if (!q) {
      setComposerError("app.followUpRequired");
      return;
    }
    setSubmitting(true);
    setComposerError(null);
    const mode = followMode();
    const attachmentIds = followAttachments().map((a) => a.id);
    const selectedIdeaId = ideaId();
    const useCouncil = councilAvailable() && council();
    const input = JSON.stringify([w.id, s.id, q, mode, attachmentIds, selectedIdeaId, useCouncil]);
    if (pendingFollowUp?.input !== input) {
      pendingFollowUp = { input, key: makeRequestKey() };
    }
    try {
      const res = await createRun(w.id, s.id, {
        question: q,
        request_key: pendingFollowUp.key,
        mode,
        attachment_ids: attachmentIds.length > 0 ? attachmentIds : undefined,
        idea_id: selectedIdeaId ?? undefined,
        council: useCouncil || undefined,
      });
      pendingFollowUp = undefined;
      if (sidebarScope() !== scope || activeSession()?.id !== s.id) {
        return;
      }
      setFollowDraft("");
      setFollowAttachments([]);
      setIdeaId(null);
      setSessionRuns((prev) => {
        if (prev.some((r) => r.id === res.run.id)) {
          return prev;
        }
        return [...prev, res.run];
      });
      syncSidebarLatestRun(scope, s.id, res.run);
      setEvents([]);
      startRunStream(w.id, s.id, res.run.id);
    } catch (err) {
      reportSubmissionError(err, "app.followUpFailed", w.id, s.id);
    } finally {
      setSubmitting(false);
    }
  }

  async function onCancelRun(runId: string) {
    const w = currentWorkspace();
    const scope = sidebarScope();
    if (!w) {
      return;
    }
    setActionBusyRunId(runId);
    setComposerError(null);
    try {
      const updated = await cancelRun(w.id, runId);
      if (sidebarScope() !== scope) return;
      setSessionRuns((prev) => prev.map((r) => (r.id === runId ? updated : r)));
      syncSidebarLatestRun(scope, updated.session_id, updated);
    } catch (err) {
      reportActionError(err, "app.cancelFailed", true);
    } finally {
      setActionBusyRunId(null);
    }
  }

  function clearClarification(runId: string, requestId?: string) {
    setSessionRuns((prev) => prev.map((run) =>
      run.id === runId && run.waiting_for_answer &&
      (requestId === undefined || run.pending_clarification?.request_id === requestId)
        ? { ...run, waiting_for_answer: false, pending_clarification: null }
        : run,
    ));
  }

  async function onAnswerRun(runId: string, requestId: string, answers: ClarificationAnswer[]) {
    const workspaceId = currentWorkspaceId();
    const sessionId = activeSession()?.id;
    if (!workspaceId || !sessionId) return;
    try {
      await answerRun(workspaceId, runId, requestId, answers);
    } catch (err) {
      if (err instanceof ApiError && (err.status === 401 || err.status === 404)) {
        await handleUnauthorizedOrAccessLost(err);
        return;
      }
      if (!(err instanceof ApiError && err.code === "clarification_closed")) throw err;
    }
    if (workspaceId !== currentWorkspaceId() || sessionId !== activeSession()?.id) return;
    clearClarification(runId, requestId);
    void refreshClarification(workspaceId, runId);
  }

  async function onRetryRun(runId: string) {
    const w = currentWorkspace();
    const s = activeSession();
    const scope = sidebarScope();
    if (!w || !s || actionBusyRunId()) {
      return;
    }
    setActionBusyRunId(runId);
    setComposerError(null);
    const input = `${w.id}:${s.id}:${runId}`;
    if (pendingRetry?.input !== input) {
      pendingRetry = { input, key: makeRequestKey() };
    }
    try {
      const res = await retryRun(w.id, runId, pendingRetry.key);
      pendingRetry = undefined;
      if (sidebarScope() !== scope || activeSession()?.id !== s.id) {
        return;
      }
      setSessionRuns((prev) => {
        if (prev.some((r) => r.id === res.run.id)) {
          return prev;
        }
        return [...prev, res.run];
      });
      syncSidebarLatestRun(scope, s.id, res.run);
      setEvents([]);
      startRunStream(w.id, s.id, res.run.id);
    } catch (err) {
      reportActionError(err, "app.retryFailed", true);
    } finally {
      setActionBusyRunId(null);
    }
  }

  async function onDownloadMarkdown(runId: string) {
    const w = currentWorkspace();
    if (!w) {
      return;
    }
    try {
      await downloadReportMarkdown(w.id, runId);
    } catch (err) {
      reportActionError(err, "app.downloadFailed");
    }
  }

  function handleSelectCitation(index: number) {
    setSelectedSourceIndex(index);
    setRailTab("sources");
  }

  return (
    <>
      <FeedbackLayer />
      <Show
        when={route().kind !== "legal"}
      fallback={
        <LegalView
          page={(route() as { kind: "legal"; page: "privacy" | "terms" | "disclaimer" }).page}
          onSelectPage={(page) => applyRoute({ kind: "legal", page })}
          onBack={() => {
            const firstWorkspace = workspaces()[0];
            if (user() && firstWorkspace) {
              applyRoute({ kind: "workspace", workspaceId: firstWorkspace.id });
            } else {
              applyRoute({ kind: "home" });
            }
          }}
        />
      }
    >
      <Show
        when={!booting()}
        fallback={
          <main class="qua-center-shell">
            <LoadingSkeleton lines={3} label={t("app.loading")} />
          </main>
        }
      >
        <Show
          when={user()}
          fallback={
            <AuthGate
              authConfig={authConfig()}
              pendingInviteToken={pendingInviteToken()}
              onAuthenticated={onAuthenticated}
              onOpenLegal={(page) => applyRoute({ kind: "legal", page })}
            />
          }
        >
        {(u) => {
          const activeRoute = () => route();
          return (
            <Show
              when={activeRoute().kind !== "invite"}
              fallback={
                <InviteAcceptView
                  token={(activeRoute() as { kind: "invite"; token: string }).token}
                  onAccepted={async (wid) => {
                    clearWorkspaceState();
                    await refreshWorkspacesAndLand(wid);
                  }}
                  onGoHome={() => {
                    applyRoute({ kind: "home" }, true);
                    void refreshWorkspacesAndLand();
                  }}
                />
              }
            >
              <div class="qua-app">
                <header class="qua-bar">
                  <Show when={activeRoute().kind !== "settings"}>
                    <button
                      type="button"
                      class="qua-action qua-mobile-only"
                      aria-expanded={mobileNavOpen()}
                      aria-controls="research-sessions"
                      onClick={() => setMobileNavOpen((v) => !v)}
                    >
                      {t("app.sessions")}
                    </button>
                  </Show>
                  <button
                    type="button"
                    class="qua-brand"
                    onClick={() => {
                      const w = currentWorkspace();
                      if (w) {
                        applyRoute({ kind: "workspace", workspaceId: w.id });
                      }
                    }}
                  >
                    <span class="qua-mark" aria-hidden="true">
                      Q
                    </span>
                    Qua
                  </button>

                  <Show when={workspaces().length > 0}>
                    <label class="qua-workspace-picker">
                      <span>{t("app.workspace")}</span>
                      <select
                        class="qua-select"
                        aria-label={t("app.workspaceSelector")}
                        value={currentWorkspaceId() || ""}
                        onChange={(e) => onSwitchWorkspace(e.currentTarget.value)}
                      >
                        <For each={workspaces()}>
                          {(w) => (
                            <option value={w.id}>
                              {w.name} ({roleLabel(w.role)})
                            </option>
                          )}
                        </For>
                      </select>
                    </label>
                  </Show>

                  <div class="qua-bar-meta">
                    <Show when={connectionState() === "reconnecting"}>
                      <span class="qua-conn" role="status">
                        {t("app.reconnecting")}
                      </span>
                    </Show>
                    <span class="qua-user-label">{u().display_name}</span>
                    <LanguageSwitcher />
                    <button
                      type="button"
                      class="qua-action"
                      onClick={() => void onSignOut()}
                    >
                      {t("app.signOut")}
                    </button>
                  </div>
                </header>

                <Show when={connectionState() === "reconnecting"}>
                  <div class="qua-alert qua-alert-warning qua-top-banner" role="status">
                    <span class="qua-banner-text">
                      <SpinnerIcon />
                      <span>{t("app.reconnectingBanner")}</span>
                    </span>
                  </div>
                </Show>

                <Show when={bannerError()}>
                  <div class="qua-alert qua-alert-warning" role="alert">
                    {errorLabel(bannerError())}
                  </div>
                </Show>

                <Show
                  when={currentWorkspace()}
                  fallback={
                    <main class="qua-center-shell">
                      <section class="qua-card">
                        <h1>{t("app.noWorkspace")}</h1>
                        <p class="qua-muted">
                          {t("app.noWorkspaceHint")}
                        </p>
                      </section>
                    </main>
                  }
                >
                  {(ws) => (
                    <div
                      class={
                        activeRoute().kind === "settings"
                          ? "qua-layout qua-layout-settings"
                          : "qua-layout"
                      }
                    >
                      <Show when={activeRoute().kind !== "settings"}>
                        <nav
                          id="research-sessions"
                          class={`qua-sidebar${mobileNavOpen() ? "" : " qua-collapsed"}`}
                          aria-label={t("app.researchSessions")}
                        >
                          <button
                            type="button"
                            class="qua-action qua-primary"
                            onClick={() => applyRoute({ kind: "workspace", workspaceId: ws().id })}
                          >
                            {t("app.newResearch")}
                          </button>

                          <h2>{t("app.recentSessions")}</h2>
                          <div
                            class="qua-sessions"
                            role="region"
                            aria-label={t("app.recentSessions")}
                            tabindex="0"
                          >
                            <For each={sessions()}>
                              {(s) => {
                                const isActiveSession = () =>
                                  activeRoute().kind === "session" &&
                                  (activeRoute() as { sessionId: string }).sessionId === s.id;
                                const isRunning = () =>
                                  s.latest_run?.status === "queued" ||
                                  s.latest_run?.status === "running";
                                const canDelete = () =>
                                  (ws().role === "owner" || s.created_by === u().id) &&
                                  !isRunning();
                                return (
                                  <div
                                    class="qua-session-row"
                                    data-active={isActiveSession() ? "true" : undefined}
                                  >
                                    <button
                                      type="button"
                                      class="qua-session"
                                      aria-current={isActiveSession() ? "true" : undefined}
                                      onClick={() =>
                                        applyRoute({
                                          kind: "session",
                                          workspaceId: ws().id,
                                          sessionId: s.id,
                                        })
                                      }
                                    >
                                      <strong>{s.title}</strong>
                                      <small>
                                        {t("app.sessionSummary", {
                                          status: statusLabel(s.latest_run?.status ?? "ready"),
                                          version: formatNumber(s.context_version),
                                        })}
                                      </small>
                                    </button>
                                    <Show when={canDelete()}>
                                      <button
                                        type="button"
                                        class="qua-session-delete"
                                        aria-label={
                                          deletingSessionId() === s.id
                                            ? t("session.deleting")
                                            : t("app.deleteSessionNamed", { title: s.title })
                                        }
                                        title={t(deletingSessionId() === s.id ? "session.deleting" : "session.delete")}
                                        disabled={deletingSessionId() === s.id}
                                        onClick={() => void onDeleteSession(s.id, s.title)}
                                      >
                                        x
                                      </button>
                                    </Show>
                                  </div>
                                );
                              }}
                            </For>
                            <Show when={sessions().length === 0}>
                              <p class="qua-muted">{t("app.noSessions")}</p>
                            </Show>
                          </div>

                          <div class="qua-sidebar-foot">
                            <button
                              type="button"
                              class="qua-action"
                              onClick={() =>
                                applyRoute({ kind: "settings", workspaceId: ws().id })
                              }
                            >
                              {t("app.settings")}
                            </button>
                          </div>
                        </nav>
                      </Show>

                      <Show
                        when={activeRoute().kind !== "settings"}
                        fallback={
                          <SettingsView
                            workspace={ws()}
                            currentUserId={u().id}
                            ideaLibrary={ideaLibrary()}
                            onBack={() =>
                              applyRoute({ kind: "workspace", workspaceId: ws().id })
                            }
                            onSelfRevoked={async () => {
                              clearWorkspaceState();
                              await refreshWorkspacesAndLand();
                            }}
                            onUnauthorized={markUnauthorized}
                          />
                        }
                      >
                        <Show
                          when={activeRoute().kind === "session"}
                          fallback={
                            <NewResearchView
                              workspace={ws()}
                              draft={newDraft()}
                              onDraftChange={setNewDraft}
                              mode={newMode()}
                              onModeChange={setNewMode}
                              ideaLibrary={ideaLibrary()}
                              ideaId={ideaId()}
                              onIdeaChange={setIdeaId}
                              councilAvailable={councilAvailable()}
                              council={council()}
                              onCouncilChange={setCouncil}
                              attachments={newAttachments()}
                              uploadingFiles={uploadingTarget() === "new" ? uploadingFiles() : []}
                              uploadingAttachments={uploadingTarget() === "new"}
                              onUploadAttachments={(files) => void onUploadFiles(files, "new")}
                              onRemoveAttachment={(aid) => void onRemoveAttachment(aid, "new")}
                              submitting={submitting()}
                              errorMsg={errorLabel(composerError())}
                              onSubmit={() => void onSubmitNewResearch()}
                            />
                          }
                        >
                          <Show
                            when={activeSession()}
                            fallback={
                              <div class="qua-main">
                                <LoadingSkeleton lines={4} label={t("app.loadingSession")} />
                              </div>
                            }
                          >
                            {(sess) => (
                              <SessionView
                                workspace={ws()}
                                currentUserId={u().id}
                                session={sess()}
                                runs={sessionRuns()}
                                reports={reportsByRunId()}
                                livePhaseByRun={livePhaseByRun()}
                                livePlanByRun={livePlanByRun()}
                                sources={trail().sources}
                                partialSourceCount={trail().sources.length + trail().publications.length}
                                draft={followDraft()}
                                onDraftChange={setFollowDraft}
                                mode={followMode()}
                                onModeChange={setFollowMode}
                                ideaLibrary={ideaLibrary()}
                                ideaId={ideaId()}
                                onIdeaChange={setIdeaId}
                                councilAvailable={councilAvailable()}
                                council={council()}
                                onCouncilChange={setCouncil}
                                attachments={followAttachments()}
                                uploadingFiles={uploadingTarget() === "follow" ? uploadingFiles() : []}
                                uploadingAttachments={uploadingTarget() === "follow"}
                                onUploadAttachments={(files) =>
                                  void onUploadFiles(files, "follow")
                                }
                                onRemoveAttachment={(aid) =>
                                  void onRemoveAttachment(aid, "follow")
                                }
                                submitting={submitting()}
                                actionBusyRunId={actionBusyRunId()}
                                errorMsg={errorLabel(composerError())}
                                onFollowUp={() => void onSubmitFollowUp()}
                                onAnswer={onAnswerRun}
                                onCancel={(rid) => void onCancelRun(rid)}
                                onRetry={(rid) => void onRetryRun(rid)}
                                onDownloadMarkdown={(rid) => void onDownloadMarkdown(rid)}
                                onSelectCitation={handleSelectCitation}
                                onRename={(title) => onRenameSession(sess().id, title)}
                              />
                            )}
                          </Show>
                        </Show>
                      </Show>

                      <Show when={activeRoute().kind !== "settings"}>
                        <SourcesRail
                          tab={railTab()}
                          onTabChange={setRailTab}
                          sources={trail().sources}
                          publications={trail().publications}
                          events={events()}
                          selectedSourceIndex={selectedSourceIndex()}
                          onSelectSource={setSelectedSourceIndex}
                        />
                      </Show>
                    </div>
                  )}
                </Show>
              </div>
            </Show>
          );
        }}
        </Show>
      </Show>
    </Show>
    </>
  );
}
