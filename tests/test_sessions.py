"""food-ui remembers a signed-in browser across restarts (encrypted store, hashed session ids)."""
import argparse
import hashlib
import time

import pytest
from starlette.testclient import TestClient

from food_console.store import Store
from food_console.web import SESSION_COOKIE, AppState, build_app

PORT = 8765


@pytest.fixture()
def db(tmp_path):
    return tmp_path / "food.db"


def start(db, remember_days=30.0, identity="A"):
    """One food-ui run: a fresh AppState (empty memory) over the same database."""
    state = AppState(argparse.Namespace(port=PORT, profile=None, history_limit=5, remember_days=remember_days))
    state.store = Store(db, credential_source=lambda: identity)
    return state, TestClient(build_app(state), base_url=f"http://127.0.0.1:{PORT}")


def sign_in(state, client):
    r = client.get(f"/login?t={state.login_token}", follow_redirects=False)
    assert r.status_code == 303
    return r


def test_signed_in_browser_survives_a_restart(db):
    state, browser = start(db)
    r = sign_in(state, browser)
    assert "max-age=" in r.headers["set-cookie"].lower()  # a persistent cookie, not a browser-session one
    sid = browser.cookies.get(SESSION_COOKIE)
    state.store.close()

    state2, fresh = start(db)  # restart: nothing in memory
    fresh.cookies.set(SESSION_COOKIE, sid)
    assert fresh.get("/").status_code == 200
    assert fresh.get("/api/status", headers={"X-Food-Console": "1"}).status_code != 401


def test_only_a_hash_of_the_session_id_is_stored(db):
    state, browser = start(db)
    sign_in(state, browser)
    sid = browser.cookies.get(SESSION_COOKIE)
    rows = [r[0] for r in state.store.db.execute("SELECT sid_hash FROM web_sessions")]
    assert rows == [hashlib.sha256(sid.encode()).hexdigest()] and sid not in rows


def test_opening_the_link_again_keeps_the_same_session(db):
    state, browser = start(db)
    sign_in(state, browser)
    sid = browser.cookies.get(SESSION_COOKIE)
    assert browser.get(f"/login?t={state.login_token}", follow_redirects=False).status_code == 303
    assert browser.cookies.get(SESSION_COOKIE) == sid
    assert state.store.remembered_sessions() == 1


def test_sign_out_forgets_the_browser_for_good(db):
    state, browser = start(db)
    sign_in(state, browser)
    sid = browser.cookies.get(SESSION_COOKIE)
    assert browser.post("/api/logout", json={}, headers={"X-Food-Console": "1"}).status_code == 200
    state.store.close()
    state2, fresh = start(db)
    fresh.cookies.set(SESSION_COOKIE, sid)
    assert fresh.get("/").status_code == 401


def test_remember_days_zero_keeps_the_old_behaviour(db):
    state, browser = start(db, remember_days=0)
    r = sign_in(state, browser)
    assert "max-age=" not in r.headers["set-cookie"].lower()
    sid = browser.cookies.get(SESSION_COOKIE)
    assert state.store.remembered_sessions() == 0
    state2, fresh = start(db, remember_days=0)
    fresh.cookies.set(SESSION_COOKIE, sid)
    assert fresh.get("/").status_code == 401


def test_expired_remembered_session_is_refused_and_use_slides_expiry(db):
    state, browser = start(db)
    sign_in(state, browser)
    sid = browser.cookies.get(SESSION_COOKIE)
    h = hashlib.sha256(sid.encode()).hexdigest()
    # Used again after 10 days: renewed to 30 days from now.
    state.sessions[sid] = time.time() + 20 * 86400
    browser.get("/")
    assert state.store.session_expiry(h) > time.time() + 29.9 * 86400
    # Expired while food-ui was stopped.
    state.store.remember_session(h, time.time() - 1)
    state2, fresh = start(db)
    fresh.cookies.set(SESSION_COOKIE, sid)
    assert fresh.get("/").status_code == 401


def test_account_change_forgets_every_remembered_browser(db):
    identity = ["A"]
    state, browser = start(db)
    state.store = Store(db, credential_source=lambda: identity[0])
    sign_in(state, browser)
    other = TestClient(browser.app, base_url=f"http://127.0.0.1:{PORT}")
    sign_in(state, other)
    assert state.store.remembered_sessions() == 2
    identity[0] = "B"
    assert browser.get("/api/status", headers={"X-Food-Console": "1"}).status_code == 409
    assert state.store.remembered_sessions() == 0 and not state.sessions


def test_food_cache_clear_sessions(db):
    state, browser = start(db)
    sign_in(state, browser)
    assert state.store.clear("sessions") == 1
    assert state.store.remembered_sessions() == 0
