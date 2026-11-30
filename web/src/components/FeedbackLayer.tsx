// Copyright 2026 Tauric Research
// SPDX-License-Identifier: Apache-2.0

import { For, Show, createEffect } from "solid-js";
import { confirmState, dismissToast, resolveConfirm, toasts } from "../lib/feedback.ts";
import { t } from "../lib/i18n.ts";
import { CloseIcon } from "./Icons.tsx";

export function FeedbackLayer() {
  let dialogRef: HTMLDialogElement | undefined;

  createEffect(() => {
    const req = confirmState();
    if (!dialogRef) return;
    if (req && !dialogRef.open) {
      dialogRef.showModal();
    } else if (!req && dialogRef.open) {
      dialogRef.close();
    }
  });

  return (
    <>
      <div class="qua-toasts" aria-live="polite" aria-atomic="false">
        <For each={toasts()}>
          {(toast) => (
            <div
              class="qua-toast"
              classList={{
                "qua-toast-success": toast.tone === "success",
                "qua-toast-error": toast.tone === "error",
              }}
              role={toast.tone === "error" ? "alert" : "status"}
            >
              <span>{toast.message}</span>
              <button
                type="button"
                class="qua-toast-close"
                aria-label={t("feedback.dismiss")}
                onClick={() => dismissToast(toast.id)}
              >
                <CloseIcon />
              </button>
            </div>
          )}
        </For>
      </div>

      <dialog
        ref={dialogRef}
        class="qua-confirm-dialog"
        aria-labelledby="qua-confirm-title"
        onCancel={(e) => {
          e.preventDefault();
          resolveConfirm(false);
        }}
      >
        <Show when={confirmState()}>
          {(req) => (
            <div class="qua-confirm-body">
              <h2 id="qua-confirm-title">{req().title}</h2>
              <p class="qua-muted">{req().message}</p>
              <div class="qua-confirm-actions">
                <button type="button" class="qua-action" onClick={() => resolveConfirm(false)}>
                  {req().cancelLabel}
                </button>
                <button
                  type="button"
                  class="qua-action"
                  classList={{
                    "qua-danger-btn": !!req().danger,
                    "qua-primary": !req().danger,
                  }}
                  onClick={() => resolveConfirm(true)}
                >
                  {req().confirmLabel}
                </button>
              </div>
            </div>
          )}
        </Show>
      </dialog>
    </>
  );
}
