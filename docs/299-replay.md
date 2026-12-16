# Writer contention replay for #299

**Full synchronization against an already current schema reproduced the incident without any restrictive application table lock.** The Tunnel Conductor save needed `SELECT gateways.id FROM gateways WHERE gateways.id = 1 FOR UPDATE`. PostgreSQL reported a `transactionid` wait. In sustained runs, `pg_blocking_pids` identified the release connection as the blocker. The separate observer caught it doing catalog work. The only Gunicorn worker stalled on the save, queued unrelated HTTP requests, then timed out. A PostgreSQL backend can keep waiting after its worker dies.

At 60 ms, 12 of 896 baseline HTTP attempts ended in disconnected saves across 16 trials. The candidate completed all 2,664 HTTP attempts across 16 trials, including 333 persisted saves. The candidate retained the long migration transaction and serialization while moving the conflicting row locks to the receipt boundary. No worker timed out in any candidate trial. Genuine mission repairs still blocked readers for over 21 seconds. **Keep disruptive DDL and data repairs in a confirmed quiet window.** See [release protocol, production observations and recovery](release-writer-safety.md) for scope and limitations.

## Reproduction

Linux on WSL, Python 3.12.3, PostgreSQL 16.15 and Gunicorn 26.0.0 with one synchronous worker and a 30 s timeout. Use only an isolated, disposable local PostgreSQL cluster with a test administrator able to create roles and databases. The example assumes the local test environment has project dependencies, Git and Gunicorn installed. Keep all production credentials out of this environment.

```bash
export NEOERMAC_TEST_POSTGRES_URL='postgresql://postgres@127.0.0.1:56299/neoermac_test_299?sslmode=disable'
python -m tests.release_writer_replay --delay 60 --rounds 7 --repeat 2
python -m tests.release_writer_replay --delay 60 --rounds 7 --repeat 2 --sustain
# Additional candidate-only stress
python -m tests.release_writer_replay --delay 96 --change full --repeat 2 --sustain
```

For the baseline, extract `git archive 888e357f` and copy only `tests/release_replay.py` and `tests/release_writer_replay.py` from this change into the extracted tests directory. Run the two 60 ms commands there and on the candidate. Each command provisions an independent database, release ledger, commissioned migrator, writer, archiver and coordinator, production policy functions, grants and a signed-in synthetic user. The worker stays on the starting code while temporary Git commits exercise the real migration and receipt gates. The synthetic Sort has 60 missions, a pull roster and one ULD request. Sektor uses native operations.

* **full** changes an unreviewed application input (`neosektor_live_counts.py`) with a comment. **model** changes a model input with a comment. Both trigger full sync of a current schema. **app** reverses equivalent comparison operands in reviewed `arrival_variance.py` to exercise schema reuse. **repair** drops the mission arrival-status check in the disposable fixture and forces genuine restoration, then verifies validation.
* A TCP relay delays each server-to-migrator receive chunk by 60 ms to approximate the observed full-command duration. Operational connections are direct. This setting is an injected sensitivity test. It does not measure production RTT. Parallel local runs share a host, so scheduling and caches affect absolute timings. The host does not emulate Render CPU limits.
* A warmup verifies every endpoint and saves STOP SIGN. After the first Gateway lookup begins, an authenticated Dispatch read anchors the completion gap. Each wave starts a versioned Tunnel Conductor STOP SIGN save and simultaneous reads of MotherBrain Parking Plan, Raiden state, Rain outbound revision, Dispatch revision, Ermac D1, Sektor Driver Routing and RFD navigation. Two independent queries check 60 missions and one ULD. The next wave starts when all ten finish. Fixed runs use seven waves. Sustained runs continue for at least seven waves and through release exit. A blocked worker reduces the number of waves. The load is synthetic. Request counts depend on response speed.
* Each trial compares persisted STOP SIGN version and value to acknowledged saves and verifies the new receipt using the restricted login. A failed operational migration first has to pass the previous receipt gate and reject the new SHA. Only the disposable harness then retries without load and checks the new gate. Timings exclude initial commissioning, subsequent gates and recovery.

## Measurements

B is baseline and C is candidate. The suffix identifies the repetition. All times in the trial tables are milliseconds. Wall covers the release subprocess including startup. Tx spans first to last samples of an open release transaction, including setup transactions, so it can exceed the continuous outer transaction. Locks lists unique restrictive public application table/mode pairs and the longest observed span. The observer tracks Share, ShareRowExclusive, Exclusive and AccessExclusive modes, plus advisory locks separately. Every observed restrictive table lock was `AccessExclusiveLock` on `sort_date_missions`.

