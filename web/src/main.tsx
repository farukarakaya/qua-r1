// Copyright 2026 Tauric Research
// SPDX-License-Identifier: Apache-2.0

import { render } from "solid-js/web";
import { App } from "./App.tsx";
import "./styles.css";

const root = document.getElementById("root");
if (root) {
  render(() => <App />, root);
}
