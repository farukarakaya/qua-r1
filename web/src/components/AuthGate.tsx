// Copyright 2026 Tauric Research
// SPDX-License-Identifier: Apache-2.0

import { For, Show, createSignal, onMount } from "solid-js";
import { ApiError, checkEmail, devLogin, firebaseLogin } from "../lib/api.ts";
import { completeSignInLink, isEmailLinkUrl, sendSignInLink, storedEmail } from "../lib/firebase.ts";
import { errorLabel, t, type UiError } from "../lib/i18n.ts";
import type { LegalPage } from "../lib/router.ts";
import type { AuthConfig, AuthResponse } from "../lib/types.ts";
import { LanguageSwitcher } from "./LanguageSwitcher.tsx";

const LEGAL_PAGES: readonly LegalPage[] = ["privacy", "terms", "disclaimer"];

export function AuthGate(props: {
  authConfig: AuthConfig;
  pendingInviteToken: string | null;
  onAuthenticated: (auth: AuthResponse) => Promise<void> | void;
  onOpenLegal: (page: LegalPage) => void;
}) {
  const [subject, setSubject] = createSignal("alice");
  const [displayName, setDisplayName] = createSignal("Alice Analyst");
  const [email, setEmail] = createSignal("alice@example.com");
  const [submitting, setSubmitting] = createSignal(false);
  const [errorMsg, setErrorMsg] = createSignal<UiError | null>(null);

  const [linkEmail, setLinkEmail] = createSignal(storedEmail() ?? "");
  const [sentTo, setSentTo] = createSignal<string | null>(null);
  const [completing, setCompleting] = createSignal(false);
  const [needsEmail, setNeedsEmail] = createSignal(false);
  const [pendingLink, setPendingLink] = createSignal(isEmailLinkUrl(window.location.href));

  async function finishLink(address: string) {
    const cfg = props.authConfig.firebase;
    if (!cfg) return;
    setCompleting(true);
    setErrorMsg(null);
    try {
      const idToken = await completeSignInLink(cfg, address);
      await props.onAuthenticated(await firebaseLogin(idToken));
    } catch (err) {
      setErrorMsg(err instanceof ApiError ? err : "auth.linkFailed");
      setNeedsEmail(false);
      window.history.replaceState(null, "", window.location.pathname);
    } finally {
      setPendingLink(false);
      setCompleting(false);
    }
  }

  onMount(() => {
    if (!pendingLink()) return;
    const known = storedEmail();
    if (known) void finishLink(known);
    else setNeedsEmail(true);
  });

  async function submitEmail(ev: Event) {
    ev.preventDefault();
    const cfg = props.authConfig.firebase;
    const address = linkEmail().trim();
    if (!cfg || !address) return;
    if (needsEmail()) {
      await finishLink(address);
      return;
    }
    setSubmitting(true);
    setErrorMsg(null);
    try {
      await checkEmail(address);
      await sendSignInLink(cfg, address);
      setSentTo(address);
    } catch (err) {
      setErrorMsg(err instanceof ApiError ? err : "auth.sendFailed");
    } finally {
      setSubmitting(false);
    }
  }

  async function submitDevLogin(ev: Event) {
    ev.preventDefault();
    if (!subject().trim() || !displayName().trim()) {
      setErrorMsg("auth.fieldsRequired");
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
      setErrorMsg(err instanceof ApiError ? err : "auth.signInFailed");
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <main class="qua-signin-shell">
      <section class="qua-card qua-signin-showcase" aria-label={t("document.title")}>
        <div class="qua-brand">
          <span class="qua-mark" aria-hidden="true">Q</span>
          <span>{t("document.title")}</span>
        </div>
        <p class="qua-signin-lead">{t("auth.subtitle")}</p>
        <p class="qua-muted">{t("auth.valueStatement")}</p>
        <div class="qua-sample-card">
          <span class="qua-context">{t("auth.previewLabel")}</span>
          <strong>{t("auth.previewTitle")}</strong>
          <p class="qua-muted">{t("auth.previewExcerpt")}</p>
          <span class="qua-sample-sources">{t("auth.previewSource")}</span>
        </div>
        <p class="qua-muted qua-signin-disclaimer">{t("auth.disclaimer")}</p>
      </section>

      <section class="qua-card" aria-labelledby="qua-signin-title">
        <div class="qua-card-header">
          <h1 id="qua-signin-title">{t("auth.title")}</h1>
          <LanguageSwitcher />
        </div>

        <Show when={props.pendingInviteToken}>
          <div class="qua-alert">
            {t("auth.inviteHint")}
          </div>
        </Show>

        <Show when={props.authConfig.firebase}>
          <Show
            when={!completing() && !(pendingLink() && !needsEmail())}
            fallback={
              <p class="qua-muted" role="status">
                {t("auth.completing")}
              </p>
            }
          >
            <Show
              when={!sentTo()}
              fallback={
                <div class="qua-turns">
                  <p class="qua-alert" role="status">
                    {t("auth.linkSent", { email: sentTo() ?? "" })}
                  </p>
                  <button type="button" class="qua-action" onClick={() => setSentTo(null)}>
                    {t("auth.useAnotherEmail")}
                  </button>
                </div>
              }
            >
              <form onSubmit={submitEmail} class="qua-turns">
                <Show when={needsEmail()}>
                  <p class="qua-muted">{t("auth.confirmEmail")}</p>
                </Show>
                <div class="qua-field">
                  <label for="signin-email">{t("auth.emailLabel")}</label>
                  <input
                    id="signin-email"
                    class="qua-input"
                    type="email"
                    autocomplete="email"
                    value={linkEmail()}
                    onInput={(e) => setLinkEmail(e.currentTarget.value)}
                    required
                  />
                </div>
                <button type="submit" class="qua-action qua-primary" disabled={submitting()}>
                  {t(
                    needsEmail()
                      ? "auth.confirmLink"
                      : submitting()
                        ? "auth.sendingLink"
                        : "auth.sendLink",
                  )}
                </button>
              </form>
            </Show>
          </Show>
        </Show>

        <Show when={props.authConfig.dev_auth_enabled}>
          <form onSubmit={submitDevLogin} class="qua-turns">
            <div class="qua-field">
              <label for="dev-subject">{t("auth.subject")}</label>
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
              <label for="dev-name">{t("auth.displayName")}</label>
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
              <label for="dev-email">{t("auth.email")}</label>
              <input
                id="dev-email"
                class="qua-input"
                type="email"
                value={email()}
                onInput={(e) => setEmail(e.currentTarget.value)}
              />
            </div>
            <button type="submit" class="qua-action qua-primary" disabled={submitting()}>
              {t(submitting() ? "auth.signingIn" : "auth.devSignIn")}
            </button>
          </form>
        </Show>

        <Show when={errorMsg()}>
          <p class="qua-alert qua-alert-danger" role="alert">
            {errorLabel(errorMsg())}
          </p>
        </Show>

        <Show when={!props.authConfig.firebase && !props.authConfig.dev_auth_enabled}>
          <p class="qua-alert qua-alert-warning">
            {t("auth.noProvider")}
          </p>
        </Show>

        <nav class="qua-legal-links" aria-label={t("legal.nav")}>
          <For each={LEGAL_PAGES}>
            {(page) => (
              <button type="button" class="qua-link-btn" onClick={() => props.onOpenLegal(page)}>
                {t(`legal.${page}`)}
              </button>
            )}
          </For>
        </nav>
      </section>
    </main>
  );
}
