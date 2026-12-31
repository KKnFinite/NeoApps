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
from app.models import MasterFlightSchedule, RampState
from app.models.neorain_load_planner_contact import NeoRainLoadPlannerContact
from app.neonodes.neorain.services import _LOAD_PLANNER_UNIT_PATH
from datetime import datetime, time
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
        # A browser save uses its own session. Read its committed version.
        db.session.expire_all()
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
            p.set_default_timeout(6500)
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
                p.wait_for_function('!document.querySelector("#reptile").hasAttribute("aria-busy") && !Number(document.querySelector("#reptile").dataset.pending)')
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

            # Confirm the same inherited supervisor via the real picker.
            db.session.expire_all()
            state = db.session.get(RampState, (t.gateway.id, f"sort:{oid}"))
            state.data = {**state.data, "source": {**state.data["source"], "8": "carry"}}
            dep = db.session.get(SortDateMission, 8)
            dep.eta_datetime_utc = datetime(2026, 4, 13, 5, 30)
            db.session.commit()
            go("sim")
            button("Load")
            row = p.locator('tr[data-flight="UPS1004"]')
            assert "00:30" in row.inner_text() and "00:45" not in row.inner_text()
            field("UPS1004 Topside").click()
            with p.expect_response(lambda r: r.request.method == "POST"):
                p.locator('dialog button[value="p2"]').click()
            saved()
            db.session.expire_all()
            assert state.data["source"]["8"] == "manual"
            dep.eta_datetime_utc = None
            db.session.commit()

            # A replacement aircraft must still be actionable in both views.
            submit(1, "walk", "22:20")
            db.session.expire_all()
            arrival = db.session.get(SortDateMission, 1)
            original = arrival.assigned_tail_number
            arrival.assigned_tail_number = "N444UP"
            db.session.commit()
            go("mine")
            assert "22:20" not in p.locator('article[data-flight="UPS0601"]').inner_text()
            go("sim")
            button("Unload")
            assert field("UPS0601 Walk").input_value() == ""
            arrival.assigned_tail_number = original
            db.session.commit()
            submit(1, "walk", "")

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
                print(engine.name, direction, len(widths), "widths passed", flush=True)
            p.locator("[data-operational-sidebar-toggle]").first.click()
            p.wait_for_timeout(330)
            verify()
            p.locator("[data-operational-board-toggle]:visible").first.click()
            p.wait_for_timeout(330)
            verify()
            p.locator("[data-operational-board-toggle]:visible").first.click()
            p.wait_for_timeout(330)
            assert "Taylor Wright" in p.locator("#rp-body").inner_text()
            assert "rp-clash" in field("UPS1001 Topside").get_attribute("class")
            assert "rp-clash" not in (field("UPS1001 34/AB crew").get_attribute("class") or "")
            assert p.locator(".rp-scroll").evaluate("""box => {
                const tiers = [...box.querySelectorAll("thead tr")];
                const before = tiers.map(row => row.getBoundingClientRect().top);
                box.scrollTop = 240;
                const frozen = box.scrollTop > 0 && tiers.length === 2 &&
                    tiers.every((row,i) => Math.abs(row.getBoundingClientRect().top-before[i]) < 1);
                box.scrollTop = 0;
                return frozen;
            }""")
            field("Search flights or crews").fill("Bennett")
            assert p.locator("tr[data-flight]").count() == 4
            field("Search flights or crews").fill("")
            button("Dynamic")
            saved()
            assert p.get_by_role("button", name="Dynamic", exact=True).get_attribute("aria-pressed") == "true"
            assert p.locator("tr[data-flight]").last.get_attribute("data-flight") == "UPS1005"
            button("Fixed")
            saved()
            ordered = p.locator("tr[data-flight]").evaluate_all("a=>a.map(x=>x.dataset.flight)")
            field("Highlight supervisor").click()
            field("Filter crew options").fill("AB")
            field("Filter crew options").press("Enter")
            assert field("Highlight supervisor").inner_text() == "Alex Bennett"
            if engine.name == "webkit":
                p.set_viewport_size(dict(width=375, height=844))
                button("Expand All")
            field("UPS1004 Front P priority").select_option("2")
            saved()
            assert field("UPS1004 Front P priority").input_value() == "2"
            assert p.locator("tr[data-flight]").evaluate_all("a=>a.map(x=>x.dataset.flight)") == ordered
            verify()
            field("UPS1004 Front P priority").scroll_into_view_if_needed()
            capture("Priority")
            go("mine")

            def load_jobs():
                return p.locator(".rp-deck .rp-panel").nth(1).locator("article")

            assert load_jobs().evaluate_all("a=>a.map(x=>x.dataset.flight)") == [
                "UPS1001",
                "UPS1004",
                "UPS1002",
                "UPS1003",
            ]
            capture("PersonalOrder")
            button("Complete")
            saved()
            assert "CURRENT" in p.locator('article[data-flight="UPS1004"]').inner_text()
            assert "CURRENT" not in p.locator('article[data-flight="UPS1001"]').inner_text()
            capture("PersonalNext")
            for page in ["mine", "crews", "settings"]:
                go(page)
                for w in widths:
                    p.set_viewport_size(dict(width=w, height=900))
                    verify()
                    if w in (1440, 390):
                        capture(page + str(w))
                print(engine.name, page, len(widths), "widths passed", flush=True)
            go("crews")
            field("First name").fill("Relief")
            field("Last name").fill(engine.name)
            button("Initials")
            saved()
            assert field("First name").input_value() == "Relief"
            button("First initial + last")
            saved()
            button("+ Add crew")
            saved()
            assert field("First name").input_value() == ""
            assert field("Nickname for Relief " + engine.name).is_visible()
            if engine.name == "chromium":
                field("First name").fill("Alex")
                field("Last name").fill("Bright")
                button("+ Add crew")
                saved()
            go("sim")
            p.set_viewport_size(dict(width=320, height=740))
            button("Expand All")
            field("UPS0601 Topside").click()
            picker = field("Filter crew options")
            assert picker.evaluate("e => document.activeElement === e")
            assert field("UPS0601 Topside").evaluate("""field => {
                const picker = document.querySelector(".rp-choose");
                const box = picker.getBoundingClientRect(), anchor = field.getBoundingClientRect();
                const gap = Math.max(box.top - anchor.bottom, anchor.top - box.bottom);
                return !picker.matches(":modal") && gap >= 0 && gap <= 6 &&
                    box.left >= 0 && box.right <= innerWidth && box.top >= 0 && box.bottom <= innerHeight;
            }""")
            assert p.locator('dialog button[value="VOID"]').is_visible()
            assert p.locator('dialog button[value=""]').is_visible()
            picker.fill("AB")
            assert "Alex Bright" in p.locator("dialog").inner_text()
            assert "Alex Bennett" in p.locator("dialog").inner_text()
            for term in ("Duke", "DT", "Dana", "Torres"):
                picker.fill(term)
                assert p.locator('dialog button[value="p3"]').is_visible()
                assert not p.locator('dialog button[value="p1"]').count()
            verify()
            capture("Picker320")
            picker.press("Escape")
            assert not picker.count()
            assert field("UPS0601 Topside").evaluate("e => document.activeElement === e")
            p.set_viewport_size(dict(width=1440, height=900))
            assert p.locator(".rp-wave").all_text_contents() == ["1st Wave", "2nd Wave"]
            assert p.locator('[data-flight=UPS0602] input').count() == 0
            posts = []
            p.on("request", lambda r: posts.append(r.post_data_json) if "/neoreptile/state/" in r.url and r.method == "POST" else None)
            # Rapid edits coalesce. An unrelated update must not require intervention.
            note = field("UPS0601 Voids")
            other = field("UPS0601 MTs")
            for text in ["1", "2"]:
                note.fill(text)
                p.keyboard.press("Tab")
            other.fill("0" if engine.name == "chromium" else "3")
            # A complete last field must join the same batch even without blur.
            submit(5, "voids", "4" if engine.name=="chromium" else "3")
            assert not posts
            p.wait_for_function("document.querySelector('#reptile').dataset.pending==='0'", timeout=12000)
            assert len(posts)==2 and all(len(post["changes"])==2 for post in posts), posts
            assert other.input_value()==("0" if engine.name == "chromium" else "3") and note.input_value()=="2"
            # Another user edits the same cell after typing starts. Never replay a stale draft.
            note = field("UPS0601 Voids")
            note.fill("17" if engine.name == "chromium" else "19")
            other_value = "9" if engine.name == "chromium" else "8"
            submit(1, "voids", other_value)
            p.keyboard.press("Tab")
            p.get_by_role("button",name="Use my entry").wait_for(timeout=10000)
            capture("Conflict")
            assert "Current value: " + other_value in p.locator("#rp-draft").inner_text()
            mine = "17" if engine.name == "chromium" else "19"
            assert note.input_value()==mine and note.get_attribute("aria-invalid")=="true"
            button("Use my entry")
            saved()
            assert note.input_value()==mine and not p.locator("#rp-draft").inner_text()
            print(engine.name, "search, ordering, stale draft and explicit resubmission passed", flush=True)
            field("UPS0601 Block-In").fill("21:32")
            saved()
            assert field("UPS0601 Block-In").input_value() == "21:32"
            field("UPS0601 Block-In").fill("2133")
            saved()
            assert field("UPS0601 Block-In").input_value() == "21:33"
            assert p.evaluate('document.activeElement.getAttribute("aria-label")') == "UPS0601 Voids"
            field("UPS0601 31 volume").fill("0")
            assert field("UPS0601 31 crew").count() == 0
            p.keyboard.press("Tab")
            saved()
            assert field("UPS0601 31 crew").count() == 0
            before = len(posts)
            field("UPS0601 31 volume").fill("10")
            assert field("UPS0601 31 crew").is_visible() and len(posts) == before
            button("UPS0601 31 crew")
            p.locator('.rp-options button[value="p2"]').click()
            saved()
            assert field("UPS0601 31 volume").input_value() == "10"
            assert field("UPS0601 31 crew").get_attribute("value") == "p2"
            assert len(posts) == before + 1
            assert [change["field"] for change in posts[-1]["changes"]] == ["v31", "slot"]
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
            submit(2, "order", [], key="p1")
            submit(2, "report", "22:08" if engine.name == "chromium" else "22:16")
            p.evaluate("document.dispatchEvent(new Event('resume'))")
            p.wait_for_function(
                "t=>document.querySelector('article[data-flight=UPS1001]').innerText.includes(t)",
                arg="22:08" if engine.name == "chromium" else "22:16",
            )
            assert len(reads) == 1, reads
            assert "Order updated" in p.locator("#rp-controls").inner_text()
            assert "CURRENT" in p.locator('article[data-flight="UPS1002"]').inner_text()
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
