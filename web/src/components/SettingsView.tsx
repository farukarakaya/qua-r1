// Copyright 2026 Tauric Research
// SPDX-License-Identifier: Apache-2.0

import { For, Show, createEffect, createSignal } from "solid-js";
import {
  ApiError,
  createInvite,
  getAudit,
  getUsage,
  listMembers,
  revokeMember,
} from "../lib/api.ts";
import { pushToast, requestConfirm } from "../lib/feedback.ts";
import {
  auditActionLabel,
  auditTargetLabel,
  errorLabel,
  formatDateTime,
  formatNumber,
  roleLabel,
  t,
  type UiError,
} from "../lib/i18n.ts";
import type {
  AuditEvent,
  IdeaLibrary,
  InviteResponse,
  MemberRecord,
  UsageSummary,
  Workspace,
} from "../lib/types.ts";
import { IdeasSettings } from "./IdeasSettings.tsx";
import { LoadingSkeleton } from "./RunProgress.tsx";

export function SettingsView(props: {
  workspace: Workspace;
  currentUserId: string;
  ideaLibrary: IdeaLibrary;
  onBack: () => void;
  onSelfRevoked: () => Promise<void>;
  onUnauthorized: () => void;
}) {
  const [members, setMembers] = createSignal<MemberRecord[]>([]);
  const [usage, setUsage] = createSignal<UsageSummary | null>(null);
  const [audit, setAudit] = createSignal<AuditEvent[]>([]);
  const [loading, setLoading] = createSignal(true);
  const [errorMsg, setErrorMsg] = createSignal<UiError | null>(null);

  const [inviteRole, setInviteRole] = createSignal<"member" | "owner">("member");
  const [emailHint, setEmailHint] = createSignal("");
  const [expiresHours, setExpiresHours] = createSignal("72");
  const [inviting, setInviting] = createSignal(false);
  const [createdInvite, setCreatedInvite] = createSignal<InviteResponse | null>(null);
  const [copied, setCopied] = createSignal(false);
  const [revokingId, setRevokingId] = createSignal<string | null>(null);
  let loadGen = 0;

  async function loadAll() {
    const gen = ++loadGen;
    setLoading(true);
    setErrorMsg(null);
    const wid = props.workspace.id;
    const role = props.workspace.role;
    try {
      const m = await listMembers(wid);
      if (gen !== loadGen) {
        return;
      }
      setMembers(m);
      if (role === "owner") {
        const [u, a] = await Promise.all([getUsage(wid), getAudit(wid)]);
        if (gen !== loadGen) {
          return;
        }
        setUsage(u);
        setAudit(a);
      } else {
        setUsage(null);
        setAudit([]);
      }
    } catch (err) {
      if (gen !== loadGen) {
        return;
      }
      if (err instanceof ApiError && err.status === 401) {
        props.onUnauthorized();
        return;
      }
      setErrorMsg(err instanceof ApiError ? err : "settings.loadFailed");
    } finally {
      if (gen === loadGen) {
        setLoading(false);
      }
    }
  }

  createEffect(() => {
    void props.workspace.id;
    void props.workspace.role;
    setCreatedInvite(null);
    void loadAll();
  });

  async function onCreateInvite(ev: Event) {
    ev.preventDefault();
    const parsedHours = Number.parseInt(expiresHours().trim(), 10);
    if (!Number.isFinite(parsedHours) || parsedHours < 1 || parsedHours > 720) {
      setErrorMsg("settings.expirationRange");
      return;
    }
    setInviting(true);
    setErrorMsg(null);
    setCopied(false);
    try {
      const inv = await createInvite(props.workspace.id, {
        role: inviteRole(),
        email_hint: emailHint().trim() || null,
        expires_hours: parsedHours,
      });
      setCreatedInvite(inv);
      setEmailHint("");
      await loadAll();
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) {
        props.onUnauthorized();
        return;
      }
      setErrorMsg(err instanceof ApiError ? err : "settings.inviteFailed");
    } finally {
      setInviting(false);
    }
  }

  async function onRevoke(member: MemberRecord) {
    const label = member.display_name || member.email || member.user_id;
    const confirmed = await requestConfirm({
      title: t("feedback.confirmRevokeMember"),
      message: t("settings.revokeConfirm", { name: label }),
      confirmLabel: t("settings.revoke"),
      cancelLabel: t("feedback.cancel"),
      danger: true,
    });
    if (!confirmed) {
      return;
    }
    setRevokingId(member.user_id);
    setErrorMsg(null);
    try {
      await revokeMember(props.workspace.id, member.user_id);
      if (member.user_id === props.currentUserId) {
        await props.onSelfRevoked();
        return;
      }
      await loadAll();
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) {
        props.onUnauthorized();
        return;
      }
      setErrorMsg(err instanceof ApiError ? err : "settings.revokeFailed");
    } finally {
      setRevokingId(null);
    }
  }

  function inviteUrl(token: string): string {
    return `${window.location.origin}/invite/${encodeURIComponent(token)}`;
  }

  async function copyInvite(token: string) {
    const link = inviteUrl(token);
    try {
      await navigator.clipboard.writeText(link);
      setCopied(true);
      pushToast(t("toast.copied"), "success");
    } catch {
      setCopied(false);
    }
  }

  const pctUsed = () => {
    const u = usage();
    if (!u || u.budget_limit <= 0) {
      return 0;
    }
    return Math.min(100, Math.round(((u.used + u.reserved) / u.budget_limit) * 100));
  };

  return (
    <div class="qua-main">
      <div class="qua-heading">
        <div>
          <p class="qua-context">{t("settings.context")}</p>
          <h1>{props.workspace.name}</h1>
        </div>
        <button type="button" class="qua-action" onClick={props.onBack}>
          {t("settings.back")}
        </button>
      </div>

      <Show when={props.workspace.id} keyed>
        {(workspaceId) => (
          <IdeasSettings
            workspaceId={workspaceId}
            owner={props.workspace.role === "owner"}
            library={props.ideaLibrary}
            onUnauthorized={props.onUnauthorized}
          />
        )}
      </Show>

      <Show when={errorMsg()}>
        <p class="qua-alert qua-alert-danger" role="alert">
          {errorLabel(errorMsg())}
        </p>
      </Show>

      <Show when={loading()}>
        <LoadingSkeleton lines={3} label={t("settings.loading")} />
      </Show>

      <Show when={props.workspace.role === "owner" && usage()}>
        {(u) => (
          <section class="qua-card" aria-labelledby="usage-heading">
            <h2 id="usage-heading">
              {t("settings.usage", { unit: u().unit === "tokens" ? t("settings.tokens") : u().unit })}
            </h2>
            <dl class="qua-metrics">
              <div>
                <dt>{t("settings.budget")}</dt>
                <dd>{formatNumber(u().budget_limit)}</dd>
              </div>
              <div>
                <dt>{t("settings.used")}</dt>
                <dd>{formatNumber(u().used)}</dd>
              </div>
              <div>
                <dt>{t("settings.reserved")}</dt>
                <dd>{formatNumber(u().reserved)}</dd>
              </div>
              <div>
                <dt>{t("settings.remaining")}</dt>
                <dd>{formatNumber(u().remaining)}</dd>
              </div>
            </dl>
            <div class="qua-meter" role="progressbar" aria-valuenow={pctUsed()} aria-valuemin={0} aria-valuemax={100}>
              <div class="qua-meter-fill" style={{ width: `${pctUsed()}%` }} />
            </div>
          </section>
        )}
      </Show>

      <section class="qua-card" aria-labelledby="members-heading">
        <h2 id="members-heading">{t("settings.members")}</h2>
        <div class="qua-table-wrap">
          <table class="qua-table">
            <thead>
              <tr>
                <th>{t("settings.name")}</th>
                <th>{t("settings.email")}</th>
                <th>{t("settings.role")}</th>
                <th>{t("settings.status")}</th>
                <Show when={props.workspace.role === "owner"}>
                  <th>{t("settings.action")}</th>
                </Show>
              </tr>
            </thead>
            <tbody>
              <For each={members()}>
                {(m) => (
                  <tr>
                    <td>{m.display_name}</td>
                    <td>{m.email || "-"}</td>
                    <td>{roleLabel(m.role)}</td>
                    <td>{t(m.active ? "settings.active" : "settings.revoked")}</td>
                    <Show when={props.workspace.role === "owner"}>
                      <td>
                        <Show when={m.active} fallback={<span class="qua-muted">-</span>}>
                          <button
                            type="button"
                            class="qua-action qua-danger-btn"
                            disabled={revokingId() === m.user_id}
                            onClick={() => void onRevoke(m)}
                          >
                            {t(revokingId() === m.user_id ? "settings.revoking" : "settings.revoke")}
                          </button>
                        </Show>
                      </td>
                    </Show>
                  </tr>
                )}
              </For>
            </tbody>
          </table>
        </div>
      </section>

      <Show when={props.workspace.role === "owner"}>
        <section class="qua-card" aria-labelledby="invite-heading">
          <h2 id="invite-heading">{t("settings.invite")}</h2>
          <form onSubmit={onCreateInvite} class="qua-turns">
            <div class="qua-composer-row">
              <label class="qua-field">
                <span>{t("settings.role")}</span>
                <select
                  class="qua-select"
                  value={inviteRole()}
                  onChange={(e) => setInviteRole(e.currentTarget.value as "member" | "owner")}
                >
                  <option value="member">{roleLabel("member")}</option>
                  <option value="owner">{roleLabel("owner")}</option>
                </select>
              </label>
              <label class="qua-field">
                <span>{t("settings.emailHint")}</span>
                <input
                  class="qua-input"
                  type="email"
                  value={emailHint()}
                  onInput={(e) => setEmailHint(e.currentTarget.value)}
                  placeholder={t("settings.emailPlaceholder")}
                />
              </label>
              <label class="qua-field">
                <span>{t("settings.expires")}</span>
                <input
                  class="qua-input"
                  type="number"
                  min={1}
                  max={720}
                  value={expiresHours()}
                  onInput={(e) => setExpiresHours(e.currentTarget.value)}
                />
              </label>
            </div>
            <div>
              <button type="submit" class="qua-action qua-primary" disabled={inviting()}>
                {t(inviting() ? "settings.creating" : "settings.createInvite")}
              </button>
            </div>
          </form>

          <Show when={createdInvite()}>
            {(inv) => (
              <div class="qua-alert" aria-live="polite">
                <p>{t("settings.shareInvite")}</p>
                <input
                  class="qua-input"
                  type="text"
                  readonly
                  aria-label={t("settings.inviteLink")}
                  value={inviteUrl(inv().token)}
                />
                <div class="qua-composer-row">
                  <button
                    type="button"
                    class="qua-action"
                    onClick={() => void copyInvite(inv().token)}
                  >
                    {t(copied() ? "settings.copied" : "settings.copyInvite")}
                  </button>
                </div>
              </div>
            )}
          </Show>
        </section>

        <section class="qua-card" aria-labelledby="audit-heading">
          <h2 id="audit-heading">{t("settings.audit")}</h2>
          <Show when={audit().length > 0} fallback={<p class="qua-muted">{t("settings.noAudit")}</p>}>
            <div class="qua-table-wrap">
              <table class="qua-table">
                <thead>
                  <tr>
                    <th>{t("settings.action")}</th>
                    <th>{t("settings.target")}</th>
                    <th>{t("settings.when")}</th>
                  </tr>
                </thead>
                <tbody>
                  <For each={audit()}>
                    {(ev) => (
                      <tr>
                        <td>{auditActionLabel(ev.action)}</td>
                        <td>
                          {auditTargetLabel(ev.target_type)} ({ev.target_id.slice(0, 8)})
                        </td>
                        <td>{formatDateTime(ev.created_at)}</td>
                      </tr>
                    )}
                  </For>
                </tbody>
              </table>
            </div>
          </Show>
        </section>
      </Show>
    </div>
  );
}
