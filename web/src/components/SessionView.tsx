// Copyright 2026 Tauric Research
// SPDX-License-Identifier: Apache-2.0

import { For, Show, createEffect, createMemo, createSignal, on } from "solid-js";
import { formatNumber, modeLabel, roleLabel, t } from "../lib/i18n.ts";
import type {
  AttachmentRef,
  ClarificationAnswer,
  IdeaLibrary,
  PlanItemData,
  ReportPayload,
  RunRecord,
  RunSource,
  SessionMeta,
  Workspace,
} from "../lib/types.ts";
import { ClarificationForm } from "./ClarificationForm.tsx";
import { AlertIcon, CloseIcon, EditIcon, PaperclipIcon, SendIcon, SpinnerIcon } from "./Icons.tsx";
import { IdeaPicker } from "./IdeaPicker.tsx";
import { ReportReader } from "./ReportReader.tsx";
import { LoadingSkeleton, PlanStepper, StatusChip } from "./RunProgress.tsx";

const ATTACHMENT_ACCEPT =
  "image/png,image/jpeg,image/webp,image/gif,.pdf,.txt,.md,.csv,.json";

function formatBytes(bytes: number): string {
  if (bytes < 1024) {
    return `${formatNumber(bytes)} B`;
  }
  if (bytes < 1024 * 1024) {
    return `${formatNumber(Math.max(1, Math.round(bytes / 1024)))} KB`;
  }
  const megabytes = bytes / (1024 * 1024);
  return `${formatNumber(Math.round(megabytes * 10) / 10)} MB`;
}

function extractClipboardFiles(ev: ClipboardEvent): File[] {
  const items = ev.clipboardData?.items;
  if (!items) {
    return [];
  }
  const files: File[] = [];
  for (const item of items) {
    if (item.kind === "file") {
      const file = item.getAsFile();
      if (file) {
        files.push(file);
      }
    }
  }
  return files;
}

function AttachmentBadge(props: { att: AttachmentRef }) {
  return (
    <Show
      when={props.att.kind === "image"}
      fallback={<span class="qua-turn-label">{props.att.kind === "pdf" ? "PDF" : t("composer.textAttachment")}</span>}
    >
      <img class="qua-attachment-thumb" src={props.att.content_url} alt={props.att.filename} />
    </Show>
  );
}

function StagedAttachments(props: {
  attachments: AttachmentRef[];
  uploadingFiles: string[];
  disabled?: boolean;
  onRemove: (attachmentId: string) => void;
}) {
  return (
    <Show when={props.attachments.length > 0 || props.uploadingFiles.length > 0}>
      <ul class="qua-attachments" aria-label={t("composer.stagedAttachments")}>
        <For each={props.attachments}>
          {(att) => (
            <li class="qua-attachment-chip">
              <AttachmentBadge att={att} />
              <span class="qua-attachment-name">{att.filename}</span>
              <small class="qua-muted">{formatBytes(att.size_bytes)}</small>
              <button
                type="button"
                class="qua-attachment-remove"
                aria-label={t("composer.removeAttachment", { filename: att.filename })}
                disabled={props.disabled}
                onClick={() => props.onRemove(att.id)}
              >
                <CloseIcon />
              </button>
            </li>
          )}
        </For>
        <For each={props.uploadingFiles}>
          {(filename) => (
            <li class="qua-attachment-chip qua-attachment-uploading" role="status">
              <SpinnerIcon />
              <span class="qua-attachment-name">{t("composer.uploadingFile", { filename })}</span>
            </li>
          )}
        </For>
      </ul>
    </Show>
  );
}

function AttachFilesButton(props: {
  label: string;
  uploading: boolean;
  disabled?: boolean;
  onSelectFiles: (files: File[]) => void;
}) {
  let inputRef: HTMLInputElement | undefined;
  const label = () => props.uploading ? t("composer.uploading") : props.label;
  return (
    <>
      <input
        ref={(el) => {
          inputRef = el;
        }}
        type="file"
        hidden
        multiple
        accept={ATTACHMENT_ACCEPT}
        onChange={(e) => {
          const list = e.currentTarget.files;
          if (list && list.length > 0) {
            props.onSelectFiles(Array.from(list));
            e.currentTarget.value = "";
          }
        }}
      />
      <button
        type="button"
        class="qua-action qua-composer-icon-button"
        aria-label={props.uploading ? label() : t("composer.attachFiles")}
        title={props.uploading ? label() : t("composer.attachFiles")}
        disabled={props.disabled || props.uploading}
        onClick={() => inputRef?.click()}
      >
        <span class="qua-btn-icon" aria-hidden="true">
          {props.uploading ? <SpinnerIcon /> : <PaperclipIcon />}
        </span>
        <span class="qua-composer-button-text">{label()}</span>
      </button>
    </>
  );
}

