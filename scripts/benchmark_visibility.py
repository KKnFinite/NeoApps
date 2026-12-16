"""Loopback-only visibility benchmark. Run from the checkout to test.

python scripts/benchmark_visibility.py --viewers 50 --output receipt.json
Requires NEOERMAC_TEST_POSTGRES_URL (loopback neoermac_test_*), Chromium and Playwright.
Pass --engine webkit --viewers 2 --login for mobile form authentication.
Use --baseline on a pre-fix tree to record hidden work instead of requiring zero.
"""
import argparse
import asyncio
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
import logging
import math
from pathlib import Path
from socketserver import ThreadingTCPServer
import subprocess
import sys
from threading import Lock, Thread
import time
from unittest.mock import patch

from flask import request
from playwright.async_api import async_playwright
from sqlalchemy import event
from sqlalchemy.engine import make_url

sys.path.insert(0, str(Path.cwd()))
from app.extensions import db
from app.models import Gateway, MotherBrainGoogleLivePollState, SortDateMission
from app.services.google_motherbrain_live_polling import set_google_motherbrain_live_polling_enabled
from scripts.benchmark_neoermac_snapshot import BoundedServer, WireRelay
from tests import test_neoermac_snapshot_pilot as fixture

BOARD = "/neoermac/view-outbound"
STATE = BOARD + "/state"
HEARTBEAT = "/motherbrain/google-live-poll/execute"
INIT = """
let held = false;
Object.defineProperties(document, {
  hidden: {get: () => held},
  visibilityState: {get: () => held ? "hidden" : "visible"}
});
window.visibleTest = value => {
  held = !value;
  document.dispatchEvent(new Event("visibilitychange"));
};
window.watchTail = value => {
  const board = document.querySelector("[data-neoermac-outbound-content]");
  const observe = new MutationObserver(() => {
    if (board.textContent.includes(value)) {
      observe.disconnect();
      window.delivered(value);
    }
  });
  observe.observe(board, {subtree:true,childList:true,characterData:true});
};
"""


@contextmanager
def local_server(count):
    if not fixture.URI:
        raise ValueError("Set NEOERMAC_TEST_POSTGRES_URL to a disposable loopback PostgreSQL database.")
    fixture.assert_disposable(fixture.URI)
    url = make_url(fixture.URI)
    if set(url.query) - {"sslmode", "connect_timeout"}:
        raise ValueError("Only sslmode and connect_timeout are supported in the disposable URL.")
    relay = ThreadingTCPServer(("127.0.0.1", 0), WireRelay)
    relay.target = (url.host, url.port or 5432)
    relay.counts, relay.guard, relay.daemon_threads = Counter(), Lock(), True
    Thread(target=relay.serve_forever, daemon=True).start()
    loopback = url.set(host="127.0.0.1", port=relay.server_address[1]).render_as_string(hide_password=False)
    try:
        with (patch.object(fixture, "URI", loopback),
              patch("requests.sessions.Session.request", side_effect=AssertionError("No external integrations")),
              fixture.disposable_fixture(missions=24, users=count, populated=True, install_pilot=False) as data):
            app, _, _, _ = data
            app.config.update(TEST_LIVE_REFRESH_RATE_LIMIT_ENABLED=True)
            with app.app_context():
                gateway = Gateway.query.filter_by(code="RFD").one()
                set_google_motherbrain_live_polling_enabled(gateway, "night", True)
                # A real, occupied lease keeps every request on the authorized local
                # coordination path. No external spreadsheet reads are needed.
                db.session.add(MotherBrainGoogleLivePollState(
                    gateway_id=gateway.id, sort_name="night", sort_date=fixture.SORT_DATE,
                    lease_token="local-benchmark",
                    lease_expires_at_utc=datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=1),
                ))
                db.session.commit()

                @event.listens_for(db.engine, "before_cursor_execute")
                def record_sql(_conn, _cursor, sql, *_):
                    with relay.guard:
                        relay.counts["sql"] += 1
                        if sql.lstrip().split()[0].upper() in {"UPDATE", "INSERT", "DELETE"}:
                            relay.counts["writes"] += 1

                @event.listens_for(db.engine, "checkout")
                def record_checkout(*_):
                    with relay.guard:
                        relay.counts["checkouts"] += 1

            @app.after_request
            def record_response(response):
                with relay.guard:
                    relay.counts["http"] += 1
                    relay.counts[request.path] += 1
                    relay.counts["response_bytes"] += response.content_length or 0
                    if response.status_code >= 400:
                        relay.counts["errors"] += 1
                    if request.path == HEARTBEAT and response.is_json:
                        relay.counts["lease_" + str(response.json.get("status"))] += 1
                return response

            server = BoundedServer(app)
            worker = Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                yield app, f"http://127.0.0.1:{server.server_port}", relay
            finally:
                server.shutdown()
                server.server_close()
                worker.join()
    finally:
        relay.shutdown()
        relay.server_close()


