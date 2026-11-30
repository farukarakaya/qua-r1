// Copyright 2026 Tauric Research
// SPDX-License-Identifier: Apache-2.0

import { Show, createEffect, createSignal, onCleanup } from "solid-js";
import { ApiError, acceptInvite } from "../lib/api.ts";
import { errorLabel, t, type UiError } from "../lib/i18n.ts";
import { LanguageSwitcher } from "./LanguageSwitcher.tsx";

export function InviteAcceptView(props: {
  token: string;
  onAccepted: (workspaceId: string) => Promise<void>;
  onGoHome: () => void;
}) {
  const [status, setStatus] = createSignal<"working" | "error">("working");
  const [message, setMessage] = createSignal<UiError>("invite.validating");

  createEffect(() => {
    const token = props.token;
    let active = true;
    onCleanup(() => {
      active = false;
    });
    setStatus("working");
    setMessage("invite.accepting");
    void acceptInvite(token)
      .then(async (res) => {
        if (!active) {
          return;
        }
        await props.onAccepted(res.workspace_id);
      })
      .catch((err) => {
        if (!active) {
          return;
        }
        setStatus("error");
        setMessage(err instanceof ApiError ? err : "invite.acceptFailed");
      });
  });

  return (
    <main class="qua-center-shell">
      <section class="qua-card" aria-labelledby="qua-invite-title">
        <div class="qua-card-header">
          <h1 id="qua-invite-title">{t("invite.title")}</h1>
          <LanguageSwitcher />
        </div>
        <p class={status() === "error" ? "qua-alert qua-alert-danger" : "qua-muted"}>
          {errorLabel(message())}
        </p>
        <Show when={status() === "error"}>
          <button type="button" class="qua-action" onClick={props.onGoHome}>
            {t("invite.return")}
          </button>
        </Show>
      </section>
    </main>
  );
}
