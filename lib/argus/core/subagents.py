"""Workspace preferences shared by the bootstrap preview and the installed CLI."""

import re

ROLES = ("explorer", "mapper")
EFFORTS = ("low", "medium", "high", "xhigh", "max")


def _fields(raw: object, section: str) -> dict[str, str]:
    if not isinstance(raw, dict):
        raise ValueError(f"{section} must be a table")
    for key, value in raw.items():
        if key == "model":
            if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/+@-]*(?:\[1m\])?", value):
                raise ValueError(f"{section}.model needs a model alias or ID")
        elif key == "effort":
            if value not in EFFORTS:
                raise ValueError(f"{section}.effort must be one of {', '.join(EFFORTS)}")
        else:
            raise ValueError(f"Unknown setting {section}.{key}")
    return raw


def resolve(raw: object) -> dict[str, dict[str, str]]:
    if not isinstance(raw, dict):
        raise ValueError("subagents must be a table")
    defaults = _fields({k: v for k, v in raw.items() if k not in ROLES}, "subagents")
    result = {}
    for role in ROLES:
        fields = defaults | _fields(raw.get(role, {}), f"subagents.{role}")
        if fields:
            result[role] = fields
    return result
