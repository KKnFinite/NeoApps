# NeoAccounts

## Administrative inactivity

After 15 minutes without a successful administrative change or password
confirmation, the next sensitive write requires the signed-in user's current
password. The server checks the signed browser session before the write.
Older sessions without an administrative timestamp must confirm once.
Viewing a page, background requests, ordinary operational saves and Smart
Login preferences do not renew this clock or require confirmation.

This covers account identity and access decisions, password resets, role
and permission changes, and persistent driver account enablement. Nightly
driver participation stays operational. Commissioning and cutover retain
their per-action password checks. Confirmation grants no additional rights
and never overrides a stale review or a revoked permission.

## Access and navigation

NeoAccounts is an administrative workspace inside the existing NeoApps process. The App Switcher adds its link after resolving current authority. The grantable applications, registration options, approvals and Smart Login preferences remain separate. Neither a visit nor an application entitlement can establish NeoAccounts authority.

The navigation adapter reads the canonical authority snapshot once per request. It includes the active account, restricted identity boundary, application decisions, gateway memberships, active nodes and effective grants. The authority query reads these sets together without joining every grant to every application. Membership and entitlement revocations take precedence over defaults. A missing node role defaults to Watcher only after the other gates pass.

| Existing authority | Available administration |
|---|---|
| Platform Grandmaster | Platform oversight and existing application, gateway and node administration. People, Requests, security, identity and preview actions retain their own guards. |
| Platform Master with an approved active application Grandmaster role | Administration in that application. Staffing authority cannot confer Gateway administration. |
| Before scoped activation | Direct node Master or Grandmaster at the current gateway can manage lower roles through the original writer. Permission changes use the original policy guard. Only the original adapter may inherit missing NeoGateway app access from approved membership. |
| After scoped activation | Approved Gateway application Grandmaster or active gateway Grandmaster oversight covers authorized child scopes. Direct node Masters remain local to the node and gateway. Parent oversight does not create an operational role. |
| Ordinary, inactive or restricted account | No administrative entry. My Account remains independently guarded. |

The shared header opens the originating node directly. The selector and desktop and mobile links use only the authorized destinations. The signed session remembers a user ID and scope key, never authority. Opening the application rechecks that key and falls back to a current authorized destination. Explicit unauthorized URLs fail closed.

## Changes and compatibility

The controllers and templates live in `app/neoaccounts` with application assets under `app/static/neoaccounts`. The auth blueprint continues to register the original endpoint names. Existing links and POST targets keep their original guards. The standalone routes use the same role and policy services, without activating the scoped migration.

Directory pages batch their explicit role rows, requests and signed review data. Each review covers the same persisted fields as the individual profile. Writes lock administration, recheck authority and validate the target and review. Node administrators must outrank both the existing and proposed node role. Parent oversight, protected thresholds, self-promotion restrictions, last-administrator protections and commissioning remain separate checks. No task, polling endpoint, schema or hosting change is required.

## Verification and rollback

Run `python -m unittest tests.test_neoaccounts tests.test_neoaccounts_batch tests.test_accounts_workspace tests.test_scoped_authorization tests.browser.test_neoaccounts`. The browser case requires Chromium and WebKit. Use only a disposable loopback test database for the existing account PostgreSQL concurrency suites.

Revert the NeoAccounts merge through protected CI to restore the previous shell and endpoint implementation. This leaves the earlier People filters and scrollbar release intact. No data conversion or reverse migration is needed. Legitimate account changes remain in the original tables and audit history.
