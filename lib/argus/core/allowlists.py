"""Public values that may appear in tracked files and in diagnostics leaving the laptop."""

RESERVED_HOSTS = frozenset({"localhost", "127.0.0.1", "0.0.0.0"})
RESERVED_HOST_SUFFIXES = (".example.com", ".example.org", ".example.net", ".test", ".localhost", ".invalid")


def is_reserved_host(host: str) -> bool:
    h = host.lower().rstrip(".")
    return (
        h in RESERVED_HOSTS or h in {"example.com", "example.org", "example.net"} or h.endswith(RESERVED_HOST_SUFFIXES)
    )
