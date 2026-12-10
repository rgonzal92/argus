# Third-party wheels at runtime, reversing v1's standard-library-only rule

Status: accepted (Gap Card 1 answered A on 2026-12-09: all eight wheels install on the laptop)

v1's runtime used the standard library only, so that it could run on a locked-down work laptop with no package installs. Argus depends on wheels at runtime (msgspec, blake3, zstandard, ast-grep-py, playwright, Pillow, cryptography, truststore), installed with `uv sync --frozen` from a committed lockfile. We accept that because the features that cut LLM token use (a typed store, a real parser for the code map, a browser argus drives itself) are not practical in the standard library alone.

Wheels only: nothing that downloads a model, a browser or any other binary after install. `hooks/` stays standard-library-only, so the guard still works when the environment is broken.

## Consequences

- A wheel that cannot be installed on the laptop gets a standard-library fallback before any code depends on it: `hashlib.blake2b` for blake3, `zlib` for zstandard, `json` plus hand validation for msgspec, and `ssl.create_default_context()` for truststore.
- There is no fallback for playwright, ast-grep-py or cryptography. Without the first two the browser and code-map layers cannot be built as specified; without the third the vault cannot be encrypted at rest. In either case this decision is reopened.