Wait is the longest sampled blocking span for an operational statement within one wave, excluding autovacuum and release-side waits. Samples use an 8 ms sleep plus query costs. Brief waits may be missed and a continuing wait can span waves. Zero means no positive duration sampled. HTTP includes failed attempts, uses the median and nearest-rank p95, and excludes warmups and direct SQL. Gap is the longest interval between consecutive successful HTTP completions including the anchor. Saves counts acknowledged and persisted writes over attempts. The final column counts worker timeouts and HTTP transport failures. There were **zero HTTP 5xx responses** from direct Gunicorn. Disconnections were observed as `RemoteDisconnected` on the save. No external HTTP proxy was simulated.

### Sustained traffic

| Run | Input | Wall / Tx | Locks / ms | Wait | HTTP median / p95 / max | Gap | Saves | Timeouts / failed |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| B1 | full | 46892 / 41000 | 0 / 0 | 38780 | 447 / 38291 / 39071 | 36864 | 6 / 7 | 1 / 1 |
| B1 | app | 10010 / 4564 | 0 / 0 | 0 | 446 / 767 / 791 | 262 | 7 / 7 | 0 / 0 |
| B1 | model | 45861 / 40999 | 0 / 0 | 37559 | 461 / 36848 / 37860 | 36271 | 6 / 7 | 1 / 1 |
| B1 | repair | 44656 / 39717 | 1 / 21195 | 37258 | 296 / 38018 / 38459 | 37576 | 6 / 7 | 1 / 1 |
| B2 | full | 41962 / 39138 | 0 / 0 | 34600 | 209 / 34358 / 34797 | 34063 | 6 / 7 | 1 / 1 |
| B2 | app | 7009 / 4026 | 0 / 0 | 0 | 298 / 508 / 581 | 192 | 7 / 7 | 0 / 0 |
| B2 | model | 43662 / 39877 | 0 / 0 | 36066 | 359 / 35584 / 36151 | 34897 | 6 / 7 | 1 / 1 |
| B2 | repair | 43479 / 39640 | 1 / 21286 | 37465 | 298 / 37981 / 38681 | 37610 | 6 / 7 | 1 / 1 |
| C1 | full | 36076 / 30060 | 0 / 0 | 25 | 401 / 714 / 840 | 285 | 44 / 44 | 0 / 0 |
| C1 | app | 8458 / 4221 | 0 / 0 | 0 | 433 / 1056 / 1218 | 727 | 7 / 7 | 0 / 0 |
| C1 | model | 34746 / 29520 | 0 / 0 | 49 | 404 / 697 / 788 | 272 | 44 / 44 | 0 / 0 |
| C1 | repair | 34370 / 29791 | 1 / 21651 | 21623 | 422 / 22049 / 22398 | 21749 | 11 / 11 | 0 / 0 |
| C2 | full | 33775 / 28760 | 0 / 0 | 34 | 212 / 409 / 725 | 253 | 74 / 74 | 0 / 0 |
| C2 | app | 6853 / 4058 | 0 / 0 | 0 | 252 / 398 / 433 | 160 | 8 / 8 | 0 / 0 |
| C2 | model | 30826 / 27855 | 0 / 0 | 0 | 220 / 388 / 623 | 326 | 74 / 74 | 0 / 0 |
| C2 | repair | 31735 / 28509 | 1 / 21174 | 21114 | 305 / 21174 / 21604 | 21152 | 15 / 15 | 0 / 0 |

The baseline blocked a Gateway writer in every full, model and repair trial. Plain application reads queued behind the worker even without a conflicting table lock. Candidate full and model runs saw only short late Gateway waits. In C1 repair a mission-dependent HTTP query blocked for 21,623 ms. C2 repair blocked an independent mission read for 21,114 ms and the worker for 21,077 ms. PostgreSQL logged a Gateway row conflict on the final `FOR SHARE NOWAIT`. The migration rolled back, prior and pending receipt gates gave the required results, all 15 saves persisted and the quiet retry validated the restored constraint. This is why checking a few early requests alone is insufficient.

Across the eight current-schema full and model trials per version, all eight baseline trials had a blocked Gateway writer and a worker timeout. Three candidate trials sampled a brief Gateway writer wait (25, 34 and 49 ms). No application reader lock wait was observed for either version in these trials. There were no sampled operational waits in the eight reviewed application trials. In the four candidate repair trials, the two sustained trials sampled three blocked reader statements in total. A single wait can be observed in consecutive waves after a worker dies, so counts for the baseline are reported by trial.

Separately, three samples of PostgreSQL maintenance waiting on transaction IDs involved autovacuum on the disposable Sektor state table, with a longest observed span of 2,748 ms. These were excluded from the operational wait figures.

### Fixed seven-wave comparison

