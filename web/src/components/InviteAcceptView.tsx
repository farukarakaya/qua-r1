// Copyright 2026 Tauric Research
// SPDX-License-Identifier: Apache-2.0

import { Show, createEffect, createSignal, onCleanup } from "solid-js";
import { ApiError, acceptInvite } from "../lib/api.ts";

export function InviteAcceptView(props: {
  token: string;
  onAccepted: (workspaceId: string) => Promise<void>;
  onGoHome: () => void;
}) {
  const [status, setStatus] = createSignal<"working" | "error">("working");
  const [message, setMessage] = createSignal("Validating invitation...");

  createEffect(() => {
    const token = props.token;
    let active = true;
    onCleanup(() => {
      active = false;
    });
    setStatus("working");
    setMessage("Accepting workspace invitation...");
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
        if (err instanceof ApiError) {
          setMessage(err.message);
        } else {
          setMessage("Could not accept invitation.");
        }
      });
  });

  return (
    <main class="qua-center-shell">
      <section class="qua-card" aria-labelledby="qua-invite-title">
        <h1 id="qua-invite-title">Workspace invitation</h1>
        <p class={status() === "error" ? "qua-alert qua-alert-danger" : "qua-muted"}>{message()}</p>
        <Show when={status() === "error"}>
          <button type="button" class="qua-action" onClick={props.onGoHome}>
            Return to workspaces
          </button>
        </Show>
      </section>
    </main>
  );
}