const SAMPLE_PROMPTS = [
  "research.sampleThyao",
  "research.sampleAkbnk",
  "research.sampleHoldings",
] as const;

function ModePicker(props: {
  mode: string;
  onModeChange: (value: string) => void;
  disabled?: boolean;
}) {
  return (
    <label class="qua-workspace-picker">
      <span>{t("composer.mode")}</span>
      <select
        class="qua-select"
        aria-label={t("composer.mode")}
        value={props.mode}
        onChange={(event) => props.onModeChange(event.currentTarget.value)}
        disabled={props.disabled}
      >
        <option value="auto">{modeLabel("auto")}</option>
        <option value="research">{modeLabel("research")}</option>
        <option value="analytical">{modeLabel("analytical")}</option>
      </select>
    </label>
  );
}

type ComposerIdeas = {
  ideaLibrary: IdeaLibrary;
  ideaId: string | null;
  onIdeaChange: (id: string | null) => void;
  councilAvailable?: boolean;
  council?: boolean;
  onCouncilChange?: (enabled: boolean) => void;
};

function PromptComposer(props: ComposerIdeas & {
  id: string;
  label: string;
  placeholder: string;
  rows: number;
  compact?: boolean;
  submitLabel: string;
  submittingLabel: string;
  draft: string;
  onDraftChange: (v: string) => void;
  mode: string;
  onModeChange: (v: string) => void;
  attachments: AttachmentRef[];
  uploadingFiles: string[];
  uploadingAttachments: boolean;
  onUploadAttachments: (files: File[]) => void;
  onRemoveAttachment: (attachmentId: string) => void;
  submitting: boolean;
  disabled?: boolean;
  errorMsg: string | null;
  onSubmit: () => void;
}) {
  let textareaRef: HTMLTextAreaElement | undefined;
  let dragDepth = 0;
  const [dragging, setDragging] = createSignal(false);
  const submitLabel = () => props.submitting ? props.submittingLabel : props.submitLabel;

  createEffect(() => {
    void props.draft;
    if (!textareaRef) return;
    textareaRef.style.height = "auto";
    if (textareaRef.scrollHeight > 0) {
      textareaRef.style.height = `${Math.min(textareaRef.scrollHeight, 200)}px`;
    }
  });

  function hasFiles(ev: DragEvent): boolean {
    const types = ev.dataTransfer?.types;
    return !!types && Array.from(types).includes("Files");
  }

  return (
    <form
      class="qua-composer"
      classList={{
        "qua-composer-compact": props.compact,
        "qua-composer-dragging": dragging(),
      }}
      onDragEnter={(e) => {
        if (props.disabled || !hasFiles(e)) return;
        e.preventDefault();
        dragDepth += 1;
        setDragging(true);
      }}
      onDragOver={(e) => {
        if (props.disabled || !hasFiles(e)) return;
        e.preventDefault();
      }}
      onDragLeave={(e) => {
        if (!hasFiles(e)) return;
        dragDepth = Math.max(0, dragDepth - 1);
        if (dragDepth === 0) setDragging(false);
      }}
      onDrop={(e) => {
        e.preventDefault();
        dragDepth = 0;
        setDragging(false);
        if (props.disabled || props.submitting) return;
        const dropped = e.dataTransfer?.files;
        if (dropped && dropped.length > 0) {
          props.onUploadAttachments(Array.from(dropped));
        }
      }}
      onSubmit={(e) => {
        e.preventDefault();
        props.onSubmit();
      }}
    >
      <Show when={!props.compact}>
        <label for={props.id}>{props.label}</label>
      </Show>
      <textarea
        ref={(el) => {
          textareaRef = el;
        }}
        id={props.id}
        class="qua-textarea"
        aria-label={props.compact ? props.label : undefined}
        rows={props.rows}
        placeholder={props.placeholder}
        value={props.draft}
        onInput={(e) => props.onDraftChange(e.currentTarget.value)}
        onKeyDown={(e) => {
          if (
            e.key === "Enter" &&
            !e.shiftKey &&
            !e.ctrlKey &&
            !e.metaKey &&
            !e.altKey &&
            !e.isComposing &&
            !window.matchMedia?.("(pointer: coarse)").matches
          ) {
            e.preventDefault();
            if (!props.disabled && !props.submitting && !props.uploadingAttachments) {
              props.onSubmit();
            }
          }
        }}
        onPaste={(e) => {
          const files = extractClipboardFiles(e);
          if (files.length > 0 && !props.disabled) {
            e.preventDefault();
            props.onUploadAttachments(files);
          }
        }}
        disabled={props.disabled}
      />
      <Show when={dragging()}>
        <p class="qua-drop-hint">{t("composer.dropFiles")}</p>
      </Show>
      <StagedAttachments
        attachments={props.attachments}
        uploadingFiles={props.uploadingFiles}
        disabled={props.disabled || props.submitting || props.uploadingAttachments}
        onRemove={props.onRemoveAttachment}
      />
      <Show when={props.errorMsg}>
        <p class="qua-alert qua-alert-warning" role="alert">
          {props.errorMsg}
        </p>
      </Show>
      <div class="qua-composer-row">
        <div class="qua-composer-actions">
          <ModePicker
            mode={props.mode}
            onModeChange={props.onModeChange}
            disabled={props.disabled}
          />
          <IdeaPicker
            library={props.ideaLibrary}
            selectedId={props.ideaId}
            onSelect={props.onIdeaChange}
            disabled={!!props.disabled || props.submitting}
          />
          <Show when={props.councilAvailable}>
            <button
              type="button"
              class="qua-action"
              classList={{ "qua-primary": !!props.council }}
              aria-pressed={!!props.council}
              title={t("composer.councilHint")}
              disabled={props.disabled || props.submitting}
              onClick={() => props.onCouncilChange?.(!props.council)}
            >
              {t("composer.council")}
            </button>
          </Show>
          <AttachFilesButton
            label={t(props.compact ? "composer.attach" : "composer.attachFiles")}
            uploading={props.uploadingAttachments}
            disabled={props.disabled || props.submitting}
            onSelectFiles={props.onUploadAttachments}
          />
        </div>
        <button
          type="submit"
          class="qua-action qua-primary qua-composer-icon-button"
          aria-label={submitLabel()}
          title={submitLabel()}
          disabled={props.disabled || props.submitting || props.uploadingAttachments}
        >
          <span class="qua-btn-icon" aria-hidden="true">
            {props.submitting ? <SpinnerIcon /> : <SendIcon />}
          </span>
          <span class="qua-composer-button-text">{submitLabel()}</span>
        </button>
      </div>
    </form>
  );
}

