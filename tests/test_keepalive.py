"""Keeping a cookie login's session in use. No test contacts SoCal Gas."""
import asyncio
from datetime import timedelta

import pytest
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.socalgas.api import SessionState, SoCalGasSessionExpired

from .helpers import FakeAPI, green_button_zip
from .test_automatic_updates import (
    cookie_entry,
    pass_time,
    reauth_flows,
    recent_rows,
    start,
)


@pytest.fixture
def running(ha, fake_api, account_entry, freezer):
    """Start a cookie entry that has just been set up."""

    async def _start(**data):
        api = fake_api(rows=recent_rows())
        now = dt_util.utcnow().isoformat()
        entry = cookie_entry(
            account_entry, session_started=now, session_last_ok=now, **data
        )
        await start(ha, entry)
        return api, entry

    return _start


async def test_session_is_refreshed_regularly(ha, running, freezer):
    api, _ = await running()
    assert api.refreshed_with == []
    await pass_time(ha, freezer, minutes=1)
    assert len(api.refreshed_with) == 1
    for _ in range(6):
        await pass_time(ha, freezer, minutes=11, seconds=5)
    assert len(api.refreshed_with) == 7
    assert api.logins == 1


async def test_checks_stay_well_inside_the_idle_limit(ha, running, freezer):
    """SoCal Gas ends a session after about 10 minutes without contact."""
    api, _ = await running()
    await pass_time(ha, freezer, minutes=1)
    for _ in range(20):
        checks = len(api.refreshed_with)
        await pass_time(ha, freezer, minutes=4, seconds=25)
        assert len(api.refreshed_with) == checks
        await pass_time(ha, freezer, minutes=1, seconds=10)
        assert len(api.refreshed_with) == checks + 1


async def test_failed_check_is_retried_before_the_idle_limit(ha, running, freezer):
    api, _ = await running()
    await pass_time(ha, freezer, minutes=1)
    api.session_state = SessionState.UNKNOWN
    await pass_time(ha, freezer, minutes=5, seconds=35)
    checks = len(api.refreshed_with)
    # Two more tries within 9 minutes of the last good check
    await pass_time(ha, freezer, minutes=1, seconds=1)
    await pass_time(ha, freezer, minutes=2, seconds=1)
    assert len(api.refreshed_with) == checks + 2


async def test_session_is_refreshed_after_a_restart_with_no_update_due(
    ha, running, freezer
):
    api, _ = await running(
        initial_import_done=True, last_update=dt_util.utcnow().isoformat()
    )
    await pass_time(ha, freezer, minutes=1)
    assert api.logins == 0
    assert len(api.refreshed_with) == 1


async def test_password_logins_are_left_alone(ha, fake_api, account_entry, freezer):
    api = fake_api(rows=recent_rows())
    await start(ha, account_entry())
    await pass_time(ha, freezer, minutes=30)
    assert api.refreshed_with == []


async def test_refreshed_cookies_are_used_next(ha, running, freezer):
    api, entry = await running()
    api.updated_cookie = "sid=updated"
    await pass_time(ha, freezer, minutes=1)
    assert entry.data["cookie"] == "sid=updated"
    await pass_time(ha, freezer, minutes=12)
    assert api.refreshed_with == ["sid=pasted", "sid=updated"]


async def test_nothing_is_written_when_nothing_changed(ha, running, freezer):
    api, entry = await running()
    await pass_time(ha, freezer, minutes=1)
    before = entry.modified_at
    await pass_time(ha, freezer, minutes=12)
    assert len(api.refreshed_with) == 2
    assert entry.modified_at == before


async def test_last_good_check_is_saved_hourly(ha, running, freezer):
    _, entry = await running()
    first = entry.data["session_last_ok"]
    for _ in range(7):
        await pass_time(ha, freezer, minutes=11, seconds=5)
    assert entry.data["session_last_ok"] > first


async def test_ended_session_is_reported_once_without_a_prompt(
    ha, running, freezer, caplog
):
    api, entry = await running()
    await pass_time(ha, freezer, minutes=1)
    api.session_state = SessionState.ENDED
    await pass_time(ha, freezer, minutes=12)
    assert "session has ended" not in caplog.text
    await pass_time(ha, freezer, minutes=3)
    assert "Age: 0h 16m. Last confirmed: 0h 15m ago" in caplog.text
    assert "status 401" in caplog.text
    assert "sid=" not in caplog.text
    checks = len(api.refreshed_with)
    for _ in range(5):
        await pass_time(ha, freezer, minutes=61)
    assert len(api.refreshed_with) == checks
    assert caplog.text.count("session has ended") == 1
    assert reauth_flows(ha) == []
    # The next update is what asks.
    api.auth_error = SoCalGasSessionExpired("expired")
    await pass_time(ha, freezer, hours=20)
    assert len(reauth_flows(ha)) == 1


