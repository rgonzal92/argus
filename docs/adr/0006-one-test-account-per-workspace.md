# Each Workspace uses one test account

Accepted on 2026-12-12.

The app has one test account. Selecting a named identity added setup work and allowed a Run to imply coverage the team could not verify.

The human signs in once with `argus auth login`. Both VERIFY and EXPLORE require the saved session. The browser profile is private to the Workspace path. The vault stores one encrypted login. `argus auth status --json` returns one object. An isolated unsigned GET can still help diagnose a failed login check.

Every Lease uses the same account. A Ticket that names a role gets a coverage warning. Argus cannot check access across accounts. Tenant checks still apply to writes, even when the app lets this account switch tenants. The human must review the deny list and recipes before write probes run.

Migration leaves old profiles and encrypted files alone. A human signs in again. Historical Runs and evidence remain available. A new Run must observe an old Bug before Argus can replay it under the current login.
