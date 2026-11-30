# SPDX-License-Identifier: Apache-2.0

"""Disposable email domain check for sign-in."""

from __future__ import annotations

from disposable_email_domains import blocklist


def is_disposable_email(email: str) -> bool:
    """True when the address domain, or a parent domain, is a known throwaway provider."""
    labels = email.rpartition("@")[2].strip().lower().rstrip(".").split(".")
    return any(".".join(labels[i:]) in blocklist for i in range(len(labels) - 1))
