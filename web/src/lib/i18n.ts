// Copyright 2026 Tauric Research
// SPDX-License-Identifier: Apache-2.0

import { createSignal } from "solid-js";
import { en, tr, type MessageKey } from "./messages.ts";

export type Locale = "en" | "tr";
export const LOCALE_STORAGE_KEY = "qua_locale";

function matchLocale(value: string | null | undefined): Locale | undefined {
  const normalized = value?.trim().toLowerCase();
  if (normalized === "tr" || normalized?.startsWith("tr-")) return "tr";
  if (normalized === "en" || normalized?.startsWith("en-")) return "en";
}

export function resolveLocale(
  stored: string | null | undefined,
  browserLanguages?: readonly string[],
): Locale {
  const preference = matchLocale(stored);
  if (preference) return preference;

  const languages = browserLanguages ?? globalThis.navigator?.languages ?? [globalThis.navigator?.language];
  for (const language of languages) {
    const match = matchLocale(language);
    if (match) return match;
  }
  return "en";
}

function detectInitialLocale(): Locale {
  let stored: string | null | undefined;
  try {
    stored = globalThis.localStorage?.getItem(LOCALE_STORAGE_KEY);
  } catch {
    // Storage can be blocked by the browser.
  }
  return resolveLocale(stored);
}

const [locale, setLocaleSignal] = createSignal<Locale>(detectInitialLocale());
export { locale };

export function syncDocumentLocale(loc: Locale) {
  if (typeof document !== "undefined") {
    document.documentElement.lang = loc;
    document.title = (loc === "tr" ? tr : en)["document.title"];
  }
}

export function setLocale(next: Locale) {
  setLocaleSignal(next);
  try {
    globalThis.localStorage?.setItem(LOCALE_STORAGE_KEY, next);
  } catch {
    // The in-memory preference still applies.
  }
  syncDocumentLocale(next);
}

export function t(key: MessageKey, params?: Record<string, string | number>): string {
  const message = (locale() === "tr" ? tr : en)[key];
  return params
    ? message.replace(/\{(\w+)\}/g, (token, name: string) => String(params[name] ?? token))
    : message;
}

export type UiError = Error | MessageKey;

export function errorLabel(error: UiError | null): string | null {
  return error instanceof Error ? error.message : error && t(error);
}

const intlLocale = () => (locale() === "tr" ? "tr-TR" : "en-US");

export function formatNumber(value: number): string {
  return value.toLocaleString(intlLocale());
}

export function formatDateTime(iso: string): string {
  const loc = intlLocale();
  const date = new Date(iso);
  if (Number.isNaN(date.valueOf())) return iso;
  if (/^\d{4}-\d{2}-\d{2}$/.test(iso)) {
    return date.toLocaleDateString(loc, { timeZone: "UTC" });
  }
  return date.toLocaleString(loc);
}

export function formatTime(iso: string): string {
  const loc = intlLocale();
  const date = new Date(iso);
  return Number.isNaN(date.valueOf()) ? iso : date.toLocaleTimeString(loc);
}

function enumLabel(namespace: string, value: string): string | undefined {
  const key = `${namespace}.${value}`;
  return Object.hasOwn(en, key) ? t(key as MessageKey) : undefined;
}

const readable = (value: string) => value.replace(/[_-]+/g, " ").trim();

export const statusLabel = (status: string) => enumLabel("status", status) ?? readable(status);
export const roleLabel = (role: string) => enumLabel("role", role) ?? readable(role);
export const modeLabel = (mode: string) => enumLabel("mode", mode) ?? readable(mode);
export const phaseLabel = (phase: string) => enumLabel("phase", phase) ?? statusLabel(phase);
export const planStatusLabel = (status: string) => enumLabel("plan", status) ?? statusLabel(status);
export const auditActionLabel = (action: string) => enumLabel("audit.action", action) ?? readable(action);
export const auditTargetLabel = (target: string) => enumLabel("audit.target", target) ?? readable(target);