async def test_one_odd_answer_does_not_stop_it(ha, running, freezer, caplog):
    api, _ = await running()
    api.session_state = SessionState.ENDED
    await pass_time(ha, freezer, minutes=1)
    api.session_state = SessionState.ALIVE
    for _ in range(3):
        await pass_time(ha, freezer, minutes=12)
    assert len(api.refreshed_with) == 4
    assert "session has ended" not in caplog.text


async def test_outage_slows_the_checks_down(ha, running, freezer, caplog):
    api, _ = await running()
    api.session_state = SessionState.UNKNOWN
    await pass_time(ha, freezer, minutes=1)
    # The sixth failure in a row, after about half an hour, is worth a warning.
    for failures, minutes in enumerate((1, 2, 4, 8, 16, 32, 60, 60), start=1):
        checks = len(api.refreshed_with)
        await pass_time(ha, freezer, minutes=minutes, seconds=-5)
        assert len(api.refreshed_with) == checks
        assert caplog.text.count("Could not keep") == (failures >= 6)
        await pass_time(ha, freezer, seconds=6)
        assert len(api.refreshed_with) == checks + 1
    assert caplog.text.count("Could not keep") == 1
    assert reauth_flows(ha) == []
    # Back to normal once the site answers.
    api.session_state = SessionState.ALIVE
    await pass_time(ha, freezer, minutes=61)
    checks = len(api.refreshed_with)
    await pass_time(ha, freezer, minutes=12)
    assert len(api.refreshed_with) == checks + 1


async def test_long_download_does_not_hold_it_up(ha, running, freezer, monkeypatch):
    api, entry = await running(initial_import_done=True)
    downloading, finish = asyncio.Event(), asyncio.Event()

    async def slow(start_date, end_date):
        downloading.set()
        await finish.wait()
        return green_button_zip(api.rows)

    monkeypatch.setattr(api, "download_green_button", slow)
    coordinator = ha.data["socalgas"][entry.entry_id]
    now = dt_util.utcnow()
    task = ha.async_create_task(
        coordinator.async_redownload_range(now - timedelta(days=5), now)
    )
    try:
        await downloading.wait()
        freezer.tick(timedelta(minutes=1))
        async_fire_time_changed(ha)
        async with asyncio.timeout(2):
            while not api.refreshed_with:
                await asyncio.sleep(0)
        assert not task.done()
    finally:
        finish.set()
        await task


async def test_login_waits_for_a_refresh_and_uses_its_cookies(
    ha, running, monkeypatch
):
    api, entry = await running()
    coordinator = ha.data["socalgas"][entry.entry_id]
    refreshing, finish = asyncio.Event(), asyncio.Event()
    refresh = api.refresh_session

    async def slow_refresh():
        refreshing.set()
        await finish.wait()
        return await refresh()

    monkeypatch.setattr(api, "refresh_session", slow_refresh)
    api.updated_cookie = "sid=refreshed"
    refresh_task = ha.async_create_task(coordinator.async_refresh_session())
    await refreshing.wait()
    # A separate client, created before the refresh finished
    client = FakeAPI()
    client.cookie = entry.data["cookie"]
    login_task = ha.async_create_task(coordinator._log_in(client))
    await asyncio.sleep(0)
    assert client.logins == 0
    finish.set()
    await asyncio.gather(refresh_task, login_task)
    assert client.logins == 1
    assert client.cookie == "sid=refreshed"
    assert entry.data["cookie"] == "sid=refreshed"


async def test_refresh_does_not_replace_a_newly_entered_cookie(
    ha, running, monkeypatch
):
    api, entry = await running()
    refresh = api.refresh_session

    async def refresh_while_reauthenticating():
        ha.config_entries.async_update_entry(
            entry, data={**entry.data, "cookie": "sid=new"}
        )
        return await refresh()

    monkeypatch.setattr(api, "refresh_session", refresh_while_reauthenticating)
    api.updated_cookie = "sid=refreshed"
    await ha.data["socalgas"][entry.entry_id].async_refresh_session()
    assert entry.data["cookie"] == "sid=new"


async def test_unloading_stops_it(ha, running, freezer):
    api, entry = await running()
    await ha.config_entries.async_unload(entry.entry_id)
    await pass_time(ha, freezer, minutes=30)
    assert api.refreshed_with == []


async def test_a_crash_does_not_end_it(ha, running, freezer, monkeypatch):
    api, _ = await running()
    calls = []

    async def crash():
        calls.append(1)
        raise RuntimeError("bug")

    monkeypatch.setattr(api, "refresh_session", crash)
    await pass_time(ha, freezer, minutes=1)
    await pass_time(ha, freezer, minutes=11)
    assert len(calls) == 2
