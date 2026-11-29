"""The admin's update buttons: the page must keep showing the operation until the root updater answers."""

import json
import os
import time

import pytest
from starlette.testclient import TestClient

from cardbrain import updates
from cardbrain.admin import build_admin_app


@pytest.fixture
def systemd(settings):
    settings.updater = "systemd"
    return settings


def _write_status(settings, state, age=0.0):
    path = settings.data_dir / "update-status.json"
    path.write_text(json.dumps({"state": state, "message": "x"}), encoding="utf-8")
    t = time.time() - age
    os.utime(path, (t, t))


def _age(path, seconds):
    t = time.time() - seconds
    os.utime(path, (t, t))


def test_request_stays_pending_until_the_updater_writes_a_status(systemd):
    _write_status(systemd, "up_to_date", age=600)
    updates.request(systemd, "check")
    assert updates.status(systemd)["pending_request"] is True

    # The .path unit fired and update.sh deleted the request, but has not written its status yet:
    # the page must still poll (this window is what made the buttons look dead).
    (systemd.data_dir / "update-request").unlink()
    assert updates.status(systemd)["pending_request"] is True

    _write_status(systemd, "checking")
    info = updates.status(systemd)
    assert info["pending_request"] is False and info["status"]["state"] == "checking"

    _write_status(systemd, "up_to_date")
    assert updates.status(systemd)["pending_request"] is False


def test_unclaimed_request_is_reported_instead_of_spinning(systemd):
    updates.request(systemd, "update")
    _age(systemd.data_dir / "update-request", updates.UNCLAIMED_AFTER + 5)
    info = updates.status(systemd)
    assert info["unclaimed_request"] is True and info["pending_request"] is False


def test_in_flight_window_expires(systemd):
    updates.request(systemd, "check")
    (systemd.data_dir / "update-request").unlink()
    _age(systemd.data_dir / "update-request-sent", updates.IN_FLIGHT_FOR + 5)
    assert updates.status(systemd)["pending_request"] is False


@pytest.mark.parametrize("state", ["checking", "running"])
def test_busy_state_left_by_a_dead_updater_is_not_busy_forever(systemd, state):
    _write_status(systemd, state, age=updates.STALE_AFTER[state] - 30)
    assert updates.status(systemd)["status"]["state"] == state
    _write_status(systemd, state, age=updates.STALE_AFTER[state] + 30)
    assert updates.status(systemd)["status"]["state"] == "interrupted"


def test_system_page_buttons(svc, systemd):
    with TestClient(build_admin_app(svc), base_url="https://admin.example.internal") as admin:
        admin.get("/")
        _write_status(systemd, "up_to_date", age=600)
        resp = admin.post("/system/update", data={"csrf": admin.cookies["cb_csrf"], "action": "check"})
        assert resp.status_code == 200
        # Right after the click the page polls and the buttons wait.
        assert "data-autorefresh" in resp.text and "disabled" in resp.text
        assert (systemd.data_dir / "update-request").read_text(encoding="utf-8") == "check"

        _age(systemd.data_dir / "update-request", updates.UNCLAIMED_AFTER + 5)
        page = admin.get("/system").text
        assert "cardbrain-update.path" in page and "data-autorefresh" not in page
        assert "disabled" not in page.split("Mises à jour", 1)[1].split("</section>", 1)[0]
