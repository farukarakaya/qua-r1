// Copyright 2026 Tauric Research
// SPDX-License-Identifier: Apache-2.0

import { For, Show, createEffect, createMemo, on } from "solid-js";
import type {
  AttachmentRef,
  ClarificationAnswer,
  PlanItemData,
  ReportPayload,
  RunRecord,
  SessionMeta,
  Workspace,
} from "../lib/types.ts";
import { ClarificationForm } from "./ClarificationForm.tsx";
import { MarkdownView } from "./MarkdownView.tsx";

const ATTACHMENT_ACCEPT =
  "image/png,image/jpeg,image/webp,image/gif,.pdf,.txt,.md,.csv,.json";

function formatBytes(bytes: number): string {
  if (bytes < 1024) {
    return `${bytes} B`;
  }
  if (bytes < 1024 * 1024) {
    return `${Math.max(1, Math.round(bytes / 1024))} KB`;
  }
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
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
      fallback={<span class="qua-turn-label">{props.att.kind === "pdf" ? "PDF" : "TEXT"}</span>}
    >
      <img class="qua-attachment-thumb" src={props.att.content_url} alt={props.att.filename} />
    </Show>
  );
}

function StagedAttachments(props: {
  attachments: AttachmentRef[];
  disabled?: boolean;
  onRemove: (attachmentId: string) => void;
}) {
  return (
    <Show when={props.attachments.length > 0}>
      <ul class="qua-attachments" aria-label="Staged attachments">
        <For each={props.attachments}>
          {(att) => (
            <li class="qua-attachment-chip">
              <AttachmentBadge att={att} />
              <span class="qua-attachment-name">{att.filename}</span>
              <small class="qua-muted">{formatBytes(att.size_bytes)}</small>
              <button
                type="button"
                class="qua-attachment-remove"
                aria-label={`Remove ${att.filename}`}
                disabled={props.disabled}
                onClick={() => props.onRemove(att.id)}
              >
                x
              </button>
            </li>
          )}
        </For>
      </ul>
    </Show>
  );
}

function AttachFilesButton(props: {
  uploading: boolean;
  disabled?: boolean;
  onSelectFiles: (files: File[]) => void;
}) {
  let inputRef: HTMLInputElement | undefined;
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
        class="qua-action"
        disabled={props.disabled || props.uploading}
        onClick={() => inputRef?.click()}
      >
        {props.uploading ? "Uploading..." : "Attach files"}
      </button>
    </>
  );
}

const SAMPLE_PROMPTS = [
  "Review THYAO latest quarterly results and key margin drivers.",
  "Summarize recent KAP disclosures and valuation ratios for AKBNK.",
  "Compare KCHOL and SAHOL capital allocation updates.",
];

function toneForStatus(status: string): string {
  if (status === "completed" || status === "running") {
    return "accent";
  }
  if (status === "queued" || status === "cancelled" || status === "interrupted") {
    return "warning";
  }
  return "danger";
}

function ModePicker(props: {
  mode: string;
  onModeChange: (value: string) => void;
  disabled?: boolean;
}) {
  return (
    <label class="qua-workspace-picker">
      <span>Mode</span>
      <select
        class="qua-select"
        value={props.mode}
        onChange={(event) => props.onModeChange(event.currentTarget.value)}
        disabled={props.disabled}
      >
        <option value="auto">Auto</option>
        <option value="research">Research</option>
        <option value="analytical">Analytical</option>
      </select>
    </label>
  );
}

