// Copyright 2026 Tauric Research
// SPDX-License-Identifier: Apache-2.0

export type LegalPage = "privacy" | "terms" | "disclaimer";

const LEGAL_PAGES = new Set<string>(["privacy", "terms", "disclaimer"]);

export type AppRoute =
  | { kind: "home" }
  | { kind: "legal"; page: LegalPage }
  | { kind: "invite"; token: string }
  | { kind: "workspace"; workspaceId: string }
  | { kind: "session"; workspaceId: string; sessionId: string }
  | { kind: "settings"; workspaceId: string };

export function parseRoute(pathname: string): AppRoute {
  const clean = pathname.replace(/\/+$/, "") || "/";
  let parts: string[];
  try {
    parts = clean.split("/").filter(Boolean).map(decodeURIComponent);
  } catch {
    return { kind: "home" };
  }
  if (parts.length === 1 && LEGAL_PAGES.has(parts[0])) {
    return { kind: "legal", page: parts[0] as LegalPage };
  }
  if (parts.length === 2 && parts[0] === "invite") {
    return { kind: "invite", token: parts[1] };
  }
  if (parts.length >= 2 && parts[0] === "w") {
    const workspaceId = parts[1];
    if (parts.length === 2) {
      return { kind: "workspace", workspaceId };
    }
    if (parts.length === 3 && parts[2] === "settings") {
      return { kind: "settings", workspaceId };
    }
    if (parts.length === 4 && parts[2] === "sessions") {
      return { kind: "session", workspaceId, sessionId: parts[3] };
    }
    return { kind: "workspace", workspaceId };
  }
  return { kind: "home" };
}

export function routeToPath(route: AppRoute): string {
  switch (route.kind) {
    case "home":
      return "/";
    case "legal":
      return `/${route.page}`;
    case "invite":
      return `/invite/${encodeURIComponent(route.token)}`;
    case "workspace":
      return `/w/${encodeURIComponent(route.workspaceId)}`;
    case "session":
      return `/w/${encodeURIComponent(route.workspaceId)}/sessions/${encodeURIComponent(route.sessionId)}`;
    case "settings":
      return `/w/${encodeURIComponent(route.workspaceId)}/settings`;
  }
}

export function navigateTo(route: AppRoute, replace = false): string {
  const target = routeToPath(route);
  if (window.location.pathname !== target) {
    if (replace) {
      window.history.replaceState(null, "", target);
    } else {
      window.history.pushState(null, "", target);
    }
  }
  return target;
}