async def run(options, app, origin, relay):
    count = options.viewers
    mobile = options.engine == "webkit"
    counters = [Counter() for _ in range(count)]
    starts, receipts, errors, phases = {}, {}, [], {}
    # Stagger page setup only. The measured wake and cadence include all viewers at once.
    tab_limit = asyncio.Semaphore(4)
    async with async_playwright() as pw:
        browser = await getattr(pw, options.engine).launch()
        try:
            async def setup(i):
                async with tab_limit:
                    context = await browser.new_context(
                        viewport={"width": 390 if mobile else 1280, "height": 840}, has_touch=mobile, is_mobile=mobile,
                    )
                    if options.login:
                        login = await context.new_page()
                        await login.goto(origin + "/login")
                        await login.locator("[name=email]").fill(f"pilot{i}@example.test")
                        await login.locator("[name=password]").fill(fixture.PASSPHRASE)
                        await login.locator("form button[type=submit]").first.click()
                        await login.wait_for_url(lambda url: "/login" not in url)
                        await login.close()
                    else:
                        client = app.test_client()
                        fixture.set_session(app, client, i)
                        cookie = app.config["SESSION_COOKIE_NAME"]
                        await context.add_cookies([dict(name=cookie, value=client.get_cookie(cookie).value, url=origin)])
                    await context.add_init_script(INIT)
                    await context.clock.install(time=fixture.OPEN - timedelta(minutes=1))
                    await context.clock.pause_at(fixture.OPEN)
                    page = await context.new_page()

                    def receipt(tail):
                        receipts[i, tail] = round(1000 * (time.perf_counter() - starts[i]), 2)

                    await page.expose_function("delivered", receipt)
                    page.on("pageerror", lambda err: errors.append(str(err)))
                    page.on("request", lambda req: counters[i].update([req.url.split("?")[0][len(origin):]]))
                    async with page.expect_response(lambda r: STATE in r.url, timeout=40000) as first:
                        response = await page.goto(origin + BOARD, timeout=50000)
                        assert response.status == 200 and response.url == origin + BOARD, response.url
                    assert (await first.value).status == 200
                    assert await page.locator('[data-neoermac-outbound-content]').count() == 1
                    assert await page.locator("[data-neoermac-outbound-row]").count() == 24
                    return page

            pages = await asyncio.gather(*(setup(i) for i in range(count)))

            async def all_pages(fn):
                await asyncio.gather(*(fn(page) for page in pages))

            def request_count():
                return sum(sum(row.values()) for row in counters)

            async def settled():
                # The browser clock is paused. Allow real HTTP and DOM work to drain.
                until = time.monotonic() + 45
                while time.monotonic() < until:
                    n = request_count()
                    with relay.guard:
                        done = relay.counts["http"]
                    await asyncio.sleep(0.4)
                    if n == request_count() and done >= n:
                        with relay.guard:
                            if done == relay.counts["http"]:
                                return
                raise RuntimeError(("incomplete requests", n, dict(relay.counts)))

            def reset():
                for counter in counters:
                    counter.clear()
                with relay.guard:
                    relay.counts.clear()

            def save(label):
                with relay.guard:
                    row = dict(relay.counts)
                for key in ("http", "checkouts", "sql", "writes", "db_rx_bytes", "db_tx_bytes", "response_bytes", "errors"):
                    row.setdefault(key, 0)
                row["state_requests_by_viewer"] = dict(Counter(c[STATE] for c in counters))
                row["browser_requests"] = request_count()
                row["duplicate_state_requests"] = sum(max(0, c[STATE] - 1) for c in counters)
                phases[label] = row
                print(label, json.dumps(row), flush=True)

            # Browser-managed registration is part of initial navigation.
            await all_pages(lambda p: p.clock.run_for(100))
            await asyncio.sleep(3)
            initial = dict(state=relay.counts[STATE], heartbeat=relay.counts[HEARTBEAT],
                           coordinated=relay.counts["lease_in_progress"])
            print("Initial", initial, flush=True)
            assert initial["state"] == count, initial
            assert initial["coordinated"] == initial["heartbeat"] == count, initial
            assert not relay.counts["errors"], "Unexpected initial HTTP error"

            reset()
            await all_pages(lambda p: p.evaluate("visibleTest(false)"))
            await all_pages(lambda p: p.clock.fast_forward(66_000))
            await settled()
            save("hidden_66s")

            # Exclude the fixture mutation from viewer costs. The database change
            # must be visible in each page, even with simultaneous wake events.
            with app.app_context():
                mission = SortDateMission.query.filter_by(flight_number="UPS8700").one()
                mission.assigned_tail_number = "N999UP"
                db.session.commit()
            await all_pages(lambda p: p.evaluate("watchTail('N999UP')"))
            await asyncio.sleep(5.2)  # Keep the real server cadence guard enabled.
            reset()

            async def resume(i, page):
                starts[i] = time.perf_counter()
                await page.evaluate("""() => {
                    visibleTest(true);
                    window.dispatchEvent(new Event("online"));
                    window.dispatchEvent(new PageTransitionEvent("pageshow", {persisted: true}));
                }""")
                await page.clock.run_for(250)

            await asyncio.gather(*(resume(i, page) for i, page in enumerate(pages)))
            await settled()
            save("resume")
            latency = sorted(receipts.values())
            phases["resume"]["missed_updates"] = count - len(latency)
            phases["resume"]["latency_ms"] = {
                key: latency[math.ceil(q * len(latency)) - 1] if latency else None
                for key, q in (("p50", 0.5), ("p95", 0.95), ("max", 1))
            }
            print("DOM updates", len(latency), phases["resume"]["latency_ms"], flush=True)

            await asyncio.sleep(5.2)
            reset()
            await all_pages(lambda p: p.clock.run_for(5_000))
            await settled()
            save("next_cadence")

            reset()
            await all_pages(lambda p: p.evaluate("visibleTest(false)"))
            app.config["CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE"] = fixture.OPEN + timedelta(hours=5)
            await all_pages(lambda p: p.clock.fast_forward(5 * 3_600_000))
            await settled()
            save("hidden_to_close")

            reset()
            await all_pages(lambda p: p.evaluate("visibleTest(true)"))
            await all_pages(lambda p: p.clock.fast_forward(66_000))
            await settled()
            save("after_close")
            return dict(
                commit=subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip(),
                tracked_edits=bool(subprocess.check_output(["git", "diff", "--name-only", "HEAD"])),
                engine=options.engine, viewers=count, login=options.login, errors=errors, initial=initial, phases=phases,
            )
        finally:
            await browser.close()


