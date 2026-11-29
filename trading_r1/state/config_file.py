# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""One explicit YAML file for environment, model profiles, runtime and hosted settings."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, ValidationError

CONFIG_ENV = "TR1_CONFIG"
_REFERENCE = re.compile(r"\$\{([A-Za-z_][A-Za-z_0-9]*)(?::-([^}]*))?\}")
_PATH_ENV = {
    "TR1_HOME",
    "TR1_REPORTS_DIR",
    "TR1_SETTINGS_FILE",
    "TR1_SKILLS_DIR",
    "TR1_RUNTIME_CONFIG",
    "TR1_PROVIDERS_CONFIG",
    "TR1_LOG_FILE",
}


class ConfigurationError(ValueError):
    """An explicitly selected configuration cannot be used."""


class _Document(BaseModel):
    model_config = ConfigDict(extra="forbid")

    env: dict[str, str | int | float | bool | None] = {}
    profiles: dict[str, dict[str, Any]] = {}
    runtime: dict[str, Any] = {}
    saas: dict[str, Any] = {}


class _Loader(yaml.SafeLoader):
    pass


def _mapping(loader: _Loader, node: yaml.MappingNode) -> dict:
    explicit = set()
    for key_node, _value_node in node.value:
        if key_node.tag == "tag:yaml.org,2002:merge":
            continue
        key = loader.construct_object(key_node)
        if not isinstance(key, str) or key in explicit:
            raise ConfigurationError("YAML keys must be unique strings.")
        explicit.add(key)
    loader.flatten_mapping(node)
    result = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node)
        result[key] = loader.construct_object(value_node)
    return result


_Loader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _mapping)


def validation_error(error: ValidationError, section: str) -> ConfigurationError:
    fields = ", ".join(
        ".".join(str(part) for part in row["loc"]) for row in error.errors(include_input=False)
    )
    return ConfigurationError(f"Invalid {section} configuration fields: {fields}.")


def _expand(value: Any, env: Mapping[str, str], references: set[str] | None) -> Any:
    if isinstance(value, str):

        def replace(match: re.Match[str]) -> str:
            name, fallback = match.groups()
            if references is not None:
                references.add(name)
            resolved = env.get(name)
            if fallback is not None and not resolved:
                return fallback
            if resolved is None:
                raise ConfigurationError(f"Configuration requires environment variable {name}.")
            return resolved

        return _REFERENCE.sub(replace, value)
    if isinstance(value, dict):
        return {key: _expand(item, env, references) for key, item in value.items()}
    if isinstance(value, list):
        return [_expand(item, env, references) for item in value]
    return value


def read_config(
    path: str | Path,
    *,
    env: Mapping[str, str] | None = None,
    references: set[str] | None = None,
) -> dict[str, Any]:
    """Read YAML without executing tags or including secret values in errors."""
    path = Path(path).expanduser().resolve()
    try:
        raw = yaml.load(path.read_text(encoding="utf-8-sig"), Loader=_Loader)
    except RecursionError:
        raise ConfigurationError("YAML configuration contains recursive values.") from None
    except (OSError, yaml.YAMLError, UnicodeError):
        raise ConfigurationError(f"Cannot read YAML configuration {path}.") from None
    try:
        document = _Document.model_validate(
            _expand(raw if raw is not None else {}, os.environ if env is None else env, references)
        )
    except ValidationError as error:
        raise validation_error(error, "YAML") from None
    except RecursionError:
        raise ConfigurationError("YAML configuration contains recursive values.") from None
    data = document.model_dump()
    for name, value in list(data["env"].items()):
        if not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", name):
            raise ConfigurationError("Invalid environment variable name in YAML configuration.")
        if value is None:
            del data["env"][name]
            continue
        value = str(value).lower() if isinstance(value, bool) else str(value)
        if name == "TR1_SKILLS_DIR" and value:
            parts = [
                str((path.parent / Path(part).expanduser()).resolve())
                for part in value.split(os.pathsep)
                if part
            ]
            value = os.pathsep.join(parts)
        elif name in _PATH_ENV and value:
            candidate = Path(value).expanduser()
            value = str((path.parent / candidate).resolve())
        data["env"][name] = value
    if isinstance(value := data["saas"].get("static_dir"), str) and value:
        data["saas"]["static_dir"] = str((path.parent / Path(value).expanduser()).resolve())
    return data


def config_from_env(
    env: Mapping[str, str] | None = None, *, references: set[str] | None = None
) -> dict[str, Any]:
    source = os.environ if env is None else env
    path = source.get(CONFIG_ENV, "").strip()
    return read_config(path, env=source, references=references) if path else {}
