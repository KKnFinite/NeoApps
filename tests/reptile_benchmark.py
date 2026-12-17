"""Run with python -m tests.reptile_benchmark on an empty loopback test database."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime
from os import environ
from threading import Barrier
from time import perf_counter
from unittest.mock import patch

from sqlalchemy import event, inspect, create_engine
from sqlalchemy.engine import make_url

from app.extensions import db
from app.models import Crew, GatewayNodeRole, NeoNode, RampState, SortDateCrewAssignment, User
from app.services.access_control import backfill_default_gateway_node_roles
from tests.test_neoreptile import (
    fixtures,
    seed,
    SortDateOperation,
    StaffingAccountIdentity,
    SortDateMission,
)


async def browser_wave(t, clients, oid, statements, windows):
    """Exercise 50 distinct signed-in tabs on the real node, with no external traffic."""
    import asyncio
    import logging
    from threading import Thread
    from time import time
    from playwright.async_api import async_playwright
    from werkzeug.serving import make_server

    logging.getLogger("werkzeug").setLevel(logging.ERROR)
    server = make_server("127.0.0.1", 0, t.app, threaded=True)
    Thread(target=server.serve_forever, daemon=True).start()
    origin = "http://127.0.0.1:" + str(server.server_port)
    errors = []
    network = []
    pages = []
    now = int(time() * 1000)
    windows.return_value = [[now - 60000, now + 600000]]
    async with async_playwright() as pw:
        browser = await pw.chromium.launch()

        async def start(client):
            p = await browser.new_page(service_workers="block", viewport={"width": 390, "height": 844})
            await p.context.add_cookies(
                [dict(name="session", value=client.get_cookie("session").value, url=origin)]
            )

            async def local(route):
                if route.request.url.startswith(origin + "/"):
                    await route.continue_()
                else:
                    await route.abort()

            await p.route("**/*", local)
            p.on("pageerror", lambda error: errors.append(str(error)))
            await p.clock.install()
            await p.goto(origin + "/neoreptile/mine")
            await p.wait_for_selector(".rp-card")
            assert "30" in await p.locator(".rp-card .rp-extra").text_content()
            await p.evaluate("document.dispatchEvent(new Event('freeze'))")
            p.on("request", lambda r: network.append(r.url))
            return p

        for i in range(0, 50, 5):
            pages.extend(await asyncio.gather(*(start(c) for c in clients[i : i + 5])))

        async def all_pages(fn):
            return await asyncio.gather(*(fn(p) for p in pages))

        network.clear()
        statements.clear()
        await all_pages(lambda p: p.clock.fast_forward(66000))
        await asyncio.sleep(0.5)
        print("hidden HTTP", len(network), "SQL", len(statements), flush=True)
        assert not network and not statements
        with t.app.app_context():
            db.session.get(SortDateOperation, oid).window_minutes = 45
            db.session.commit()
        statements.clear()
        started = perf_counter()
        await all_pages(lambda p: p.evaluate("document.dispatchEvent(new Event('resume'))"))
        await all_pages(
            lambda p: p.wait_for_function(
                "document.querySelector('.rp-card .rp-extra').textContent.includes('Window · 45')"
            )
        )
        print(
            "50 updated, resume HTTP",
            len(network),
            "SQL",
            len(statements),
            "last tab ms",
            int((perf_counter() - started) * 1000),
            flush=True,
        )
        assert len(network) == 50 and all(u.endswith("/neoreptile/state/mine") for u in network), (
            network[:5]
        )
        network.clear()
        statements.clear()
        await all_pages(lambda p: p.clock.fast_forward(650000))
        await asyncio.sleep(0.5)
        print(
            "after close HTTP",
            len(network),
            "SQL",
            len(statements),
            "JS errors",
            len(errors),
            flush=True,
        )
        assert not network and not statements and not errors, (network[:5], errors[:2])
        await browser.close()
    server.shutdown()


@contextmanager
def measure_loopback(url):
    """Count TCP payloads on disposable PostgreSQL without saving packet contents."""
    import socket
    from select import select
    from socketserver import BaseRequestHandler, ThreadingTCPServer
    from threading import Lock, Thread

    totals = [0, 0]
    lock = Lock()

    class Relay(BaseRequestHandler):
        def handle(self):
            with socket.create_connection(("127.0.0.1", url.port or 5432)) as server:
                peers = [self.request, server]
                for peer in peers:
                    peer.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                while True:
                    for source in select(peers, [], [])[0]:
                        data = source.recv(65536)
                        if not data:
                            return
                        side = peers.index(source)
                        with lock:
                            totals[side] += len(data)
                        peers[1 - side].sendall(data)

    with ThreadingTCPServer(("127.0.0.1", 0), Relay) as proxy:
        proxy.daemon_threads = True
        thread = Thread(target=proxy.serve_forever, daemon=True)
        thread.start()
        try:
            yield url.set(port=proxy.server_address[1]), totals
        finally:
            proxy.shutdown()
            thread.join()


def run():
    url = make_url(environ["NEOSTAFFING_TEST_POSTGRES_URL"])
    if (
        url.host != "127.0.0.1"
        or url.database != "neostaffing_test_reptile"
        or url.query
        or not url.drivername.startswith("postgresql")
        or inspect(create_engine(url)).get_table_names()
    ):
        raise RuntimeError("Use an empty loopback neostaffing_test_reptile database.")
    with measure_loopback(url) as (measured, totals):
        run_fixture(measured, totals)


def run_fixture(url, totals):
    create = fixtures.create_app

    def create_test(config):
        config.SQLALCHEMY_DATABASE_URI = url.render_as_string(hide_password=False)
        return create(config)

    t = fixtures.GatewayShellTest()
    with patch.object(fixtures, "create_app", side_effect=create_test):
        t.setUp()
    op = seed(t.gateway, t.user, 51, 50)
    oid = op.id
    clients = []
    links = {}
    for i in range(2, 52):
        user = User(username="test-" + str(i), password_hash=t.user.password_hash, role="operator")
        c = Crew(gateway_id=t.gateway.id, name="Test " + str(i))
        db.session.add_all([user, c])
        db.session.flush()
        member = backfill_default_gateway_node_roles(user, role="operator")
        links["p" + str(i)] = c.id
        db.session.merge(
            StaffingAccountIdentity(user_id=user.id, person_id=i, state="linked", evidence="test")
        )
        db.session.add(
            SortDateCrewAssignment(
                sort_date_mission_id=(i - 1) * 2,
                aircraft_section="topside",
                crew_id=c.id,
                assigned_at_utc=datetime.utcnow(),
            )
        )
        client = t.app.test_client()
        with t.client.session_transaction() as session:
            original = dict(session)
        with client.session_transaction() as session:
            session.update(original)
            session["_user_id"] = str(user.id)
        clients.append(client)
    db.session.add(RampState(gateway_id=t.gateway.id, scope="node", data={"links": links}))
    db.session.commit()
    role_id = (
        GatewayNodeRole.query.filter_by(
            gateway_membership_id=member.id, node_id=NeoNode.query.filter_by(code="reptile").one().id
        )
        .one()
        .id
    )
    db.session.remove()
    engine = db.engine
    t.context.pop()
    statements = []

    @event.listens_for(engine, "before_cursor_execute")
    def count(conn, cursor, statement, params, context, many):
        statements.append(len(statement.encode()))

    path = "/neoreptile/state/mine"

    def wave(title, versions=None, expected=200):
        totals[:] = [0, 0]
        barrier = Barrier(50)
        statements.clear()

        def fetch(i):
            headers = {"X-Reptile-Live": "1"}
            if versions:
                headers["If-None-Match"] = versions[i]
            barrier.wait(timeout=20)
            start = perf_counter()
            resp = clients[i].get(path, headers=headers)
            ms = int((perf_counter() - start) * 1000)
            assert resp.status_code == expected, (resp.status_code, resp.location, resp.data[:120])
            if expected == 200:
                data = resp.json["data"]
                assert (
                    not data["editor"] and data["me"] == "p" + str(i + 2) and len(data["rows"]) == 1
                ), data["me"]
                assert data["rows"][0]["id"] == 2 * (i + 1)
                assert data["rows"][0]["win"] == (30 if versions else (15 if i >= 3 else 0))
            return ms, len(resp.data), resp.headers.get("ETag")

        with ThreadPoolExecutor(50) as pool:
            results = list(pool.map(fetch, range(50)))
        print(
            title,
            "requests",
            len(results),
            "SQL",
            len(statements),
            "SQL text B",
            sum(statements),
            "HTTP body B",
            sum(r[1] for r in results),
            "PG sent/received B",
            *totals,
            "p50 ms",
            sorted(results)[24][0],
            "max ms",
            max(results)[0],
            "p95 ms",
            sorted(results)[47][0],
            flush=True,
        )
        return [r[2] for r in results]

    with (
        patch(
            "app.neonodes.neoreptile.routes.current_operational_sort_operation",
            side_effect=lambda g: db.session.get(SortDateOperation, oid),
        ),
        patch(
            "app.neonodes.neoreptile.routes.physical_poll_windows", return_value=[[0, 9999999999999]]
        ) as windows,
    ):
        t.context.push()
        initial = wave("initial")
        wave("unchanged", initial, 304)
        op = db.session.get(SortDateOperation, oid)
        op.first_wave_window_minutes = op.second_wave_window_minutes = op.window_minutes = 30
        db.session.commit()
        versions = wave("changed", initial)
        t.context.pop()
        if environ.get("REPTILE_BROWSER_50") == "1":
            import asyncio

            asyncio.run(browser_wave(t, clients, oid, statements, windows))
            versions[-1] = clients[-1].get(path).headers["ETag"]
        # Exercise genuine operator sessions and both route layers before revocation.
        operator = clients[0]
        assert operator.get("/neoreptile").location.endswith("/mine")
        for page in ("crews", "settings"):
            assert operator.get("/neoreptile/" + page).status_code == 403
            assert operator.get("/neoreptile/state/" + page).status_code == 403
        sim = "/neoreptile/state/sim"
        board = operator.get(sim).json
        assert not board["data"]["editor"] and len(board["data"]["rows"]) == 100
        change = {"mission": 2, "field": "slot", "section": "topside", "value": "p3"}
        assert operator.post(sim, json={"version": board["version"], "change": change}).status_code == 403
        mine = operator.get(path).json
        assert operator.post(path, json={"version": mine["version"], "change": change}).status_code == 403
        assert operator.post(path, json={
            "version": mine["version"], "change": {"mission": 4, "field": "rlc", "value": "23:40"}
        }).status_code == 403
        print("operator landing, simulator visibility, management and ownership boundaries passed")
        another = t.app.test_client()
        another.set_cookie("session", clients[-1].get_cookie("session").value)
        assert another.get(path).headers["ETag"] == versions[-1]
        # A simultaneous duplicate must produce one edit, with one stale rejection.
        rev = clients[0].get(path).json["version"]
        duplicate = t.app.test_client()
        duplicate.set_cookie("session", clients[0].get_cookie("session").value)
        barrier = Barrier(2)

        def record(client):
            barrier.wait(timeout=5)
            return client.post(
                path, json={"version": rev, "change": {"mission": 2, "field": "rlc", "value": "23:38"}}
            ).status_code

        with ThreadPoolExecutor(2) as workers:
            codes = sorted(workers.map(record, [clients[0], duplicate]))
        print("concurrent supervisor writes", codes, flush=True)
        assert codes == [200, 409]
        t.context.push()
        db.session.get(GatewayNodeRole, role_id).role = "watcher"
        db.session.commit()
        db.session.remove()
        t.context.pop()
        for client in [clients[-1], another]:
            assert client.get(path).status_code in (302, 403)
            assert client.post(
                path,
                json={
                    "version": versions[-1].strip('"'),
                    "change": {"field": "rlc", "mission": 100, "value": "02:33"},
                },
            ).status_code in (302, 403)
        t.context.push()
        assert not db.session.get(SortDateMission, 100).ramp_load_completed_at_utc
        t.context.pop()
        windows.return_value = []
        assert clients[0].get(path, headers={"X-Reptile-Live": "1"}).status_code == 409
        print("revocation, two sessions and physical close passed")
    engine.dispose()


if __name__ == "__main__":
    run()
