// Copyright 2026 Tauric Research
// SPDX-License-Identifier: Apache-2.0

import { For, Show, batch, createEffect, createMemo, createSignal, onCleanup, onMount } from "solid-js";
import { AuthGate } from "./components/AuthGate.tsx";
import { InviteAcceptView } from "./components/InviteAcceptView.tsx";
import { NewResearchView, SessionView } from "./components/SessionView.tsx";
import { SettingsView } from "./components/SettingsView.tsx";
import { SourcesRail } from "./components/SourcesRail.tsx";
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
  listSessions,
  listWorkspaces,
  logout,
  makeRequestKey,
  retryRun,
  streamRunEvents,
  uploadAttachment,
} from "./lib/api.ts";
import { type AppRoute, navigateTo, parseRoute } from "./lib/router.ts";
import type {
  AttachmentRef,
  AuthConfig,
  AuthResponse,
  ClarificationAnswer,
  ConnectionState,
  HostedEventFrame,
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
    oidc_enabled: false,
    dev_auth_enabled: false,
  });
  const [user, setUser] = createSignal<User | null>(null);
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
  const [newAttachments, setNewAttachments] = createSignal<AttachmentRef[]>([]);
  const [followAttachments, setFollowAttachments] = createSignal<AttachmentRef[]>([]);
  const [uploadingTarget, setUploadingTarget] = createSignal<"new" | "follow" | null>(null);
  const [deletingSessionId, setDeletingSessionId] = createSignal<string | null>(null);
  const [submitting, setSubmitting] = createSignal(false);
  const [actionBusyRunId, setActionBusyRunId] = createSignal<string | null>(null);
  const [bannerError, setBannerError] = createSignal<string | null>(null);
  const [composerError, setComposerError] = createSignal<string | null>(null);

  let streamAbort: AbortController | null = null;
  let workspaceLoadGen = 0;
  let sessionLoadGen = 0;
  let sourcesLoadGen = 0;
  let clarificationLoadGen = 0;
  let loadedSessionsWid: string | null = null;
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
    loadedSessionsWid = null;
    setSessions([]);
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

  function reportActionError(err: unknown, fallback: string, toComposer = false) {
    if (err instanceof ApiError && err.status === 401) {
      markUnauthorized();
      return;
    }
    const msg = err instanceof ApiError ? err.message : fallback;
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

  async function handleUnauthorizedOrAccessLost(err: unknown) {
    if (err instanceof ApiError && err.status === 401) {
      markUnauthorized();
      return;
    }
    if (err instanceof ApiError && err.status === 404) {
      clearWorkspaceState();
      setBannerError("That workspace or research session is unavailable or access changed.");
      const list = await listWorkspaces().catch(() => []);
      setWorkspaces(list);
      if (list.length > 0) {
        applyRoute({ kind: "workspace", workspaceId: list[0].id }, true);
      } else {
        applyRoute({ kind: "home" }, true);
      }
      return;
    }
    setBannerError(err instanceof ApiError ? err.message : "Request failed.");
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
      if (r.kind === "invite" && !preferredWorkspaceId) {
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
        setBannerError(err instanceof ApiError ? err.message : "Could not load saved report.");
      }
    }
    if (Object.keys(loaded).length > 0) {
      setReportsByRunId((prev) => ({ ...prev, ...loaded }));
    }
  }

  function syncSidebarLatestRun(sessionId: string, run: RunRecord) {
    setSessions((prev) =>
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
          void (async () => {
            try {
              const [detail, srcData, sessList] = await Promise.all([
                getSession(workspaceId, sessionId),
                getRunSources(workspaceId, runId).catch(() => null),
                listSessions(workspaceId),
              ]);
              if (ac.signal.aborted) {
                return;
              }
              setActiveSession(detail.session);
              setSessionRuns(detail.runs);
              setSessions(sessList);
              if (srcData) {
                sourcesLoadGen += 1;
                setTrail({ sources: srcData.sources, publications: srcData.publications ?? [] });
              }
              await loadMissingReports(workspaceId, detail.runs, () => ac.signal.aborted);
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
    });

    void (async () => {
      try {
        const cfg = await getAuthConfig().catch(() => ({
          oidc_enabled: false,
          dev_auth_enabled: false,
        }));
        setAuthConfig(cfg);
        const me = await getMe();
        setUser(me.user);
        try {
          await refreshWorkspacesAndLand();
        } catch (err) {
          reportActionError(err, "Could not load workspaces.");
        }
      } catch (err) {
        setUser(null);
        if (!(err instanceof ApiError && err.status === 401)) {
          setBannerError(err instanceof ApiError ? err.message : "Could not connect to server.");
        }
      } finally {
        setBooting(false);
      }
    })();
  });

  createEffect(() => {
    const u = user();
    const wid = currentWorkspaceId();
    const r = route();
    if (!u || !wid || r.kind === "invite") {
      return;
    }
    if (loadedSessionsWid !== wid) {
      loadedSessionsWid = wid;
      const gen = ++workspaceLoadGen;
      void listSessions(wid)
        .then((list) => {
          if (gen === workspaceLoadGen) {
            setSessions(list);
          }
        })
        .catch((err) => {
          if (gen === workspaceLoadGen) {
            loadedSessionsWid = null;
            void handleUnauthorizedOrAccessLost(err);
          }
        });
    }

    if (r.kind === "session") {
      void hydrateSession(r.workspaceId, r.sessionId);
    } else {
      sessionLoadGen += 1;
      resetSessionState();
    }
  });

  async function onAuthenticated(auth: AuthResponse) {
    setUser(auth.user);
    await refreshWorkspacesAndLand();
  }

  async function onSignOut() {
    abortStream();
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
    if (existing.length + files.length > 5) {
      setComposerError("At most 5 files can be attached to one message.");
      return;
    }
    setUploadingTarget(target);
    setComposerError(null);
    const uploaded: AttachmentRef[] = [];
    const appendUploaded = (items: AttachmentRef[]) => {
      if (
        items.length > 0 &&
        currentWorkspaceId() === w.id &&
        (target === "new" || activeSession()?.id === s?.id)
      ) {
        if (target === "new") {
          setNewAttachments((prev) => [...prev, ...items]);
        } else {
          setFollowAttachments((prev) => [...prev, ...items]);
        }
      }
    };
    try {
      for (const file of files) {
        const ref = await uploadAttachment(w.id, file, s?.id);
        uploaded.push(ref);
      }
      appendUploaded(uploaded);
    } catch (err) {
      appendUploaded(uploaded);
      reportActionError(err, "Could not attach file.", true);
    } finally {
      setUploadingTarget(null);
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
      reportActionError(err, "Could not remove attachment.", true);
    } finally {
      removingAttachmentIds.delete(attachmentId);
    }
  }

  async function onDeleteSession(sessionId: string, title: string) {
    const w = currentWorkspace();
    if (!w || deletingSessionId()) {
      return;
    }
    if (
      !window.confirm(
        `Delete session "${title}"? This permanently deletes its runs, reports, evidence, and attachments.`,
      )
    ) {
      return;
    }
    setDeletingSessionId(sessionId);
    setBannerError(null);
    try {
      await deleteSession(w.id, sessionId);
      setSessions((prev) => prev.filter((s) => s.id !== sessionId));
      const r = route();
      if (r.kind === "session" && r.sessionId === sessionId) {
        resetSessionState();
        applyRoute({ kind: "workspace", workspaceId: w.id }, true);
      }
    } catch (err) {
      if (err instanceof ApiError && (err.status === 401 || err.status === 404)) {
        await handleUnauthorizedOrAccessLost(err);
      } else {
        setBannerError(err instanceof ApiError ? err.message : "Could not delete session.");
      }
    } finally {
      setDeletingSessionId(null);
    }
  }

  async function onSubmitNewResearch() {
    const w = currentWorkspace();
    const q = newDraft().trim();
    if (!w || submitting() || uploadingTarget()) {
      return;
    }
    if (!q) {
      setComposerError("Enter a research question before submitting.");
      return;
    }
    setSubmitting(true);
    setComposerError(null);
    const mode = newMode();
    const attachmentIds = newAttachments().map((a) => a.id);
    const input = JSON.stringify([w.id, q, mode, attachmentIds]);
    if (pendingSubmission?.input !== input) {
      pendingSubmission = { input, key: makeRequestKey() };
    }
    try {
      const res = await createSession(w.id, {
        question: q,
        request_key: pendingSubmission.key,
        mode,
        attachment_ids: attachmentIds.length > 0 ? attachmentIds : undefined,
      });
      pendingSubmission = undefined;
      if (currentWorkspaceId() === w.id && user()) {
        loadedSessionsWid = null;
        setNewDraft("");
        setNewAttachments([]);
        applyRoute({ kind: "session", workspaceId: w.id, sessionId: res.session.id });
      }
    } catch (err) {
      reportActionError(err, "Could not submit research.", true);
    } finally {
      setSubmitting(false);
    }
  }

  async function onSubmitFollowUp() {
    const w = currentWorkspace();
    const s = activeSession();
    const q = followDraft().trim();
    if (!w || !s || submitting() || uploadingTarget()) {
      return;
    }
    if (!q) {
      setComposerError("Enter a follow-up question before submitting.");
      return;
    }
    setSubmitting(true);
    setComposerError(null);
    const mode = followMode();
    const attachmentIds = followAttachments().map((a) => a.id);
    const input = JSON.stringify([w.id, s.id, q, mode, attachmentIds]);
    if (pendingFollowUp?.input !== input) {
      pendingFollowUp = { input, key: makeRequestKey() };
    }
    try {
      const res = await createRun(w.id, s.id, {
        question: q,
        request_key: pendingFollowUp.key,
        mode,
        attachment_ids: attachmentIds.length > 0 ? attachmentIds : undefined,
      });
      pendingFollowUp = undefined;
      if (currentWorkspaceId() !== w.id || activeSession()?.id !== s.id || !user()) {
        return;
      }
      setFollowDraft("");
      setFollowAttachments([]);
      setSessionRuns((prev) => {
        if (prev.some((r) => r.id === res.run.id)) {
          return prev;
        }
        return [...prev, res.run];
      });
      syncSidebarLatestRun(s.id, res.run);
      setEvents([]);
      startRunStream(w.id, s.id, res.run.id);
    } catch (err) {
      reportActionError(err, "Could not start follow-up run.", true);
    } finally {
      setSubmitting(false);
    }
  }

  async function onCancelRun(runId: string) {
    const w = currentWorkspace();
    if (!w) {
      return;
    }
    setActionBusyRunId(runId);
    setComposerError(null);
    try {
      const updated = await cancelRun(w.id, runId);
      setSessionRuns((prev) => prev.map((r) => (r.id === runId ? updated : r)));
      syncSidebarLatestRun(updated.session_id, updated);
    } catch (err) {
      reportActionError(err, "Could not cancel run.", true);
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
      if (currentWorkspaceId() !== w.id || activeSession()?.id !== s.id || !user()) {
        return;
      }
      setSessionRuns((prev) => {
        if (prev.some((r) => r.id === res.run.id)) {
          return prev;
        }
        return [...prev, res.run];
      });
      syncSidebarLatestRun(s.id, res.run);
      setEvents([]);
      startRunStream(w.id, s.id, res.run.id);
    } catch (err) {
      reportActionError(err, "Could not retry run.", true);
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
      reportActionError(err, "Could not download report.");
    }
  }

  function handleSelectCitation(index: number) {
    setSelectedSourceIndex(index);
    setRailTab("sources");
  }

  return (
    <Show
      when={!booting()}
      fallback={
        <main class="qua-center-shell">
          <p class="qua-muted">Loading Qua...</p>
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
                      Sessions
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
                      <span>Workspace</span>
                      <select
                        class="qua-select"
                        aria-label="Workspace selector"
                        value={currentWorkspaceId() || ""}
                        onChange={(e) => onSwitchWorkspace(e.currentTarget.value)}
                      >
                        <For each={workspaces()}>
                          {(w) => (
                            <option value={w.id}>
                              {w.name} ({w.role})
                            </option>
                          )}
                        </For>
                      </select>
                    </label>
                  </Show>

                  <div class="qua-bar-meta">
                    <Show when={connectionState() === "reconnecting"}>
                      <span class="qua-conn" role="status">
                        Reconnecting
                      </span>
                    </Show>
                    <span class="qua-user-label">{u().display_name}</span>
                    <button
                      type="button"
                      class="qua-action"
                      onClick={() => void onSignOut()}
                    >
                      Sign out
                    </button>
                  </div>
                </header>

                <Show when={bannerError()}>
                  <div class="qua-alert qua-alert-warning" role="alert">
                    {bannerError()}
                  </div>
                </Show>

                <Show
                  when={currentWorkspace()}
                  fallback={
                    <main class="qua-center-shell">
                      <section class="qua-card">
                        <h1>No active workspace</h1>
                        <p class="qua-muted">
                          Ask a workspace owner to share an invite link, or ask an operator to
                          provision a workspace for your account.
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
                          aria-label="Research sessions"
                        >
                          <button
                            type="button"
                            class="qua-action qua-primary"
                            onClick={() => applyRoute({ kind: "workspace", workspaceId: ws().id })}
                          >
                            + New research
                          </button>

                          <h2>Recent sessions</h2>
                          <div
                            class="qua-sessions"
                            role="region"
                            aria-label="Recent sessions"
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
                                        {s.latest_run ? s.latest_run.status : "ready"} | v
                                        {s.context_version}
                                      </small>
                                    </button>
                                    <Show when={canDelete()}>
                                      <button
                                        type="button"
                                        class="qua-session-delete"
                                        aria-label={`Delete session ${s.title}`}
                                        title="Delete session"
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
                              <p class="qua-muted">No sessions yet in this workspace.</p>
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
                              Workspace settings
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
                              attachments={newAttachments()}
                              uploadingAttachments={uploadingTarget() === "new"}
                              onUploadAttachments={(files) => void onUploadFiles(files, "new")}
                              onRemoveAttachment={(aid) => void onRemoveAttachment(aid, "new")}
                              submitting={submitting()}
                              errorMsg={composerError()}
                              onSubmit={() => void onSubmitNewResearch()}
                            />
                          }
                        >
                          <Show
                            when={activeSession()}
                            fallback={
                              <div class="qua-main">
                                <p class="qua-muted">Loading research session...</p>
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
                                partialSourceCount={trail().sources.length + trail().publications.length}
                                draft={followDraft()}
                                onDraftChange={setFollowDraft}
                                mode={followMode()}
                                onModeChange={setFollowMode}
                                attachments={followAttachments()}
                                uploadingAttachments={uploadingTarget() === "follow"}
                                onUploadAttachments={(files) =>
                                  void onUploadFiles(files, "follow")
                                }
                                onRemoveAttachment={(aid) =>
                                  void onRemoveAttachment(aid, "follow")
                                }
                                deletingSession={deletingSessionId() === sess().id}
                                onDeleteSession={() =>
                                  void onDeleteSession(sess().id, sess().title)
                                }
                                submitting={submitting()}
                                actionBusyRunId={actionBusyRunId()}
                                errorMsg={composerError()}
                                onFollowUp={() => void onSubmitFollowUp()}
                                onAnswer={onAnswerRun}
                                onCancel={(rid) => void onCancelRun(rid)}
                                onRetry={(rid) => void onRetryRun(rid)}
                                onDownloadMarkdown={(rid) => void onDownloadMarkdown(rid)}
                                onSelectCitation={handleSelectCitation}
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
  );
}