export function NewResearchView(props: ComposerIdeas & {
  workspace: Workspace;
  draft: string;
  onDraftChange: (v: string) => void;
  mode: string;
  onModeChange: (v: string) => void;
  attachments: AttachmentRef[];
  uploadingFiles: string[];
  uploadingAttachments: boolean;
  onUploadAttachments: (files: File[]) => void;
  onRemoveAttachment: (attachmentId: string) => void;
  submitting: boolean;
  errorMsg: string | null;
  onSubmit: () => void;
}) {
  return (
    <div class="qua-main">
      <section class="qua-reading">
        <div class="qua-heading">
          <div>
            <p class="qua-context">{t("research.context")}</p>
            <h1>{props.workspace.name}</h1>
          </div>
          <span class="qua-status">{roleLabel(props.workspace.role)}</span>
        </div>

        <div class="qua-card">
          <p class="qua-muted">{t("research.intro")}</p>
          <div class="qua-examples">
            <For each={SAMPLE_PROMPTS}>
              {(sample) => (
                <button
                  type="button"
                  class="qua-action"
                  onClick={() => props.onDraftChange(t(sample))}
                >
                  {t(sample)}
                </button>
              )}
            </For>
          </div>
        </div>
      </section>

      <PromptComposer
        id="new-research-question"
        label={t("research.question")}
        placeholder={t("research.placeholder")}
        rows={4}
        submitLabel={t("research.submit")}
        submittingLabel={t("common.submitting")}
        draft={props.draft}
        onDraftChange={props.onDraftChange}
        mode={props.mode}
        onModeChange={props.onModeChange}
        ideaLibrary={props.ideaLibrary}
        ideaId={props.ideaId}
        onIdeaChange={props.onIdeaChange}
        councilAvailable={props.councilAvailable}
        council={props.council}
        onCouncilChange={props.onCouncilChange}
        attachments={props.attachments}
        uploadingFiles={props.uploadingFiles}
        uploadingAttachments={props.uploadingAttachments}
        onUploadAttachments={props.onUploadAttachments}
        onRemoveAttachment={props.onRemoveAttachment}
        submitting={props.submitting}
        errorMsg={props.errorMsg}
        onSubmit={props.onSubmit}
      />
    </div>
  );
}

