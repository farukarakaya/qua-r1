// Copyright 2026 Tauric Research
// SPDX-License-Identifier: Apache-2.0

import { Show, createSignal } from "solid-js";
import { ApiError, devLogin, signInWithInvite } from "../lib/api.ts";
import type { AuthConfig, AuthResponse } from "../lib/types.ts";

export function AuthGate(props: {
  authConfig: AuthConfig;
  pendingInviteToken: string | null;
  onAuthenticated: (auth: AuthResponse) => Promise<void> | void;
}) {
  const [subject, setSubject] = createSignal("alice");
  const [displayName, setDisplayName] = createSignal("Alice Analyst");
  const [email, setEmail] = createSignal("alice@example.com");
  const [submitting, setSubmitting] = createSignal(false);
  const [errorMsg, setErrorMsg] = createSignal<string | null>(null);

  async function submitInviteSso(token: string) {
    setSubmitting(true);
    setErrorMsg(null);
    try {
      await signInWithInvite(token);
    } catch (err) {
      setErrorMsg(err instanceof ApiError ? err.message : "Could not start SSO sign-in.");
      setSubmitting(false);
    }
  }

  async function submitDevLogin(ev: Event) {
    ev.preventDefault();
    if (!subject().trim() || !displayName().trim()) {
      setErrorMsg("Enter both a user subject and display name.");
      return;
    }
    setSubmitting(true);
    setErrorMsg(null);
    try {
      const auth = await devLogin({
        subject: subject().trim(),
        display_name: displayName().trim(),
        email: email().trim() || null,
      });
      await props.onAuthenticated(auth);
    } catch (err) {
      setErrorMsg(err instanceof ApiError ? err.message : "Sign-in failed.");
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <main class="qua-center-shell">
      <section class="qua-card" aria-labelledby="qua-signin-title">
        <div class="qua-brand">
          <span class="qua-mark" aria-hidden="true">
            Q
          </span>
          <h1 id="qua-signin-title">Sign in to Qua</h1>
        </div>
        <p class="qua-muted">
          Multi-tenant research workspace for BIST equity and disclosure briefs.
        </p>

        <Show when={props.pendingInviteToken}>
          <div class="qua-alert">
            Sign in below to accept your workspace invitation.
          </div>
        </Show>

        <Show when={props.authConfig.oidc_enabled}>
          <Show
            when={props.pendingInviteToken}
            fallback={
              <a class="qua-action qua-primary" href="/api/v1/auth/login">
                Continue with SSO
              </a>
            }
          >
            {(token) => (
              <button
                type="button"
                class="qua-action qua-primary"
                disabled={submitting()}
                onClick={() => void submitInviteSso(token())}
              >
                {submitting() ? "Starting sign-in..." : "Continue with SSO"}
              </button>
            )}
          </Show>
        </Show>

        <Show when={props.authConfig.dev_auth_enabled}>
          <form onSubmit={submitDevLogin} class="qua-turns">
            <div class="qua-field">
              <label for="dev-subject">User subject</label>
              <input
                id="dev-subject"
                class="qua-input"
                type="text"
                value={subject()}
                onInput={(e) => setSubject(e.currentTarget.value)}
                required
              />
            </div>
            <div class="qua-field">
              <label for="dev-name">Display name</label>
              <input
                id="dev-name"
                class="qua-input"
                type="text"
                value={displayName()}
                onInput={(e) => setDisplayName(e.currentTarget.value)}
                required
              />
            </div>
            <div class="qua-field">
              <label for="dev-email">Email (optional)</label>
              <input
                id="dev-email"
                class="qua-input"
                type="email"
                value={email()}
                onInput={(e) => setEmail(e.currentTarget.value)}
              />
            </div>
            <button type="submit" class="qua-action qua-primary" disabled={submitting()}>
              {submitting() ? "Signing in..." : "Dev Sign In"}
            </button>
          </form>
        </Show>

        <Show when={errorMsg()}>
          <p class="qua-alert qua-alert-danger" role="alert">
            {errorMsg()}
          </p>
        </Show>

        <Show when={!props.authConfig.oidc_enabled && !props.authConfig.dev_auth_enabled}>
          <p class="qua-alert qua-alert-warning">
            No sign-in provider is configured for this deployment.
          </p>
        </Show>
      </section>
    </main>
  );
}
