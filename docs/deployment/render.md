# Render Deployment

Gunicorn imports `run:app` without opening PostgreSQL connections or performing
any schema/bootstrap work, including targeted compatibility ensures. It can
construct the application while Neon is unavailable and bind to Render's
assigned port promptly. Do not use `AUTO_BOOTSTRAP_DATABASE=true` for a Render
web process. No schema repair runs on first request or during polling.

## Commissioned service

1. Check the Gateway Sort Matrix and physical Sort Timeline including overnight
   carry and active manual operations. Review recent saves and request logs.
   Use a quiet off-Sort window with time for verification and rollback. Defer
   on uncertain timing or active writes, even for a docs-only release.
2. Require rehearsal and all four permission checks. The [coverage policy](../protected-release-coverage.md)
   governs exact evidence reuse. Verify the base and head again before merge.
3. On main, protected GitHub Actions runs `python scripts/database_release.py migrate`
   at the exact merge SHA. Only that job gets migration credentials. A reusable
   schema still requires a new receipt. Full sync can block writers. Keep old
   workers compatible and separate additive releases from later removals.
4. Retain [PR #302](../release-writer-safety.md), including the advisory transaction
   lock, bounded waits and final `FOR SHARE NOWAIT` identity recheck just before
   receipt and commit. A conflict aborts the transaction.
5. Keep Render AutoDeploy after checks pass. Build with `pip install -r requirements.txt`.
   Render pre-deploy runs `python scripts/database_release.py verify` read-only with
   the restricted operational login. The newest receipt must match `RENDER_GIT_COMMIT`.
   Never put migration credentials or an independent bootstrap step on Render.
6. Start with `gunicorn run:app --bind 0.0.0.0:$PORT`. Record UTC times, main SHA,
   migration and verification results, deployment ID and exact LIVE SHA. Verify
   health, relevant assets and authorization without test writes. Inspect logs
   for failed verification, worker timeouts and 5xx responses.

## Intentional runtime dependency changes

Render and the protected rehearsal install `requirements.txt` on Linux x86-64
with the same CPython version. For local development use `tests/requirements-dev.txt`.

1. Edit `requirements.in` only if the shared compatibility constraints change.
   In a fresh matching environment resolve only the requested package and its
   necessary dependencies, constraining the rest to the existing versions.
2. Review the diff in `scripts/render-runtime-linux-py314.lock`. Pin every package
   exactly and verify each artifact's SHA-256 against its published digest. Use
   wheels except for the source distribution of psycopg2-binary 2.9.10.
3. Require the clean CI install, `pip check`, startup and release checks before
   merge. Compare the Render install log with the lock. Keep migration locks
   separate and review them independently if a compatibility constraint changes.

## Failure and rollback

- Failed migration before commit rolls back schema, grants, seeds and receipt.
  Confirm the previous receipt and serving revision. Resolve the cause before
  retrying protected CI in a quiet window.
- Uncertain release state (timeout, lost acknowledgement or mismatched SHAs):
  stop further merges. Compare GitHub job evidence, the latest receipt, Render
  status and serving health. Escalate unresolved differences to the DBA. Only
  retry the same current SHA and digest after reconciliation. Never hand-write
  a receipt or bypass verification.
- If migration committed but deployment failed, confirm old-worker compatibility
  and retry the verified current release or fix forward. A direct redeploy of
  an older SHA fails the latest-receipt gate.
- For rollback use `git revert -m 1 <merge-sha>` on a new branch, check data
  compatibility and repeat protected CI, main migration and Render verification.
  Reverting code cannot undo committed data changes. See [recovery](recovery.md).

## Process Liveness

Recommended Render Health Check Path: `/healthz`

Configure this path in the Render dashboard; this repository change does not
automatically change the service setting. GET and HEAD return HTTP 200 with
`Cache-Control: no-store`. This is process/web-server liveness only, **not database
readiness**. It intentionally does not query Neon, load the authenticated user,
or call Google. Database availability is handled by normal application request
error behavior, not by continuously waking Neon with health-check queries.

Keep local development on `python run.py`; `run.py` also reads `PORT` when run
directly, but production should use Gunicorn.
