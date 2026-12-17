"""Exercise the actual NeoGateway launcher in both engines with isolated grants."""

from pathlib import Path
from threading import Thread

from playwright.sync_api import sync_playwright
from werkzeug.serving import make_server

from app.models import User
from tests.test_neoreptile import db, fixtures


def run():
    fixture = fixtures.GatewayShellTest()
    fixture.setUp()
    output = Path("instance/reptile")
    output.mkdir(parents=True, exist_ok=True)
    sessions = {}
    for role in ("operator", "simulator", "watcher"):
        user = User(username="launcher-" + role, role=role)
        fixtures.set_user_password(user, "TestPassword123!")
        db.session.add(user)
        db.session.flush()
        fixtures.backfill_default_gateway_node_roles(user, role=role)
        db.session.commit()
        client = fixture.app.test_client()
        with fixture.app.app_context():
            response = client.post("/login", data={"username": user.username, "password": "TestPassword123!"})
            with client.session_transaction() as info:
                assert info.get("_user_id") == str(user.id), (response.location, list(info))
        assert response.status_code == 302, (role, response.status_code)
        sessions[role] = client.get_cookie("session").value

    server = make_server("127.0.0.1", 0, fixture.app)
    origin = f"http://127.0.0.1:{server.server_port}"
    Thread(target=server.serve_forever, daemon=True).start()
    try:
        with sync_playwright() as pw:
            for engine in (pw.chromium, pw.webkit):
                with engine.launch() as browser:
                    for role, target in (("operator", "mine"), ("simulator", "sim"), ("watcher", None)):
                        width = 390 if engine.name == "webkit" else 1440
                        page = browser.new_page(
                            viewport={"width": width, "height": 900},
                            has_touch=engine.name == "webkit",
                            is_mobile=engine.name == "webkit",
                            service_workers="block",
                        )
                        page.set_default_timeout(6000)
                        page.route("**/*", lambda route: route.continue_()
                                   if route.request.url.startswith(origin + "/") else route.abort())
                        page.context.add_cookies(
                            [dict(name="session", value=sessions[role], url=origin)]
                        )
                        page.goto(origin + "/rfd")
                        card = page.locator(".gateway-node-reptile")
                        assert card.is_visible(), (role, page.url)
                        assert "coming soon" not in card.text_content().lower()
                        card.evaluate("e=>e.scrollIntoView({block:'center',behavior:'instant'})")
                        assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
                        if target:
                            assert card.get_attribute("href") == "/neoreptile"
                            action = card.locator(".gateway-node-action")
                            assert action.inner_text().strip().lower().startswith("launch")
                            assert card.evaluate("""card=>{
                                const r=card.querySelector('.gateway-node-action').getBoundingClientRect();
                                return card.contains(document.elementFromPoint(r.left+r.width/2,r.bottom-2));
                            }"""), "Launch action obstructed"
                            page.screenshot(path=output / f"{engine.name}Gateway-{role}.png")
                            if engine.name == "webkit":
                                action.tap()
                            else:
                                card.click()
                            page.wait_for_url(origin + "/neoreptile/" + target)
                            page.wait_for_selector("#rp-body > *")
                            assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
                        else:
                            assert card.get_attribute("aria-disabled") == "true"
                            assert not card.get_attribute("href")
                            for path in ("", "/sim", "/mine", "/state/sim", "/state/mine"):
                                page.goto(origin + "/neoreptile" + path)
                                assert page.url == origin + "/rfd", page.url
                        print(engine.name, role, page.url, flush=True)
                        page.context.close()
    finally:
        server.shutdown()
        server.server_close()
        fixture.tearDown()


if __name__ == "__main__":
    run()
