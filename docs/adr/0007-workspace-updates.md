# Update a Workspace from the installed plugin

Accepted on 2026-12-12.

Claude Code may load the plugin from a cache without Git history. A user can also skip several releases. A commit range cannot reliably tell us what is already installed in a Workspace.

The coordinator previews setup or update before writing files. It asks for the staging URL on first use and shows detected choices, including source folders and local permission changes. Applying a preview checks its content again. Sign-in and approval of the deny list remain separate human actions.

The CLI is installed from the plugin files and locked dependencies in a directory named by their content hash. The link changes only after the new environment works and the Workspace step succeeds. Previously installed runtimes remain available. The CLI link is shared across Workspaces.

The local `.argus/setup.json` records a Workspace format number, the runtime and mapping hashes, the chosen sources and settings preference, and checksums of managed files. The database keeps its own migration sequence. Each future Workspace format needs a forward conversion from the preceding one. Unknown formats stop the update. A matching Workspace has no work to do.

Conversion first checks for unfinished work. It preserves the previous configuration in a private backup and verifies that only retired fields disappear. It writes the completion record after applying the configuration. A failure may leave completed steps in place. A fresh preview compares what is on disk and lets the user retry.
