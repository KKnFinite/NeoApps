"""Authenticated browser checks against disposable in-memory operations. Run as a module."""

from unittest.mock import patch
from tests.test_neoreptile import (
    seed,
    fixtures,
    db,
    SortDateOperation,
    SortDateMission,
    StaffingUnit,
    StaffingWorkAssignment,
)
from app.models import MasterFlightSchedule
from app.models.neorain_load_planner_contact import NeoRainLoadPlannerContact
from app.neonodes.neorain.services import _LOAD_PLANNER_UNIT_PATH
from datetime import time
import time as clock
from werkzeug.serving import make_server
import threading
from playwright.sync_api import sync_playwright
from pathlib import Path
import logging

logging.getLogger("werkzeug").setLevel(logging.ERROR)
t = fixtures.GatewayShellTest()
t.setUp()
op = seed(t.gateway, t.user, 8, 20)
oid = op.id
parent = None
for kind, unit in zip(["sort", "operation", "department", "work_area"], _LOAD_PLANNER_UNIT_PATH):
    parent = StaffingUnit(unit_type=kind, name=unit, parent_id=parent.id if parent else None)
    db.session.add(parent)
    db.session.flush()
StaffingWorkAssignment.query.filter_by(person_id=8).one().work_area_unit_id = parent.id
db.session.add(
    NeoRainLoadPlannerContact(gateway_id=t.gateway.id, staffing_person_id=8, radio_channel="8")
)
for i in range(8):
    m = db.session.get(SortDateMission, 2 * (i + 1))
    m.master_flight_schedule = MasterFlightSchedule(
        gateway_id=t.gateway.id,
        gateway_code="RFD",
        mission_type="departure",
        flight_number=m.flight_number,
        origin="RFD",
        destination=m.destination,
        sort_name="night",
        active_days="mon",
        planned_time_local=m.planned_datetime_local.time(),
        load_planner_person_id=8,
    )
    m.pure_pull_time_local = time(22, 10)
    m.mix_pull_time_local = time(22, 35)
