from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from matrix_bot.config import Settings
from matrix_bot.ids import is_room_id, is_user_id
from matrix_bot.web.app import create_app

BASE = {
    "matrix_homeserver": "https://matrix.example.org/",
    "matrix_user_id": "@rolebot:example.org",
    "matrix_access_token": "syt_x",
}


def make(**overrides):
    return Settings(_env_file=None, **{**BASE, **overrides})


def test_settings_defaults_and_normalisation():
    s = make(bot_initial_controllers=" @a:example.org, @b:example.org:8448 ,")
    assert s.matrix_homeserver == "https://matrix.example.org"
    assert s.initial_controllers == ["@a:example.org", "@b:example.org:8448"]
    assert s.cookie_secure is False
    assert make(web_base_url="https://bot.example.org/").cookie_secure is True


@pytest.mark.parametrize(
    "overrides",
    [
        {"matrix_access_token": None},
        {"matrix_user_id": "rolebot"},
        {"bot_initial_controllers": "alice"},
        {"max_power_level": 90},
    ],
)
def test_settings_rejects_bad_values(overrides):
    with pytest.raises(ValidationError):
        make(**overrides)


def test_password_login_is_enough():
    assert make(matrix_access_token=None, matrix_password="secret").matrix_password == "secret"


@pytest.mark.parametrize("value", ["@a:example.org", "@a.b_c=d/e:example.org:8448", "@x:[::1]"])
def test_valid_user_ids(value):
    assert is_user_id(value)


@pytest.mark.parametrize("value", ["a:example.org", "@:example.org", "@a", "@a b:example.org"])
def test_invalid_user_ids(value):
    assert not is_user_id(value)


def test_room_ids():
    assert is_room_id("!abc:example.org")
    assert is_room_id("!31hneApxJ_1o-63DmFrpeqnkFfWppnzWso1JvH3ogLM")  # room v12
    assert not is_room_id("#alias:example.org")


def test_healthz(db):
    with TestClient(create_app(db)) as client:
        r = client.get("/healthz")
    assert r.status_code == 200 and r.json()["status"] == "ok"