export function SessionView(props: ComposerIdeas & {
  workspace: Workspace;
  currentUserId: string;
  session: SessionMeta;
  runs: RunRecord[];
  reports: Record<string, ReportPayload>;
  livePhaseByRun: Record<string, string>;
  livePlanByRun: Record<string, PlanItemData[]>;
  sources: RunSource[];
  partialSourceCount: number;
  draft: string;
  onDraftChange: (v: string) => void;
  mode: string;
  onModeChange: (v: string) => void;
  attachments: AttachmentRef[];
  uploadingFiles: string[];
  uploadingAttachments: boolean;
  onUploadAttachments: (files: File[]) => void;
  onRemoveAttachment: (attachmentId: string) => void;
  submitting: boolean;
  actionBusyRunId: string | null;
  errorMsg: string | null;
  onFollowUp: () => void;
  onAnswer: (runId: string, requestId: string, answers: ClarificationAnswer[]) => Promise<void>;
  onCancel: (runId: string) => void;
  onRetry: (runId: string) => void;
  onDownloadMarkdown: (runId: string) => void;
  onSelectCitation: (index: number) => void;
  onRename: (title: string) => Promise<boolean>;
}) {
  let chatHistory: HTMLDivElement | undefined;
  const [editingTitle, setEditingTitle] = createSignal(false);
  const [titleDraft, setTitleDraft] = createSignal("");
  const [savingTitle, setSavingTitle] = createSignal(false);

  function startTitleEdit() {
    setTitleDraft(props.session.title);
    setEditingTitle(true);
  }

  async function submitTitle() {
    const title = titleDraft().trim();
    if (!title || title === props.session.title || savingTitle()) {
      setEditingTitle(false);
      return;
    }
    setSavingTitle(true);
    try {
      if (await props.onRename(title)) {
        setEditingTitle(false);
      }
    } finally {
      setSavingTitle(false);
    }
  }
  const sourcesByIndex = createMemo(() => {
    const map: Record<number, RunSource> = {};
    for (const src of props.sources) {
      map[src.index] = src;
    }
    return map;
  });
  const hasActiveRun = createMemo(() =>
    props.runs.some((r) => r.status === "queued" || r.status === "running"),
  );
  const pendingQuestion = () => props.runs.at(-1)?.pending_clarification?.request_id;

  createEffect(
    on(
      () => ({ session: props.session.id, run: props.runs.at(-1)?.id, question: pendingQuestion() }),
      (next, previous) => {
        if (!chatHistory) return;
        if (next.question && next.question !== previous?.question) {
          chatHistory.scrollTop = chatHistory.scrollHeight;
        } else if (!previous) {
          return;
        } else if (next.session !== previous.session) {
          chatHistory.scrollTop = 0;
        } else if (previous.run && next.run !== previous.run) {
          chatHistory.scrollTop = chatHistory.scrollHeight;
        }
      },
    ),
  );

  return (
    <div class="qua-main qua-chat">
      <div class="qua-heading">
        <div>
          <p class="qua-context">
            {t("session.context", { version: formatNumber(props.session.context_version) })}
          </p>
          <Show
            when={editingTitle()}
            fallback={
              <div class="qua-title-row">
                <h1>{props.session.title}</h1>
                <button
                  type="button"
                  class="qua-title-edit"
                  aria-label={t("session.rename")}
                  title={t("session.rename")}
                  onClick={startTitleEdit}
                >
                  <EditIcon />
                </button>
              </div>
            }
          >
            <form
              class="qua-title-form"
              onSubmit={(e) => {
                e.preventDefault();
                void submitTitle();
              }}
            >
              <input
                class="qua-input qua-title-input"
                aria-label={t("session.renameTitleInput")}
                maxlength={80}
                value={titleDraft()}
                disabled={savingTitle()}
                ref={(el) =>
                  queueMicrotask(() => {
                    el.focus();
                    el.select();
                  })
                }
                onInput={(e) => setTitleDraft(e.currentTarget.value)}
                onKeyDown={(e) => {
                  if (e.key === "Escape") {
                    e.preventDefault();
                    setEditingTitle(false);
                  }
                }}
              />
              <button
                type="submit"
                class="qua-action qua-primary"
                disabled={savingTitle() || !titleDraft().trim()}
              >
                {t(savingTitle() ? "session.renameSaving" : "session.renameSave")}
              </button>
              <button
                type="button"
                class="qua-action"
                disabled={savingTitle()}
                onClick={() => setEditingTitle(false)}
              >
                {t("feedback.cancel")}
              </button>
            </form>
          </Show>
        </div>
        <Show when={hasActiveRun()}>
          <span class="qua-status" role="status">
            {t(pendingQuestion() ? "session.waitingForYou" : "session.live")}
          </span>
        </Show>
      </div>

      <Show when={pendingQuestion()}>
        <div class="qua-alert qua-alert-warning qua-top-banner" role="alert">
          <span class="qua-banner-text">
            <AlertIcon />
            <span>{t("session.clarificationBanner")}</span>
          </span>
          <button
            type="button"
            class="qua-action"
            onClick={() =>
              document.getElementById("qua-clarification-anchor")?.scrollIntoView({ behavior: "smooth" })
            }
          >
            {t("session.jumpToQuestion")}
          </button>
        </div>
      </Show>

      <div class="qua-turns" role="region" aria-label={t("session.history")} tabindex="0" ref={chatHistory}>
        <Show when={props.runs.length === 0}>
          <p class="qua-muted">{t("session.noTurns")}</p>
        </Show>
        <For each={props.runs}>
          {(run) => {
            const report = () => props.reports[run.id];
            const isActive = () => run.status === "queued" || run.status === "running";
            const canCancel = () =>
              isActive() &&
              (props.workspace.role === "owner" || run.requested_by === props.currentUserId);
            const canRetry = () =>
              (run.status === "failed" ||
                run.status === "interrupted" ||
                run.status === "cancelled") &&
              !hasActiveRun() &&
              run.base_context_version === props.session.context_version;
            const livePhase = () => props.livePhaseByRun[run.id] || run.status;
            const planItems = () => props.livePlanByRun[run.id] || [];

            return (
              <article
                class="qua-turn"
                aria-label={t("session.turnLabel", { seq: formatNumber(run.session_seq) })}
              >
                <div class="qua-turn-header">
                  <span class="qua-turn-label">
                    {t("session.turn", { seq: formatNumber(run.session_seq), mode: modeLabel(run.mode) })}
                  </span>
                  <StatusChip status={run.status} />
                </div>

                <p class="qua-question">{run.question}</p>
                <Show when={run.idea}>
                  {(idea) => <p class="qua-muted">{t("ideas.selected", { name: idea().name })}</p>}
                </Show>

                <Show when={(run.attachments ?? []).length > 0}>
                  <ul class="qua-turn-attachments" aria-label={t("session.turnAttachments")}>
                    <For each={run.attachments ?? []}>
                      {(att) => (
                        <li>
                          <a
                            class="qua-attachment-chip qua-attachment-link"
                            href={att.content_url}
                            target="_blank"
                            rel="noopener noreferrer"
                          >
                            <AttachmentBadge att={att} />
                            <span class="qua-attachment-name">{att.filename}</span>
                            <small class="qua-muted">{formatBytes(att.size_bytes)}</small>
                          </a>
                        </li>
                      )}
                    </For>
                  </ul>
                </Show>

                <Show when={isActive()}>
                  <div class="qua-card">
                    <PlanStepper
                      items={planItems()}
                      phase={livePhase()}
                      startedAt={run.started_at || run.created_at}
                    />
                    <Show when={run.pending_clarification} keyed>
                      {(request) => (
                        <div id="qua-clarification-anchor">
                          <ClarificationForm
                            request={request}
                            onAnswer={(answers) => props.onAnswer(run.id, request.request_id, answers)}
                          />
                        </div>
                      )}
                    </Show>
                    <Show when={run.waiting_for_answer && !run.pending_clarification}>
                      <p class="qua-muted" role="status">{t("session.waitingForSubmitter")}</p>
                    </Show>
                    <Show when={canCancel()}>
                      <div>
                        <Show
                          when={!(run.status === "running" && run.cancel_requested_at)}
                          fallback={<p class="qua-muted">{t("session.cancelRequested")}</p>}
                        >
                          <button
                            type="button"
                            class="qua-action qua-danger-btn"
                            disabled={props.actionBusyRunId === run.id}
                            onClick={() => props.onCancel(run.id)}
                          >
                            {t(props.actionBusyRunId === run.id ? "session.cancelling" : "session.cancel")}
                          </button>
                        </Show>
                      </div>
                    </Show>
                  </div>
                </Show>

                <Show when={run.status === "completed"}>
                  <Show
                    when={report()}
                    fallback={<LoadingSkeleton lines={4} label={t("session.loadingReport")} />}
                  >
                    {(rep) => (
                      <ReportReader
                        report={rep()}
                        sourcesByIndex={sourcesByIndex()}
                        onDownloadMarkdown={() => props.onDownloadMarkdown(run.id)}
                        onSelectCitation={props.onSelectCitation}
                      />
                    )}
                  </Show>
                </Show>

                <Show
                  when={
                    run.status === "failed" ||
                    run.status === "interrupted" ||
                    run.status === "cancelled"
                  }
                >
                  <div
                    class={
                      run.status === "failed"
                        ? "qua-alert qua-alert-danger"
                        : "qua-alert qua-alert-warning"
                    }
                  >
                    <p>
                      {run.error_message || t(
                        run.status === "failed"
                          ? "session.failed"
                          : run.status === "interrupted" ? "session.interrupted" : "session.cancelled",
                      )}
                    </p>
                    <Show when={props.partialSourceCount > 0}>
                      <p class="qua-muted">
                        {t("session.partialSources", { count: formatNumber(props.partialSourceCount) })}
                      </p>
                    </Show>
                  </div>
                  <Show when={canRetry()}>
                    <div>
                      <button
                        type="button"
                        class="qua-action qua-primary"
                        disabled={props.actionBusyRunId === run.id}
                        onClick={() => props.onRetry(run.id)}
                      >
                        {t(props.actionBusyRunId === run.id ? "session.retrying" : "session.retry")}
                      </button>
                    </div>
                  </Show>
                </Show>
              </article>
            );
          }}
        </For>
      </div>

      <PromptComposer
        id="followup-question"
        label={t("session.followUp")}
        placeholder={t("session.followUpPlaceholder")}
        rows={1}
        compact
        submitLabel={t("session.send")}
        submittingLabel={t("session.sending")}
        draft={props.draft}
        onDraftChange={props.onDraftChange}
        mode={props.mode}
        onModeChange={props.onModeChange}
        ideaLibrary={props.ideaLibrary}
        ideaId={props.ideaId}
        onIdeaChange={props.onIdeaChange}
        councilAvailable={props.councilAvailable}
        council={props.council}
        onCouncilChange={props.onCouncilChange}
        attachments={props.attachments}
        uploadingFiles={props.uploadingFiles}
        uploadingAttachments={props.uploadingAttachments}
        onUploadAttachments={props.onUploadAttachments}
        onRemoveAttachment={props.onRemoveAttachment}
        submitting={props.submitting}
        disabled={hasActiveRun()}
        errorMsg={props.errorMsg}
        onSubmit={props.onFollowUp}
      />
    </div>
  );
}
