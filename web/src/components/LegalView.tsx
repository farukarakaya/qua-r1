// Copyright 2026 Tauric Research
// SPDX-License-Identifier: Apache-2.0

import { For } from "solid-js";
import { t } from "../lib/i18n.ts";
import type { LegalPage } from "../lib/router.ts";
import { LanguageSwitcher } from "./LanguageSwitcher.tsx";

const LEGAL_PAGES: readonly LegalPage[] = ["privacy", "terms", "disclaimer"];

export function LegalView(props: {
  page: LegalPage;
  onSelectPage: (page: LegalPage) => void;
  onBack: () => void;
}) {
  return (
    <main class="qua-center-shell">
      <section class="qua-card" aria-labelledby="qua-legal-title">
        <div class="qua-card-header">
          <div class="qua-brand">
            <span class="qua-mark" aria-hidden="true">Q</span>
            <h1 id="qua-legal-title">{t(`legal.${props.page}`)}</h1>
          </div>
          <LanguageSwitcher />
        </div>
        <p>{t(`legal.${props.page}Body`)}</p>
        <div class="qua-composer-row">
          <button type="button" class="qua-action" onClick={props.onBack}>
            {t("legal.back")}
          </button>
          <nav class="qua-legal-links" aria-label={t("legal.nav")}>
            <For each={LEGAL_PAGES}>
              {(page) => (
                <button
                  type="button"
                  class="qua-link-btn"
                  aria-current={props.page === page ? "page" : undefined}
                  onClick={() => props.onSelectPage(page)}
                >
                  {t(`legal.${page}`)}
                </button>
              )}
            </For>
          </nav>
        </div>
      </section>
    </main>
  );
}
