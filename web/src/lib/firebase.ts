// Copyright 2026 Tauric Research
// SPDX-License-Identifier: Apache-2.0

import type { FirebaseConfig } from "./types.ts";

const EMAIL_KEY = "qua.signin.email";

// The Firebase SDK is loaded on demand so the signed-in app does not ship it.
async function firebaseAuth(cfg: FirebaseConfig) {
  const [{ getApps, initializeApp }, auth] = await Promise.all([
    import("firebase/app"),
    import("firebase/auth"),
  ]);
  const app =
    getApps()[0] ??
    initializeApp({ apiKey: cfg.api_key, authDomain: cfg.auth_domain, projectId: cfg.project_id });
  return { sdk: auth, auth: auth.getAuth(app) };
}

export function isEmailLinkUrl(href: string): boolean {
  const params = new URL(href).searchParams;
  return params.get("mode") === "signIn" && params.has("oobCode");
}

export function storedEmail(): string | null {
  try {
    return window.localStorage.getItem(EMAIL_KEY);
  } catch {
    return null;
  }
}

export async function sendSignInLink(cfg: FirebaseConfig, email: string): Promise<void> {
  const { sdk, auth } = await firebaseAuth(cfg);
  // Returning to the current path keeps an invite route intact after the link is opened.
  await sdk.sendSignInLinkToEmail(auth, email, {
    url: `${window.location.origin}${window.location.pathname}`,
    handleCodeInApp: true,
  });
  try {
    window.localStorage.setItem(EMAIL_KEY, email);
  } catch {
    // Blocked storage still allows email-link sign-in with confirmation.
  }
}

// Completes the emailed link and returns a Firebase ID token for the backend to verify.
export async function completeSignInLink(cfg: FirebaseConfig, email: string): Promise<string> {
  const { sdk, auth } = await firebaseAuth(cfg);
  const cred = await sdk.signInWithEmailLink(auth, email, window.location.href);
  const idToken = await cred.user.getIdToken();
  await sdk.signOut(auth);
  try {
    window.localStorage.removeItem(EMAIL_KEY);
  } catch {
    // Ignore blocked storage.
  }
  window.history.replaceState(null, "", window.location.pathname);
  return idToken;
}
