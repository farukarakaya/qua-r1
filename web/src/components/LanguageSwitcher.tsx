// Copyright 2026 Tauric Research
// SPDX-License-Identifier: Apache-2.0

import { locale, setLocale, t, type Locale } from "../lib/i18n.ts";

export function LanguageSwitcher() {
  return (
    <select
      class="qua-select qua-lang-select"
      aria-label={t("language.label")}
      value={locale()}
      onChange={(event) => setLocale(event.currentTarget.value as Locale)}
    >
      <option value="en">EN</option>
      <option value="tr">TR</option>
    </select>
  );
}
