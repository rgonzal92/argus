"""Public values that may appear in tracked files and in diagnostics leaving the laptop."""

# The code-map rule catalog (spec section 9.2), in catalog order. store-zustand, store-redux and schema-zod are
# inactive unless detected.
RULE_NAMES = (
    "route-jsx",
    "route-object",
    "route-lazy",
    "route-nesting",
    "component-def",
    "component-use",
    "import",
    "store-mobx",
    "store-read",
    "gql-document",
    "gql-hook",
    "rest-call",
    "cs-resolver",
    "cs-controller",
    "cs-rest-client",
    "cs-mediator",
    "query-param",
    "flag-read",
    "guard",
    "storage-key",
    "overlay",
    "cs-fluent",
    "gql-input",
    "ts-type",
    "guard-branch",
    "pw-test",
    "store-zustand",
    "store-redux",
    "schema-zod",
    "schema-openapi",
)
DETECTED_PACKAGES = (
    "zustand",
    "redux",
    "zod",
    "openapi",
    "yup",
    "react-hook-form",
)  # 1 when a package.json in a source repo names it

# The only keys `admin clean-diag` may emit; every value is an integer. Per rule: matches, and misses (its trigger
# seen but not readable; codemap.sync.rule_counts). Then package detection, code-map totals and guard denials.
CLEAN_DIAG_KEYS = frozenset(
    [f"rule.{r}.{c}" for r in RULE_NAMES for c in ("matches", "missed")]
    + [f"package.{p}" for p in DETECTED_PACKAGES]
    + ["map.files", "map.nodes", "map.edges", "map.unresolved_edges", "guard.denials"]
)
