"""One Swiggy sign-in shared by Food, Instamart and Dineout (sharedLogin groups)."""
import asyncio
import base64
import hashlib
import json
import stat
import time

import pytest

from food_console import auth, shared_login
from food_console import store as store_mod

FOOD, IM, DINE = "https://sso.example/food", "https://sso.example/im", "https://sso.example/dineout"
OTHER = "https://other.example/mcp"


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("MCP_REMOTE_CONFIG_DIR", str(tmp_path / "auth"))
    monkeypatch.setattr(store_mod, "clear_private_cache", lambda: None)  # logout must not touch a real cache
    servers = {
        "s-food": {"command": "node", "args": ["x", FOOD], "sharedLogin": "swiggy"},
        "s-im": {"command": "node", "args": ["x", IM], "sharedLogin": "swiggy"},
        "s-dine": {"command": "node", "args": ["x", DINE], "sharedLogin": "swiggy"},
        "other": {"command": "node", "args": ["x", OTHER]},
    }
    config = tmp_path / "mcp_config.json"
    config.write_text(json.dumps({"mcpServers": servers}))
    return config, tmp_path / "auth" / "mcp-remote-0.17.1"


def jwt(user):
    b = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")  # noqa: E731
    return f"{b({'alg': 'RS256'})}.{b({'user_id': user, 'n': time.time()})}.sig"


def put(folder, url, user="u1", hours=24.0, client="client-a"):
    stem = hashlib.md5(url.encode()).hexdigest()
    folder.mkdir(parents=True, exist_ok=True)
    tokens = {"access_token": jwt(user), "refresh_token": "r", "token_type": "Bearer",
              "expires_in": int(hours * 3600), "expires_at": int((time.time() + hours * 3600) * 1000)}
    (folder / f"{stem}_tokens.json").write_text(json.dumps(tokens))
    (folder / f"{stem}_client_info.json").write_text(json.dumps({"client_id": client}))
    return tokens


def read(folder, url, kind="tokens"):
    path = folder / f"{hashlib.md5(url.encode()).hexdigest()}_{kind}.json"
    return json.loads(path.read_text()) if path.exists() else None


def test_groups_and_expand(env):
    config, _ = env
    assert [k for k, _ in shared_login.groups(config)["swiggy"]] == ["s-food", "s-im", "s-dine"]
    assert shared_login.expand(["s-im"], config) == ["s-im", "s-food", "s-dine"]
    assert shared_login.expand(["other"], config) == ["other"]


def test_one_login_is_copied_to_the_members_without_one(env):
    config, folder = env
    tokens = put(folder, FOOD)
    assert sorted(shared_login.share(config)) == ["s-dine", "s-im"]
    for url in (IM, DINE):
        assert read(folder, url) == tokens and read(folder, url, "client_info") == {"client_id": "client-a"}
        mode = (folder / f"{hashlib.md5(url.encode()).hexdigest()}_tokens.json").stat().st_mode
        assert stat.S_IMODE(mode) == 0o600
    assert read(folder, OTHER) is None  # not in the group
    assert shared_login.share(config) == []  # nothing left to do


def test_a_valid_member_login_is_never_replaced(env):
    config, folder = env
    put(folder, FOOD, hours=48)
    own = put(folder, IM, hours=2, client="client-b")
    assert shared_login.share(config) == ["s-dine"]
    assert read(folder, IM) == own and read(folder, IM, "client_info") == {"client_id": "client-b"}


def test_expired_or_nearly_expired_member_gets_the_newest_login(env):
    config, folder = env
    put(folder, FOOD, hours=10)
    newest = put(folder, DINE, hours=40)
    put(folder, IM, hours=-1)
    assert shared_login.share(config) == ["s-im"]
    assert read(folder, IM) == newest
    put(folder, IM, hours=0.01)  # 36 s left: about to expire, replaced too
    assert shared_login.share(config) == ["s-im"]


def test_no_copy_between_different_accounts_or_without_a_valid_source(env):
    config, folder = env
    put(folder, FOOD, user="u1")
    other_account = put(folder, IM, user="u2", hours=-5)
    assert shared_login.share(config) == ["s-dine"]
    assert read(folder, IM) == other_account
    put(folder, FOOD, hours=-1)
    put(folder, DINE, hours=-1)
    assert shared_login.share(config) == []


def test_only_limits_who_receives(env):
    config, folder = env
    put(folder, FOOD)
    assert shared_login.share(config, only=["s-im"]) == ["s-im"]
    assert read(folder, DINE) is None


def test_logout_of_one_member_logs_out_the_whole_group(env, monkeypatch):
    config, folder = env
    put(folder, FOOD)
    shared_login.share(config)
    monkeypatch.setattr(auth, "DEFAULT_CONFIG", config)
    servers = [("s-im", auth.load_server_params("s-im", config))]
    assert auth.do_logout(servers, config) == 0
    assert all(read(folder, url) is None for url in (FOOD, IM, DINE))


def test_login_opens_the_browser_once_for_the_group(env, monkeypatch):
    config, folder = env
    browser_logins = []

    async def fake_login_one(key, params, timeout):
        browser_logins.append(key)
        put(folder, auth.server_url(params))
        return True

    monkeypatch.setattr(auth, "_login_one", fake_login_one)
    monkeypatch.setattr(auth, "remote_pids", lambda url: set())
    servers = [(k, auth.load_server_params(k, config)) for k in ("s-food", "s-im", "s-dine", "other")]
    assert asyncio.run(auth.login(servers, force=False, timeout=5, config=config)) == 0
    assert browser_logins == ["s-food", "other"]
    assert read(folder, IM) == read(folder, FOOD) == read(folder, DINE)

    # --force: one fresh browser login, then the others take it over (replacing their old copies).
    browser_logins.clear()
    old = read(folder, IM)
    assert asyncio.run(auth.login(servers[:3], force=True, timeout=5, config=config)) == 0
    assert browser_logins == ["s-food"]
    assert read(folder, IM) == read(folder, FOOD) != old
