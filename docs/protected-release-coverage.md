# Protected release coverage

The NeoApps database release workflow always publishes the five required GitHub Actions checks. The rehearsal and four permission checks must pass before the commissioned main-branch production database job runs. Render verifies the receipt for the exact deployed commit.

- Presentation coverage applies to a narrow set of CSS declaration edits. It verifies the digests for affected stylesheet manifest rows and requires the manifest metadata, cascade and scope to agree with main. Templates, scripts and unrecognized asset changes receive full coverage.
- Targeted operational coverage applies to allowlisted read-only functions whose signatures and dependency surface stay within the existing contract. It runs affected tests, the permission source contract, the release-schema workloads under both database identities and the employee recovery relationship check.
- Full coverage applies to everything else, including database, authorization, workflow and dependency changes.

Main can reuse the successful protected PR coverage when the GitHub job records identify the same PR, tested merge tree, base, runner image and coverage profile. Changes to the gate machinery receive fresh verification. Missing, stale or inconsistent evidence triggers a fresh run. The production database receipt and Render verification run for every merged commit.
