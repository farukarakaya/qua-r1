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
import type {
  AuditEvent,
  InviteResponse,
  MemberRecord,
  UsageSummary,
  Workspace,
} from "../lib/types.ts";

export function SettingsView(props: {
  workspace: Workspace;
  currentUserId: string;
  onBack: () => void;
  onSelfRevoked: () => Promise<void>;
  onUnauthorized: () => void;
}) {
  const [members, setMembers] = createSignal<MemberRecord[]>([]);
  const [usage, setUsage] = createSignal<UsageSummary | null>(null);
  const [audit, setAudit] = createSignal<AuditEvent[]>([]);
  const [loading, setLoading] = createSignal(true);
  const [errorMsg, setErrorMsg] = createSignal<string | null>(null);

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
      setErrorMsg(err instanceof ApiError ? err.message : "Failed to load workspace settings.");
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
      setErrorMsg("Expiration hours must be between 1 and 720.");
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
      setErrorMsg(err instanceof ApiError ? err.message : "Could not create invite.");
    } finally {
      setInviting(false);
    }
  }

  async function onRevoke(member: MemberRecord) {
    const label = member.display_name || member.email || member.user_id;
    if (!window.confirm(`Revoke access for ${label}?`)) {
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
      setErrorMsg(err instanceof ApiError ? err.message : "Could not revoke member.");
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
          <p class="qua-context">WORKSPACE SETTINGS</p>
          <h1>{props.workspace.name}</h1>
        </div>
        <button type="button" class="qua-action" onClick={props.onBack}>
          Back to research
        </button>
      </div>

      <Show when={errorMsg()}>
        <p class="qua-alert qua-alert-danger" role="alert">
          {errorMsg()}
        </p>
      </Show>

      <Show when={loading()}>
        <p class="qua-muted">Loading settings...</p>
      </Show>

      <Show when={props.workspace.role === "owner" && usage()}>
        {(u) => (
          <section class="qua-card" aria-labelledby="usage-heading">
            <h2 id="usage-heading">Period usage ({u().unit})</h2>
            <dl class="qua-metrics">
              <div>
                <dt>Budget limit</dt>
                <dd>{u().budget_limit.toLocaleString()}</dd>
              </div>
              <div>
                <dt>Used</dt>
                <dd>{u().used.toLocaleString()}</dd>
              </div>
              <div>
                <dt>Reserved</dt>
                <dd>{u().reserved.toLocaleString()}</dd>
              </div>
              <div>
                <dt>Remaining</dt>
                <dd>{u().remaining.toLocaleString()}</dd>
              </div>
            </dl>
            <div class="qua-meter" role="progressbar" aria-valuenow={pctUsed()} aria-valuemin={0} aria-valuemax={100}>
              <div class="qua-meter-fill" style={{ width: `${pctUsed()}%` }} />
            </div>
          </section>
        )}
      </Show>

      <section class="qua-card" aria-labelledby="members-heading">
        <h2 id="members-heading">Workspace members</h2>
        <div class="qua-table-wrap">
          <table class="qua-table">
            <thead>
              <tr>
                <th>Name</th>
                <th>Email</th>
                <th>Role</th>
                <th>Status</th>
                <Show when={props.workspace.role === "owner"}>
                  <th>Action</th>
                </Show>
              </tr>
            </thead>
            <tbody>
              <For each={members()}>
                {(m) => (
                  <tr>
                    <td>{m.display_name}</td>
                    <td>{m.email || "-"}</td>
                    <td>{m.role}</td>
                    <td>{m.active ? "Active" : "Revoked"}</td>
                    <Show when={props.workspace.role === "owner"}>
                      <td>
                        <Show when={m.active} fallback={<span class="qua-muted">-</span>}>
                          <button
                            type="button"
                            class="qua-action qua-danger-btn"
                            disabled={revokingId() === m.user_id}
                            onClick={() => void onRevoke(m)}
                          >
                            {revokingId() === m.user_id ? "Revoking..." : "Revoke"}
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
          <h2 id="invite-heading">Invite teammate</h2>
          <form onSubmit={onCreateInvite} class="qua-turns">
            <div class="qua-composer-row">
              <label class="qua-field">
                <span>Role</span>
                <select
                  class="qua-select"
                  value={inviteRole()}
                  onChange={(e) => setInviteRole(e.currentTarget.value as "member" | "owner")}
                >
                  <option value="member">Member</option>
                  <option value="owner">Owner</option>
                </select>
              </label>
              <label class="qua-field">
                <span>Email hint (optional)</span>
                <input
                  class="qua-input"
                  type="email"
                  value={emailHint()}
                  onInput={(e) => setEmailHint(e.currentTarget.value)}
                  placeholder="teammate@firm.com"
                />
              </label>
              <label class="qua-field">
                <span>Expires (hours)</span>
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
                {inviting() ? "Creating..." : "Create invite link"}
              </button>
            </div>
          </form>

          <Show when={createdInvite()}>
            {(inv) => (
              <div class="qua-alert" aria-live="polite">
                <p>Share this one-time invitation link:</p>
                <input
                  class="qua-input"
                  type="text"
                  readonly
                  aria-label="Invite link"
                  value={inviteUrl(inv().token)}
                />
                <div class="qua-composer-row">
                  <button
                    type="button"
                    class="qua-action"
                    onClick={() => void copyInvite(inv().token)}
                  >
                    {copied() ? "Copied link" : "Copy invite link"}
                  </button>
                </div>
              </div>
            )}
          </Show>
        </section>

        <section class="qua-card" aria-labelledby="audit-heading">
          <h2 id="audit-heading">Audit log</h2>
          <Show when={audit().length > 0} fallback={<p class="qua-muted">No audit events recorded.</p>}>
            <div class="qua-table-wrap">
              <table class="qua-table">
                <thead>
                  <tr>
                    <th>Action</th>
                    <th>Target</th>
                    <th>When</th>
                  </tr>
                </thead>
                <tbody>
                  <For each={audit()}>
                    {(ev) => (
                      <tr>
                        <td>{ev.action}</td>
                        <td>
                          {ev.target_type} ({ev.target_id.slice(0, 8)})
                        </td>
                        <td>{new Date(ev.created_at).toLocaleString()}</td>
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
