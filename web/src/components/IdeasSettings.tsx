// Copyright 2026 Tauric Research
// SPDX-License-Identifier: Apache-2.0

import { For, Show, createSignal, onCleanup } from "solid-js";
import { ApiError, deleteIdea, getIdea, saveIdea } from "../lib/api.ts";
import { requestConfirm } from "../lib/feedback.ts";
import { t } from "../lib/i18n.ts";
import type { MessageKey } from "../lib/messages.ts";
import type { Idea, IdeaInput, IdeaLibrary, IdeaSummary } from "../lib/types.ts";

const EMPTY_IDEA: IdeaInput = { name: "", description: "", instructions: "" };

export function IdeasSettings(props: {
  workspaceId: string;
  owner: boolean;
  library: IdeaLibrary;
  onUnauthorized: () => void;
}) {
  const [editor, setEditor] = createSignal<{ id?: string } | null>(null);
  const [draft, setDraft] = createSignal<IdeaInput>(EMPTY_IDEA);
  const [viewing, setViewing] = createSignal<Idea | null>(null);
  const [busy, setBusy] = createSignal(false);
  const [error, setError] = createSignal<MessageKey | null>(null);
  let mounted = true;
  onCleanup(() => {
    mounted = false;
  });

  function reportError(err: unknown, fallback: MessageKey) {
    if (err instanceof ApiError) {
      if (err.status === 401) {
        props.onUnauthorized();
        return;
      }
      if (err.code === "idea_name_taken") {
        setError("ideas.nameTaken");
        return;
      }
      if (err.status === 404) props.library.reload();
    }
    setError(fallback);
  }

  function newIdea() {
    setViewing(null);
    setError(null);
    setDraft(EMPTY_IDEA);
    setEditor({});
  }

  async function openIdea(id: string) {
    setBusy(true);
    setError(null);
    try {
      const idea = await getIdea(props.workspaceId, id);
      if (!mounted) return;
      if (props.owner) {
        setDraft({ name: idea.name, description: idea.description, instructions: idea.instructions });
        setEditor({ id });
      } else {
        setViewing(idea);
      }
    } catch (err) {
      if (mounted) reportError(err, "ideas.detailFailed");
    } finally {
      setBusy(false);
    }
  }

  async function submit(event: SubmitEvent) {
    event.preventDefault();
    const target = editor();
    if (!target || busy()) return;
    const { name, description, instructions } = draft();
    if (!name.trim() || !description.trim() || !instructions.trim()) {
      setError("ideas.fieldsRequired");
      return;
    }
    setBusy(true);
    setError(null);
    try {
      await saveIdea(props.workspaceId, { name, description, instructions }, target.id);
      if (!mounted) return;
      setEditor(null);
      props.library.reload();
    } catch (err) {
      if (mounted) reportError(err, "ideas.saveFailed");
    } finally {
      setBusy(false);
    }
  }

  async function remove(idea: IdeaSummary) {
    const confirmed = await requestConfirm({
      title: t("feedback.confirmDeleteIdea"),
      message: t("ideas.deleteConfirm", { name: idea.name }),
      confirmLabel: t("ideas.delete"),
      cancelLabel: t("feedback.cancel"),
      danger: true,
    });
    if (!confirmed) return;
    setBusy(true);
    setError(null);
    try {
      await deleteIdea(props.workspaceId, idea.id);
      if (mounted) props.library.reload();
    } catch (err) {
      if (mounted) reportError(err, "ideas.deleteFailed");
    } finally {
      setBusy(false);
    }
  }

  return (
    <section class="qua-card" aria-labelledby="ideas-heading">
      <div class="qua-composer-row">
        <h2 id="ideas-heading">{t("ideas.title")}</h2>
        <Show when={props.owner && !editor()}>
          <button type="button" class="qua-action qua-primary" disabled={busy()} onClick={newIdea}>
            {t("ideas.new")}
          </button>
        </Show>
      </div>
      <Show when={props.library.loading}>
        <p class="qua-muted" role="status">{t("ideas.loading")}</p>
      </Show>
      <Show when={props.library.failed}>
        <p class="qua-alert qua-alert-warning" role="alert">{t("ideas.loadFailed")}</p>
        <div>
          <button type="button" class="qua-action" onClick={props.library.reload}>
            {t("ideas.reload")}
          </button>
        </div>
      </Show>
      <Show when={error()}>
        {(message) => <p class="qua-alert qua-alert-warning" role="alert">{t(message())}</p>}
      </Show>
      <Show when={props.owner && editor()}>
        <form class="qua-idea-editor" onSubmit={submit}>
          <For each={[["name", 80], ["description", 240]] as const}>
            {([field, limit]) => (
              <label class="qua-field">
                <span>{t(`ideas.${field}`)}</span>
                <input
                  class="qua-input"
                  value={draft()[field]}
                  required
                  maxLength={limit}
                  onInput={(event) => setDraft({ ...draft(), [field]: event.currentTarget.value })}
                />
              </label>
            )}
          </For>
          <label class="qua-field">
            <span>{t("ideas.instructions")}</span>
            <textarea
              class="qua-textarea"
              rows={6}
              value={draft().instructions}
              required
              maxLength={12000}
              onInput={(event) => setDraft({ ...draft(), instructions: event.currentTarget.value })}
            />
          </label>
          <div class="qua-composer-actions">
            <button type="submit" class="qua-action qua-primary" disabled={busy()}>
              {t("ideas.save")}
            </button>
            <button type="button" class="qua-action" disabled={busy()} onClick={() => setEditor(null)}>
              {t("ideas.close")}
            </button>
          </div>
        </form>
      </Show>
      <Show when={viewing()}>
        {(idea) => (
          <div class="qua-idea-editor">
            <div class="qua-composer-row">
              <h3>{idea().name}</h3>
              <button type="button" class="qua-action" onClick={() => setViewing(null)}>
                {t("ideas.close")}
              </button>
            </div>
            <p class="qua-idea-instructions">{idea().instructions}</p>
          </div>
        )}
      </Show>
      <For each={props.library.items}>
        {(idea) => (
          <div class="qua-composer-row">
            <div>
              <strong>{idea.name}</strong>
              <p class="qua-muted">{idea.description}</p>
            </div>
            <div class="qua-composer-actions">
              <button
                type="button"
                class="qua-action"
                disabled={busy() || !!editor()}
                onClick={() => void openIdea(idea.id)}
              >
                {t(props.owner ? "ideas.edit" : "ideas.view")}
              </button>
              <Show when={props.owner}>
                <button
                  type="button"
                  class="qua-action qua-danger-btn"
                  disabled={busy() || !!editor()}
                  onClick={() => void remove(idea)}
                >
                  {t("ideas.delete")}
                </button>
              </Show>
            </div>
          </div>
        )}
      </For>
      <Show when={!props.library.loading && !props.library.failed && props.library.items.length === 0 && !editor()}>
        <p class="qua-muted">{t("ideas.empty")}</p>
      </Show>
    </section>
  );
}
