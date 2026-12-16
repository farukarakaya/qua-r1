# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Type aliases for mid-run user clarification callbacks (``core.ask_user``)."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

type AskQuestions = Callable[[list[dict[str, Any]]], Awaitable[list[dict[str, Any]]]]
type WaitForAnswers = Callable[[list[dict[str, Any]], float], Awaitable[list[dict[str, Any]]]]
