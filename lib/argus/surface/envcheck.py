"""`env check` workspace base-URL check and re-exports of the cookie-less env check (integrations/envcheck.py)."""

from urllib.parse import urlsplit

from argus.core.config import host_allowed
from argus.integrations.envcheck import OFF, Answer, assess, env_report
from argus.surface.context import Ctx, Refused

__all__ = ["OFF", "Answer", "assess", "checked_base", "env_report"]


def checked_base(ctx: Ctx) -> str:
    """app.base_url, refused unless a guard_policy.json staging host admits it."""
    base = ctx.config.app.base_url
    if not base or not any(host_allowed(h, urlsplit(base).netloc) for h in ctx.policy.staging_hosts):
        raise Refused(f"app.base_url {base!r} is not in guard_policy.json staging_hosts", next_step="argus admin setup")
    return base
