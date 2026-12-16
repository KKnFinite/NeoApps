# Visibility benchmark for #293

## Local comparison

The baseline was `c6a2c82e5eadd58d8ef8646bed38cabc1e53014b`. The integrated candidate included local edits on top of `491a2519`. Tested Git blobs included `58b6bfac46a1` for the shared controller, `d0b5e197ebe7` for the base template and `30b113e01c89` for the Outbound client. These are disposable PostgreSQL measurements from a local four-thread HTTP server. Production traffic and costs were not measured here.

Fifty Chromium contexts used distinct authenticated accounts on the same canonical NeoErmac Outbound board. All 50 received the initial live state and each initial Google coordination request found the existing lease. In the next 66 seconds of simulated hidden time, the baseline initiated 50 more coordination requests. The integrated candidate initiated none.

| Phase | Version | HTTP requests | SQL statements | Checkouts | To PostgreSQL (bytes) | From PostgreSQL (bytes) | HTTP body (bytes) |
|---|---|---:|---:|---:|---:|---:|---:|
| Hidden for 66 seconds | Baseline | 50 | 450 | 50 | 505,164 | 415,072 | 2,550 |
| Hidden for 66 seconds | Integrated | 0 | 0 | 0 | 0 | 0 | 0 |
| Resume with changed tail | Baseline | 50 | 650 | 50 | 1,051,955 | 995,500 | 218,400 |
| Resume with changed tail | Integrated | 50 | 650 | 50 | 1,051,955 | 994,509 | 218,400 |
| Next regular refresh | Baseline | 50 | 400 | 50 | 721,255 | 432,750 | 17,800 |
| Next regular refresh | Integrated | 50 | 400 | 50 | 721,255 | 432,759 | 17,800 |
| Resume after physical close | Both | 0 | 0 | 0 | 0 | 0 | 0 |

The baseline already paused board reads while hidden. All 50 hidden requests on the baseline went to `/motherbrain/google-live-poll/execute` and returned `in_progress`, saving 920,236 bytes of round-trip database traffic when those requests were suppressed. All 50 viewers in each run made one `/neoermac/view-outbound/state` request on resume and one at the next five-second interval. Both runs showed zero missed tail updates, duplicate state requests, measured viewer writes and HTTP errors.

| Visibility event to changed DOM (ms) | p50 | p95 | Maximum |
|---|---:|---:|---:|
| Baseline | 883 | 1,546 | 1,555 |
| Integrated | 935 | 1,556 | 1,575 |

Percentiles use nearest rank. Elapsed time includes Playwright dispatch, loopback HTTP queueing, rendering and the DOM observer callback. Other work was running on the host. Repeated controlled trials would be needed to attribute a latency change.

## Additional validation

Two mobile WebKit sessions used the login form with different fixture users. The hidden interval fell from two requests, 18 statements and two checkouts to zero. Each page observed the new tail on its first resume read.

A separate mixed-device check opened Outbound and Door View in two Chromium tabs, plus Outbound on WebKit for a second user. The unfocused visible desktop continued refreshing while the other tab and the offline WebKit device remained silent. Reconnection while hidden stayed silent. A Door View draft retained its A1 count of 7, door D4, focus and 120-pixel scroll offset. A delayed old state could not replace the new tail. Revocation and session expiry redirected the affected requests without disclosing the next update or retrying on the next state tick.

## Reproduce

Use the repository's application and browser dependencies with a disposable PostgreSQL server on loopback. Set `NEOERMAC_TEST_POSTGRES_URL` to a database whose name starts with `neoermac_test_`. The local test role needs permission to create and drop its isolated schema. Only `sslmode` and `connect_timeout` are accepted as URL options. The fixture drops its schema on exit.

Run the same benchmark file from each checkout's root. Set `BENCH` to the absolute path of the candidate's `scripts/benchmark_visibility.py` so the baseline can use it too. The script imports the application from the current working directory. Run the first two measurements in the baseline checkout and the last two in the candidate checkout.

```sh
python -m playwright install chromium webkit
python "$BENCH" --baseline --viewers 50 --output before.json
python "$BENCH" --baseline --engine webkit --viewers 2 --login --output mobile-before.json
python "$BENCH" --viewers 50 --output after.json
python "$BENCH" --engine webkit --viewers 2 --login --output mobile-after.json
```

The runs used Python 3.11.9 and Playwright 1.63.0. The benchmark uses the existing 24-mission fixture with the pilot disabled, a simulated RFD Night Sort at 00:15 Central, an occupied local Google lease and blocked outbound integration calls. The 50-viewer run uses signed fixture sessions. The mobile run uses the login form. Setup is staggered in groups of four, then all contexts wake together. The server cadence guard stays enabled.

Playwright controls browser time and dispatches visibility, online and restored-page events. The test advances past the full 55–65 second heartbeat jitter range and then changes one tail in the local database, outside the measurement. A DOM observer checks each page. The last clock jump crosses physical close and tests a subsequent wake outside the Sort. These synthetic lifecycle events do not establish physical phone lock or operating-system behavior.

SQLAlchemy events count SQL statements and pool checkouts. The loopback relay counts actual PostgreSQL protocol bytes in each direction. HTTP response sizes use Flask content lengths before proxy compression and exclude headers. Initial page assets, authentication and the fixture update are outside measured phases. The scope is one eligible operational screen and a held lease. Do not extrapolate this result directly to a monthly bill.
