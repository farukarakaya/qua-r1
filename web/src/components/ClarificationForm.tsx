// Copyright 2026 Tauric Research
// SPDX-License-Identifier: Apache-2.0

import { For, Show, createMemo, createSignal } from "solid-js";
import { errorLabel, formatTime, t, type UiError } from "../lib/i18n.ts";
import type { ClarificationAnswer, PendingClarification } from "../lib/types.ts";

export function ClarificationForm(props: {
  request: PendingClarification;
  onAnswer: (answers: ClarificationAnswer[]) => Promise<void>;
}) {
  const [choices, setChoices] = createSignal<Record<string, number | "other">>({});
  const [other, setOther] = createSignal<Record<string, string>>({});
  const [submitting, setSubmitting] = createSignal(false);
  const [error, setError] = createSignal<UiError | null>(null);
  const answers = createMemo(() =>
    props.request.questions.map((question) => {
      const selection = choices()[question.id];
      const answer = selection === "other" ? other()[question.id] : question.options[selection]?.label;
      return { id: question.id, answer: answer?.trim() ?? "" };
    }),
  );
  const canSubmit = () => !submitting() && answers().every(({ answer }) => answer.length > 0);

  async function submit(ev: SubmitEvent) {
    ev.preventDefault();
    if (!canSubmit()) return;
    setSubmitting(true);
    setError(null);
    try {
      await props.onAnswer(answers());
    } catch (err) {
      setError(err instanceof Error ? err : "clarification.submitFailed");
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <form class="qua-clarification" onSubmit={(ev) => void submit(ev)}>
      <p class="qua-muted" role="status">
        {t("clarification.deadline", { time: formatTime(props.request.expires_at) })}
      </p>
      <For each={props.request.questions}>
        {(question) => {
          const name = `${props.request.request_id}-${question.id}`;
          const choose = (selection: number | "other") =>
            setChoices((prev) => ({ ...prev, [question.id]: selection }));
          return (
            <fieldset disabled={submitting()}>
              <legend>{question.question}</legend>
              <For each={question.options}>
                {(option, index) => (
                  <label>
                    <input
                      type="radio"
                      name={name}
                      checked={choices()[question.id] === index()}
                      onChange={() => choose(index())}
                    />
                    <span>
                      {option.label}
                      <Show when={option.description}>
                        <small class="qua-muted">{option.description}</small>
                      </Show>
                    </span>
                  </label>
                )}
              </For>
              <label>
                <input
                  type="radio"
                  name={name}
                  checked={choices()[question.id] === "other"}
                  onChange={() => choose("other")}
                />
                {t("clarification.other")}
              </label>
              <Show when={choices()[question.id] === "other"}>
                <input
                  class="qua-input"
                  aria-label={t("clarification.otherAnswer", { question: question.question })}
                  value={other()[question.id] ?? ""}
                  maxLength={1000}
                  onInput={(ev) => setOther((prev) => ({ ...prev, [question.id]: ev.currentTarget.value }))}
                />
              </Show>
            </fieldset>
          );
        }}
      </For>
      <Show when={error()}>
        <p class="qua-alert qua-alert-warning" role="alert">{errorLabel(error())}</p>
      </Show>
      <button class="qua-action qua-primary" type="submit" disabled={!canSubmit()}>
        {t(submitting() ? "common.submitting" : "clarification.submit")}
      </button>
    </form>
  );
}
