// Copyright 2026 Tauric Research
// SPDX-License-Identifier: Apache-2.0

import { For, Match, Show, Switch, createMemo, createSignal, onCleanup } from "solid-js";
import { phaseLabel, planStatusLabel, statusLabel, t } from "../lib/i18n.ts";
import type { PlanItemData } from "../lib/types.ts";
import { AlertIcon, CheckIcon, ClockIcon, DotIcon, SpinnerIcon } from "./Icons.tsx";

export function toneForStatus(status: string): string {
  if (status === "running") {
    return "running";
  }
  if (status === "completed") {
    return "accent";
  }
  if (status === "failed" || status === "interrupted") {
    return "danger";
  }
  if (status === "queued" || status === "cancelled") {
    return "warning";
  }
  return "neutral";
}

function StatusIcon(props: { status: string }) {
  return (
    <Switch fallback={<DotIcon />}>
      <Match when={props.status === "running"}>
        <SpinnerIcon />
      </Match>
      <Match when={props.status === "completed"}>
        <CheckIcon />
      </Match>
      <Match when={props.status === "queued"}>
        <ClockIcon />
      </Match>
      <Match
        when={
          props.status === "failed" ||
          props.status === "interrupted" ||
          props.status === "cancelled"
        }
      >
        <AlertIcon />
      </Match>
    </Switch>
  );
}

export function StatusChip(props: { status: string }) {
  return (
    <span class="qua-status" data-tone={toneForStatus(props.status)}>
      <StatusIcon status={props.status} />
      <span>{statusLabel(props.status)}</span>
    </span>
  );
}

function formatElapsed(ms: number): string {
  const totalSeconds = Math.max(0, Math.floor(ms / 1000));
  const mins = Math.floor(totalSeconds / 60);
  const secs = totalSeconds % 60;
  return `${mins}:${secs.toString().padStart(2, "0")}`;
}

export function ElapsedTime(props: { startedAt: string }) {
  const [now, setNow] = createSignal(Date.now());
  const timer = setInterval(() => setNow(Date.now()), 1000);
  onCleanup(() => clearInterval(timer));

  const elapsed = createMemo(() => {
    const startMs = Date.parse(props.startedAt);
    if (Number.isNaN(startMs)) return "0:00";
    return formatElapsed(now() - startMs);
  });

  return <span class="qua-elapsed">{t("progress.elapsed", { time: elapsed() })}</span>;
}

function isStepDone(status: string): boolean {
  return status === "completed" || status === "done";
}

export function PlanStepper(props: {
  items: PlanItemData[];
  phase: string;
  startedAt: string;
}) {
  const completedCount = createMemo(
    () => props.items.filter((item) => isStepDone(item.status)).length,
  );
  const percent = createMemo(() => {
    if (props.items.length === 0) return null;
    const inProgress = props.items.some((item) => item.status === "in_progress") ? 0.35 : 0;
    return Math.min(100, Math.round(((completedCount() + inProgress) / props.items.length) * 100));
  });

  return (
    <div class="qua-progress-box">
      <div class="qua-turn-header">
        <p class="qua-progress-phase" role="status">
          <SpinnerIcon />
          <span>{t("activity.phase", { phase: phaseLabel(props.phase) })}</span>
        </p>
        <ElapsedTime startedAt={props.startedAt} />
      </div>

      <div
        class="qua-progress-track"
        role="progressbar"
        aria-label={t("progress.label")}
        aria-valuemin={0}
        aria-valuemax={100}
        aria-valuenow={percent() ?? undefined}
      >
        <div
          class="qua-progress-fill"
          classList={{ "qua-progress-indeterminate": percent() === null }}
          style={percent() !== null ? { width: `${percent()}%` } : undefined}
        />
      </div>

      <Show when={props.items.length > 0}>
        <ol class="qua-stepper">
          <For each={props.items}>
            {(item) => {
              const done = () => isStepDone(item.status);
              const active = () => item.status === "in_progress";
              return (
                <li
                  class="qua-step"
                  classList={{
                    "qua-step-done": done(),
                    "qua-step-active": active(),
                  }}
                  aria-current={active() ? "step" : undefined}
                >
                  <span class="qua-step-icon" aria-hidden="true">
                    {done() ? <CheckIcon /> : active() ? <SpinnerIcon /> : <DotIcon />}
                  </span>
                  <span class="qua-step-text">{item.step}</span>
                  <span class="qua-step-state">{planStatusLabel(item.status)}</span>
                </li>
              );
            }}
          </For>
        </ol>
      </Show>
    </div>
  );
}

export function LoadingSkeleton(props: { lines?: number; label: string }) {
  const widths = ["55%", "95%", "85%", "70%"];
  const count = () => Math.max(1, Math.min(4, props.lines ?? 3));
  return (
    <div class="qua-skeleton-card" role="status" aria-label={props.label}>
      <For each={widths.slice(0, count())}>
        {(width) => <div class="qua-skeleton-line" style={{ width }} />}
      </For>
    </div>
  );
}