function PromptComposer(props: {
  id: string;
  label: string;
  placeholder: string;
  rows: number;
  submitLabel: string;
  submittingLabel: string;
  draft: string;
  onDraftChange: (v: string) => void;
  mode: string;
  onModeChange: (v: string) => void;
  attachments: AttachmentRef[];
  uploadingAttachments: boolean;
  onUploadAttachments: (files: File[]) => void;
  onRemoveAttachment: (attachmentId: string) => void;
  submitting: boolean;
  disabled?: boolean;
  errorMsg: string | null;
  onSubmit: () => void;
}) {
  return (
    <form
      class="qua-composer"
      onSubmit={(e) => {
        e.preventDefault();
        props.onSubmit();
      }}
    >
      <label for={props.id}>{props.label}</label>
      <textarea
        id={props.id}
        class="qua-textarea"
        rows={props.rows}
        placeholder={props.placeholder}
        value={props.draft}
        onInput={(e) => props.onDraftChange(e.currentTarget.value)}
        onPaste={(e) => {
          const files = extractClipboardFiles(e);
          if (files.length > 0 && !props.disabled) {
            e.preventDefault();
            props.onUploadAttachments(files);
          }
        }}
        disabled={props.disabled}
      />
      <StagedAttachments
        attachments={props.attachments}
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
          <AttachFilesButton
            uploading={props.uploadingAttachments}
            disabled={props.disabled || props.submitting}
            onSelectFiles={props.onUploadAttachments}
          />
        </div>
        <button
          type="submit"
          class="qua-action qua-primary"
          disabled={props.disabled || props.submitting || props.uploadingAttachments}
        >
          {props.submitting ? props.submittingLabel : props.submitLabel}
        </button>
      </div>
    </form>
  );
}

