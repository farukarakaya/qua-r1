// Copyright 2026 Tauric Research
// SPDX-License-Identifier: Apache-2.0

import { createSignal } from "solid-js";

export type ToastTone = "info" | "success" | "error";

export interface ToastItem {
  id: number;
  message: string;
  tone: ToastTone;
}

export interface ConfirmOptions {
  title: string;
  message: string;
  confirmLabel: string;
  cancelLabel: string;
  danger?: boolean;
}

const MAX_TOASTS = 4;
let nextToastId = 1;
const timers = new Map<number, ReturnType<typeof setTimeout>>();

const [toasts, setToasts] = createSignal<ToastItem[]>([]);
const [confirmState, setConfirmState] = createSignal<ConfirmOptions | null>(null);
let pendingConfirmResolve: ((accepted: boolean) => void) | null = null;

export { toasts, confirmState };

export function dismissToast(id: number): void {
  const timer = timers.get(id);
  if (timer) {
    clearTimeout(timer);
    timers.delete(id);
  }
  setToasts((prev) => prev.filter((item) => item.id !== id));
}

export function pushToast(message: string, tone: ToastTone = "info"): number {
  const id = nextToastId++;
  setToasts((prev) => [...prev.slice(-(MAX_TOASTS - 1)), { id, message, tone }]);
  const ttl = tone === "error" ? 6000 : 4000;
  timers.set(
    id,
    setTimeout(() => dismissToast(id), ttl),
  );
  return id;
}

export function requestConfirm(options: ConfirmOptions): Promise<boolean> {
  if (pendingConfirmResolve) {
    pendingConfirmResolve(false);
    pendingConfirmResolve = null;
  }
  setConfirmState(options);
  return new Promise<boolean>((resolve) => {
    pendingConfirmResolve = resolve;
  });
}

export function resolveConfirm(accepted: boolean): void {
  const resolve = pendingConfirmResolve;
  pendingConfirmResolve = null;
  setConfirmState(null);
  resolve?.(accepted);
}