db.session.commit()
now = int(clock.time() * 1000)
periods = [[now - 30000, now + 600000]]
output = Path("instance/reptile")
output.mkdir(parents=True, exist_ok=True)
with (
    patch(
        "app.neonodes.neoreptile.routes.current_operational_sort_operation",
        side_effect=lambda g: db.session.get(SortDateOperation, oid),
    ),
    patch("app.neonodes.neoreptile.routes.physical_poll_windows", side_effect=lambda *args: periods),
):

    def submit(mid, field, value, section="", page="sim", key=""):
        u = "/neoreptile/state/" + page
        v = t.client.get(u).json["version"]
        r = t.client.post(
            u,
            json=dict(
                version=v, change=dict(mission=mid, field=field, value=value, section=section, key=key)
            ),
        )
        assert r.status_code == 200, r.data[:150]

    for mid in (2, 4, 6, 8):
        submit(mid, "slot", "p1", "topside" if mid == 2 else "front_p")
        submit(mid, "report", "22:30")
    submit(2, "v34", "12")
    submit(2, "slot", "p1", "belly_34")
    submit(1, "slot", "p1", "topside")
    submit(1, "v31", "10")
    submit(1, "slot", "p2", "belly_31")
    submit(3, "slot", "p3", "front_p")
    submit(4, "slot", "VOID", "rear_p")
    submit(5, "v34", "0")
    submit(6, "apu", True)
    submit(7, "slot", "p1", "topside")
    submit(8, "slot", "p2", "topside")
    submit(3, "block_in", "21:45")
    submit(3, "walk", "22:26")
    submit(10, "rlc", "00:15")
    submit(1, "nick", "Duke", page="crews", key="p3")
    srv = make_server("127.0.0.1", 0, t.app)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = "http://127.0.0.1:" + str(srv.server_port)
    with sync_playwright() as pw:
        for engine in [pw.chromium, pw.webkit]:
            periods[:] = [[now - 30000, now + 600000]]
            if engine.name == "webkit":
                submit(2, "done", False, "belly_34", page="mine")
                submit(2, "order", [], key="p1")
            b = engine.launch()
            p = b.new_page(viewport=dict(width=1440, height=900), service_workers="block")
            p.set_default_timeout(3000)
            p.context.add_cookies(
                [dict(name="session", value=t.client.get_cookie("session").value, url=url)]
            )
            errors = []
            p.on("pageerror", lambda err: errors.append(str(err)))
            p.on(
                "response",
                lambda r: print(r.status, r.url[:100], flush=True) if r.status >= 400 else None,
            )
            p.route(
                "**/*",
                lambda route: route.continue_() if route.request.url.startswith(url) else route.abort(),
            )

            def go(page):
                p.goto(url + "/neoreptile/" + page)
                p.wait_for_selector("#rp-body > *")

            def button(title):
                p.get_by_role("button", name=title, exact=True).first.click()

            def field(title):
                return p.get_by_label(title, exact=True)

            def saved():
                p.wait_for_function('!document.querySelector("#reptile").inert')
                assert not p.locator("#rp-feedback").inner_text(), p.locator("#rp-feedback").inner_text()

            def verify():
                p.wait_for_timeout(100)
                problem = p.evaluate(
                    """()=>[...document.querySelectorAll("html,.rp,.rp-scroll,.rp-panel,.rp-table td,.rp-table th,.rp-table input:not([type=checkbox]),.rp-table select")].filter(e=>e.scrollWidth>e.clientWidth+1).map(e=>[e.tagName,e.title,e.className,e.scrollWidth-e.clientWidth])"""
                )
                assert not problem, problem[:3]
                assert not errors, errors

            def capture(screen):
                p.screenshot(path=str(output / (engine.name + screen + ".png")))

            widths = [1440, 320, 375, 390, 430, 768, 1024, 1366, 1920]
            go("sim")
            for direction in ("Unload", "Load"):
                button(direction)
                for w in widths:
                    p.set_viewport_size(dict(width=w, height=900))
                    p.wait_for_timeout(120)
                    if w < 1050:
                        button("Expand All")
                    if w == 1440 and direction == "Load":
                        button("+ UPS1001")
                    verify()
                    if w in (390, 1440):
                        capture(direction + str(w))
                    button("Collapse All")
                print(engine.name, direction, "9 widths passed", flush=True)
            p.locator("[data-operational-sidebar-toggle]").first.click()
            p.wait_for_timeout(330)
            verify()
            p.locator("[data-operational-board-toggle]:visible").first.click()
            p.wait_for_timeout(330)
            verify()
            p.locator("[data-operational-board-toggle]:visible").first.click()
            p.wait_for_timeout(330)
            assert "Taylor Wright" in p.locator("#rp-body").inner_text()
            ordered = p.locator("tr[data-flight]").evaluate_all("a=>a.map(x=>x.dataset.flight)")
            field("Highlight supervisor").select_option("p1")
            field("UPS1004 Front P priority").select_option("2")
            saved()
            assert field("UPS1004 Front P priority").input_value() == "2"
            assert p.locator("tr[data-flight]").evaluate_all("a=>a.map(x=>x.dataset.flight)") == ordered
            go("mine")

            def load_jobs():
                return p.locator(".rp-deck .rp-panel").nth(1).locator("article")

            assert load_jobs().evaluate_all("a=>a.map(x=>x.dataset.flight)") == [
                "UPS1001",
                "UPS1004",
                "UPS1002",
                "UPS1003",
            ]
            button("Complete")
            saved()
            assert "CURRENT" in p.locator('article[data-flight="UPS1004"]').inner_text()
            assert "CURRENT" not in p.locator('article[data-flight="UPS1001"]').inner_text()
            for page in ["mine", "crews", "settings"]:
                go(page)
                for w in widths:
                    p.set_viewport_size(dict(width=w, height=900))
                    verify()
                    if w in (1440, 390):
                        capture(page + str(w))
                print(engine.name, page, "9 widths passed", flush=True)
            go("sim")
            field("UPS0601 Block-In").fill("2133")
            saved()
            assert field("UPS0601 Block-In").input_value() == "21:33"
            assert p.evaluate('document.activeElement.getAttribute("aria-label")') == "UPS0601 Voids"
            field("UPS0601 31 volume").fill("0")
            p.keyboard.press("Tab")
            saved()
            assert field("UPS0601 31 crew").count() == 0
            field("UPS0601 31 volume").fill("10")
            p.keyboard.press("Tab")
            saved()
            assert field("UPS0601 31 crew").input_value() == ""
            go("mine")
            reads = []
            p.on(
                "request",
                lambda r: (
                    reads.append(r.url) if "/neoreptile/state/" in r.url and r.method == "GET" else None
                ),
            )
            p.clock.install()
            p.evaluate("document.dispatchEvent(new Event('freeze'))")
            p.clock.fast_forward(66000)
            p.wait_for_timeout(150)
            assert not reads, reads
            submit(2, "report", "22:08" if engine.name == "chromium" else "22:16")
            p.evaluate("document.dispatchEvent(new Event('resume'))")
            p.wait_for_function(
                "t=>document.querySelector('article[data-flight=UPS1001]').innerText.includes(t)",
                arg="22:08" if engine.name == "chromium" else "22:16",
            )
            assert len(reads) == 1, reads
            p.clock.fast_forward(650000)
            p.wait_for_timeout(150)
            assert len(reads) == 1, reads
            assert not errors, errors
            print(
                engine.name,
                "priority move, current, time advance, volume release, freeze/resume, cutoff passed",
                flush=True,
            )
            b.close()
    srv.shutdown()