def verify(result, baseline):
    assert not result["errors"], result["errors"]
    count = result["viewers"]
    for label, row in result["phases"].items():
        assert not row["writes"] and not row["errors"], (label, row)
        if label in ("resume", "next_cadence"):
            assert row["state_requests_by_viewer"] == {1: count}, (label, row)
            assert row["http"] == row["browser_requests"] == count, (label, row)
            assert not row.get("missed_updates"), (label, row)
        elif label == "hidden_66s" and baseline:
            assert row.get("lease_in_progress") == row["http"] == count, (label, row)
        else:
            absent = ("browser_requests", "http", "checkouts", "sql", "response_bytes", "db_rx_bytes", "db_tx_bytes")
            assert all(row[key] == 0 for key in absent), (label, row)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--viewers", type=int, default=50)
    parser.add_argument("--engine", choices=("chromium", "webkit"), default="chromium")
    parser.add_argument("--login", action="store_true")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--baseline", action="store_true")
    options = parser.parse_args()
    if options.viewers < 1:
        parser.error("Use at least one viewer.")
    logging.getLogger("werkzeug").setLevel(logging.ERROR)
    with local_server(options.viewers) as (app, origin, relay):
        result = asyncio.run(run(options, app, origin, relay))
    options.output.write_text(json.dumps(result, indent=2), encoding="utf-8")
    verify(result, options.baseline)