| Run | Input | Wall / Tx | Locks / ms | Wait | HTTP median / p95 / max | Gap | Saves | Timeouts / failed |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| B1 | full | 42219 / 38927 | 0 / 0 | 35196 | 220 / 34835 / 35240 | 34475 | 6 / 7 | 1 / 1 |
| B1 | app | 7032 / 3934 | 0 / 0 | 0 | 252 / 442 / 473 | 149 | 7 / 7 | 0 / 0 |
| B1 | model | 42484 / 39425 | 0 / 0 | 36026 | 317 / 35277 / 36053 | 34469 | 6 / 7 | 1 / 1 |
| B1 | repair | 42809 / 38912 | 1 / 21181 | 37391 | 384 / 38989 / 39536 | 37442 | 6 / 7 | 1 / 1 |
| B2 | full | 46058 / 40628 | 0 / 0 | 38259 | 497 / 38034 / 39221 | 37398 | 6 / 7 | 1 / 1 |
| B2 | app | 10075 / 4569 | 0 / 0 | 0 | 327 / 560 / 598 | 191 | 7 / 7 | 0 / 0 |
| B2 | model | 46191 / 40716 | 0 / 0 | 38638 | 472 / 38403 / 39295 | 37000 | 6 / 7 | 1 / 1 |
| B2 | repair | 46066 / 41137 | 1 / 21568 | 38846 | 519 / 40303 / 40988 | 38917 | 6 / 7 | 1 / 1 |
| C1 | full | 35209 / 29960 | 0 / 0 | 0 | 409 / 784 / 800 | 271 | 7 / 7 | 0 / 0 |
| C1 | app | 9440 / 4658 | 0 / 0 | 0 | 440 / 772 / 816 | 301 | 7 / 7 | 0 / 0 |
| C1 | model | 34611 / 29667 | 0 / 0 | 0 | 413 / 730 / 772 | 257 | 7 / 7 | 0 / 0 |
| C1 | repair | 34655 / 29384 | 1 / 21663 | 0 | 389 / 644 / 807 | 280 | 7 / 7 | 0 / 0 |
| C2 | full | 32742 / 28249 | 0 / 0 | 0 | 255 / 430 / 508 | 160 | 7 / 7 | 0 / 0 |
| C2 | app | 7139 / 3946 | 0 / 0 | 0 | 241 / 372 / 426 | 161 | 7 / 7 | 0 / 0 |
| C2 | model | 30726 / 28079 | 0 / 0 | 0 | 245 / 394 / 435 | 137 | 7 / 7 | 0 / 0 |
| C2 | repair | 31740 / 28558 | 1 / 21407 | 0 | 356 / 764 / 868 | 549 | 7 / 7 | 0 / 0 |

Early candidate waves finished before the genuine repair lock became relevant. The sustained runs above include the later portion of the transaction.

### Additional slow-link control

S is the candidate with 96 ms delay. Both commands exceeded the worker timeout by over 17 seconds. All 198 acknowledged saves persisted.

| Run | Input | Wall / Tx | Locks / ms | Wait | HTTP median / p95 / max | Gap | Saves | Timeouts / failed |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| S1 | full | 47314 / 43921 | 0 / 0 | 0 | 233 / 445 / 595 | 283 | 106 / 106 | 0 / 0 |
| S2 | full | 47786 / 44267 | 0 / 0 | 0 | 284 / 495 / 655 | 387 | 92 / 92 | 0 / 0 |

### PostgreSQL traffic per migration

The relay counts completed top-level SQL commands (including transaction control) from PostgreSQL CommandComplete messages. Trips are ReadyForQuery messages excluding startup, checked against the number of frontend simple Query messages. They do not count internal function statements or TCP packets. Bytes cover plaintext migration protocol payload in each direction, excluding operational clients and the observers.

| Code | Path | SQL / trips | Sent bytes | Received bytes | Advisory lock span ms |
| --- | --- | --- | --- | --- | --- |
| B | full + model | 583 / 583 | 368379 | 1054006–1054017 | 38058–40140 |
| C | full + model | 399 / 399 | 293219 | 1044903–1044915 | 27008–29198 |
| B | app | 45 / 45 | 12307 | 300539 | 3059–3710 |
| C | app | 44 / 44 | 12385 | 300634 | 3090–3780 |
| B | repair | 584 / 584 | 368594 | 1053739–1053750 | 38033–40281 |
| C | repair committed | 400 / 400 | 293434 | 1044636–1044648 | 27706–28929 |
| C | repair rolled back | 398 / 399 | 293248 | 1044643 | 27656 |
| S | full at 96 ms | 399 / 399 | 293219 | 1044916 | 42534–42899 |

Full current-schema synchronization saved 184 commands and round trips (31.6%) per release. Catalog result sets still dominate received bytes. The release advisory lock continued to serialize migrations. No operational advisory-lock wait was observed. A quiet deployment alone cannot demonstrate active-Sort reliability.
