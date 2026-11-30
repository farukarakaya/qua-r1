// Copyright 2026 Tauric Research
// SPDX-License-Identifier: Apache-2.0

import { For, Show } from "solid-js";
import { t } from "../lib/i18n.ts";
import type { IdeaLibrary } from "../lib/types.ts";

export function IdeaPicker(props: {
  library: IdeaLibrary;
  selectedId: string | null;
  onSelect: (id: string | null) => void;
  disabled: boolean;
}) {
  let dialog: HTMLDialogElement | undefined;
  const selected = () => props.library.items.find((idea) => idea.id === props.selectedId);
  const label = () => {
    const idea = selected();
    return idea ? t("ideas.selected", { name: idea.name }) : t("ideas.title");
  };

  function select(id: string | null) {
    props.onSelect(id);
    dialog?.close();
  }

  return (
    <>
      <button
        type="button"
        class="qua-action qua-idea-trigger"
        classList={{ "qua-idea-selected": props.selectedId !== null }}
        aria-label={label()}
        aria-haspopup="dialog"
        title={label()}
        disabled={props.disabled}
        onClick={() => {
          dialog?.showModal();
          props.library.reload();
        }}
      >
        <span>{selected()?.name ?? t("ideas.title")}</span>
      </button>
      <dialog ref={dialog} class="qua-idea-dialog" aria-label={t("ideas.title")}>
        <div class="qua-idea-dialog-body">
          <div class="qua-composer-row">
            <h2>{t("ideas.title")}</h2>
            <button type="button" class="qua-action" onClick={() => dialog?.close()}>
              {t("ideas.close")}
            </button>
          </div>
          <Show when={props.library.loading}>
            <p class="qua-muted" role="status">{t("ideas.loading")}</p>
          </Show>
          <Show when={props.library.failed}>
            <p class="qua-alert qua-alert-warning" role="alert">{t("ideas.loadFailed")}</p>
            <button type="button" class="qua-action" onClick={props.library.reload}>
              {t("ideas.reload")}
            </button>
          </Show>
          <Show when={props.selectedId || props.library.items.length > 0}>
            <button
              type="button"
              class="qua-action qua-idea-option"
              aria-pressed={props.selectedId === null}
              onClick={() => select(null)}
            >
              {t("ideas.noSelection")}
            </button>
          </Show>
          <For each={props.library.items}>
            {(idea) => (
              <button
                type="button"
                class="qua-action qua-idea-option"
                aria-pressed={props.selectedId === idea.id}
                onClick={() => select(idea.id)}
              >
                <strong>{idea.name}</strong>
                <span class="qua-muted">{idea.description}</span>
              </button>
            )}
          </For>
          <Show
            when={!props.library.loading && !props.library.failed && props.library.items.length === 0}
          >
            <p class="qua-muted">{t("ideas.emptyPicker")}</p>
          </Show>
        </div>
      </dialog>
    </>
  );
}
