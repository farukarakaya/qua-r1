// Copyright 2026 Tauric Research
// SPDX-License-Identifier: Apache-2.0

import { For, Show, createMemo, createSignal } from "solid-js";
import type { ClarificationAnswer, PendingClarification } from "../lib/types.ts";

export function ClarificationForm(props: {
  request: PendingClarification;
  onAnswer: (answers: ClarificationAnswer[]) => Promise<void>;
}) {
  const [choices, setChoices] = createSignal<Record<string, number | "other">>({});
  const [other, setOther] = createSignal<Record<string, string>>({});
  const [submitting, setSubmitting] = createSignal(false);
  const [error, setError] = createSignal("");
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
    setError("");
    try {
      await props.onAnswer(answers());
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not submit your answers.");
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <form class="qua-clarification" onSubmit={(ev) => void submit(ev)}>
      <p class="qua-muted" role="status">
        Reply by {new Date(props.request.expires_at).toLocaleTimeString()}.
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
                Other
              </label>
              <Show when={choices()[question.id] === "other"}>
                <input
                  class="qua-input"
                  aria-label={`Other answer for ${question.question}`}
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
        <p class="qua-alert qua-alert-warning" role="alert">{error()}</p>
      </Show>
      <button class="qua-action qua-primary" type="submit" disabled={!canSubmit()}>
        {submitting() ? "Submitting…" : "Submit answers"}
      </button>
    </form>
  );
}