export function NewResearchView(props: {
  workspace: Workspace;
  draft: string;
  onDraftChange: (v: string) => void;
  mode: string;
  onModeChange: (v: string) => void;
  attachments: AttachmentRef[];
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
            <p class="qua-context">WORKSPACE RESEARCH</p>
            <h1>{props.workspace.name}</h1>
          </div>
          <span class="qua-status">{props.workspace.role}</span>
        </div>

        <div class="qua-card">
          <p class="qua-muted">
            Ask a BIST company or disclosure question. Reports save to your team workspace with
            citations and sources.
          </p>
          <div class="qua-examples">
            <For each={SAMPLE_PROMPTS}>
              {(sample) => (
                <button
                  type="button"
                  class="qua-action"
                  onClick={() => props.onDraftChange(sample)}
                >
                  {sample}
                </button>
              )}
            </For>
          </div>
        </div>
      </section>

      <PromptComposer
        id="new-research-question"
        label="Research question"
        placeholder="Ask about a BIST company, filing, or financial ratio..."
        rows={4}
        submitLabel="Run research"
        submittingLabel="Submitting..."
        draft={props.draft}
        onDraftChange={props.onDraftChange}
        mode={props.mode}
        onModeChange={props.onModeChange}
        attachments={props.attachments}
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

export function SessionView(props: {
  workspace: Workspace;
  currentUserId: string;
  session: SessionMeta;
  runs: RunRecord[];
  reports: Record<string, ReportPayload>;
  livePhaseByRun: Record<string, string>;
  livePlanByRun: Record<string, PlanItemData[]>;
  partialSourceCount: number;
  draft: string;
  onDraftChange: (v: string) => void;
  mode: string;
  onModeChange: (v: string) => void;
  attachments: AttachmentRef[];
  uploadingAttachments: boolean;
  onUploadAttachments: (files: File[]) => void;
  onRemoveAttachment: (attachmentId: string) => void;
  deletingSession: boolean;
  onDeleteSession: () => void;
  submitting: boolean;
  actionBusyRunId: string | null;
  errorMsg: string | null;
  onFollowUp: () => void;
  onAnswer: (runId: string, requestId: string, answers: ClarificationAnswer[]) => Promise<void>;
  onCancel: (runId: string) => void;
  onRetry: (runId: string) => void;
  onDownloadMarkdown: (runId: string) => void;
  onSelectCitation: (index: number) => void;
}) {
  let chatHistory: HTMLDivElement | undefined;
  const hasActiveRun = createMemo(() =>
    props.runs.some((r) => r.status === "queued" || r.status === "running"),
  );
  const pendingQuestion = () => props.runs.at(-1)?.pending_clarification?.request_id;
  const canDeleteSession = createMemo(
    () =>
      (props.workspace.role === "owner" || props.session.created_by === props.currentUserId) &&
      !hasActiveRun(),
  );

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
          <p class="qua-context">CONTEXT V{props.session.context_version}</p>
          <h1>{props.session.title}</h1>
        </div>
        <div class="qua-heading-actions">
          <Show when={hasActiveRun()}>
            <span class="qua-status" role="status">
              {pendingQuestion() ? "Waiting for your answer" : "Live run in progress"}
            </span>
          </Show>
          <Show when={canDeleteSession()}>
            <button
              type="button"
              class="qua-action qua-danger-btn"
              disabled={props.deletingSession}
              onClick={props.onDeleteSession}
            >
              {props.deletingSession ? "Deleting..." : "Delete session"}
            </button>
          </Show>
        </div>
      </div>

      <div class="qua-turns" role="region" aria-label="Chat history" tabindex="0" ref={chatHistory}>
        <Show when={props.runs.length === 0}>
          <p class="qua-muted">No turns yet in this session. Ask a question below to start.</p>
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
              <article class="qua-turn" aria-label={`Turn ${run.session_seq}`}>
                <div class="qua-turn-header">
                  <span class="qua-turn-label">
                    Turn {run.session_seq} | {run.mode}
                  </span>
                  <span class="qua-status" data-tone={toneForStatus(run.status)}>
                    {run.status}
                  </span>
                </div>

                <p class="qua-question">{run.question}</p>

                <Show when={(run.attachments ?? []).length > 0}>
                  <ul class="qua-turn-attachments" aria-label="Turn attachments">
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
                    <p class="qua-muted" role="status">
                      Phase: {livePhase().replace(/_/g, " ")}
                    </p>
                    <Show when={run.pending_clarification} keyed>
                      {(request) => (
                        <ClarificationForm
                          request={request}
                          onAnswer={(answers) => props.onAnswer(run.id, request.request_id, answers)}
                        />
                      )}
                    </Show>
                    <Show when={run.waiting_for_answer && !run.pending_clarification}>
                      <p class="qua-muted" role="status">Waiting for the run submitter to answer.</p>
                    </Show>
                    <Show when={planItems().length > 0}>
                      <ol class="qua-steps">
                        <For each={planItems()}>
                          {(item) => (
                            <li
                              aria-current={item.status === "in_progress" ? "step" : undefined}
                            >
                              {item.step} ({item.status})
                            </li>
                          )}
                        </For>
                      </ol>
                    </Show>
                    <Show when={canCancel()}>
                      <div>
                        <Show
                          when={!(run.status === "running" && run.cancel_requested_at)}
                          fallback={<p class="qua-muted">Cancellation requested...</p>}
                        >
                          <button
                            type="button"
                            class="qua-action qua-danger-btn"
                            disabled={props.actionBusyRunId === run.id}
                            onClick={() => props.onCancel(run.id)}
                          >
                            {props.actionBusyRunId === run.id ? "Cancelling..." : "Cancel run"}
                          </button>
                        </Show>
                      </div>
                    </Show>
                  </div>
                </Show>

                <Show when={run.status === "completed"}>
                  <Show
                    when={report()}
                    fallback={<p class="qua-muted">Loading saved report...</p>}
                  >
                    {(rep) => (
                      <>
                        <Show when={rep().model === "stub-bist-1"}>
                          <p class="qua-alert qua-alert-warning">
                            Demo report. This run used sample data. For live results, submit the
                            question in a new session with the research worker.
                          </p>
                        </Show>
                        <div class="qua-turn-header">
                          <span class="qua-muted">
                            Model: {rep().model || "hosted"}
                            {rep().elapsed_s != null ? ` | ${rep().elapsed_s}s` : ""}
                          </span>
                          <button
                            type="button"
                            class="qua-action"
                            onClick={() => props.onDownloadMarkdown(run.id)}
                          >
                            Download Markdown
                          </button>
                        </div>

                        <MarkdownView
                          markdown={rep().body_markdown}
                          onSelectCitation={props.onSelectCitation}
                        />

                      </>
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
                    <p>{run.error_message || `Run ended with status ${run.status}.`}</p>
                    <Show when={props.partialSourceCount > 0}>
                      <p class="qua-muted">
                        Session sources recorded: {props.partialSourceCount} (see Sources panel).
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
                        {props.actionBusyRunId === run.id ? "Retrying..." : "Retry run"}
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
        label="Ask a follow-up"
        placeholder="Build on completed turns in this session..."
        rows={3}
        submitLabel="Run follow-up"
        submittingLabel="Sending..."
        draft={props.draft}
        onDraftChange={props.onDraftChange}
        mode={props.mode}
        onModeChange={props.onModeChange}
        attachments={props.attachments}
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
