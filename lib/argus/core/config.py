"""Workspace configuration, parsed from the text of `.argus/config.toml`. Reading the file is the caller's job."""

import tomllib
from typing import Literal

import msgspec

from argus.core.enums import BudgetMode


class _Cfg(msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True):
    pass


class RepoConfig(_Cfg, frozen=True):
    id: str
    root: str
    role: Literal["frontend", "backend", "tests", "other"]
    service_name: str | None = None


class AppConfig(_Cfg, frozen=True):
    staging_hosts: tuple[str, ...]
    auth_hosts: tuple[str, ...] = ()
    api_origins: tuple[str, ...] = ()  # first-party API origins: trace capture and fault injection apply here only


class BrowserConfig(_Cfg, frozen=True):
    backend: Literal["system_channel", "cdp_attach"] = "system_channel"
    channel: Literal["chrome", "msedge"] = "chrome"
    max_explorers: int = 3


class CodemapNames(_Cfg, frozen=True):
    """App-specific identifiers the public rule catalog takes as parameters (spec section 9.2)."""

    flag_accessors: tuple[str, ...] = ()  # e.g. the object or hook capability booleans are read from
    guard_components: tuple[str, ...] = ()  # permission wrapper components
    guard_hooks: tuple[str, ...] = ()  # permission hooks


class CodemapConfig(_Cfg, frozen=True):
    names: CodemapNames = CodemapNames()


class WorkspaceConfig(_Cfg, frozen=True):
    app: AppConfig
    source_repos: tuple[RepoConfig, ...] = ()
    browser: BrowserConfig = BrowserConfig()
    codemap: CodemapConfig = CodemapConfig()
    budget: BudgetMode = BudgetMode.STANDARD
    retention_days: int = 14

    def __post_init__(self) -> None:
        ids = [r.id for r in self.source_repos]
        if len(ids) != len(set(ids)):
            raise ValueError("source_repos: repo ids must be unique")
        if not self.app.staging_hosts:
            raise ValueError("app.staging_hosts: at least one host is required")
        if not 1 <= self.browser.max_explorers <= 8:
            raise ValueError("browser.max_explorers: must be 1 to 8")
        if self.retention_days < 1:
            raise ValueError("retention_days: must be at least 1")


def parse_config(text: str) -> WorkspaceConfig:
    """Raises ValueError naming the first bad field."""
    try:
        return msgspec.convert(tomllib.loads(text), WorkspaceConfig)
    except (tomllib.TOMLDecodeError, msgspec.ValidationError) as e:
        raise ValueError(f"config.toml: {e}") from None
