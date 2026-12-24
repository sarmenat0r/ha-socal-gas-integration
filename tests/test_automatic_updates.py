"""Automatic updates: setup, errors and notifications. No test contacts SoCal Gas."""
import asyncio
import logging
from datetime import datetime, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
from homeassistant.components.persistent_notification import (
    _async_get_or_create_notifications,
)
from homeassistant.config_entries import SOURCE_REAUTH, SOURCE_USER, ConfigEntryState
from homeassistant.data_entry_flow import FlowResultType, InvalidData
from homeassistant.helpers.translation import async_get_translations

from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.socalgas.api import (
    SoCalGasAuthError,
    SoCalGasConnectionError,
    SoCalGasSessionExpired,
)
from custom_components.socalgas.browser import _LOGIN_JS
from custom_components.socalgas.const import DOMAIN
from custom_components.socalgas.green_button_parser import GreenButtonReading
from custom_components.socalgas.statistics import async_merge_and_import

BAD_PASSWORD = (
    "Login failed — page did not redirect. Check your username and password."
)
LEAKY = "Cannot connect to Browserless at http://browserless:3000?token=s3cr3t: refused"
USAGE = "socalgas:gas_consumption_home"


def recent_rows():
    midnight = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    return [(midnight - timedelta(days=3, hours=h), 10, 20) for h in range(3)]


async def start(ha, entry):
    entry.add_to_hass(ha)
    await ha.config_entries.async_setup(entry.entry_id)
    await ha.async_block_till_done(wait_background_tasks=True)


def reauth_flows(ha):
    return [
        f for f in ha.config_entries.flow.async_progress()
        if f["context"]["source"] == SOURCE_REAUTH
    ]


def notifications(ha):
    return [n["message"] for n in _async_get_or_create_notifications(ha).values()]


async def redownload(ha, entry, days_ago=(5, 0)):
    flow = await ha.config_entries.options.async_init(entry.entry_id)
    flow = await ha.config_entries.options.async_configure(
        flow["flow_id"], {"next_step_id": "redownload"}
    )
    today = datetime.now().date()
    flow = await ha.config_entries.options.async_configure(
        flow["flow_id"],
        {
            "start_date": (today - timedelta(days=days_ago[0])).isoformat(),
            "end_date": (today - timedelta(days=days_ago[1])).isoformat(),
        },
    )
    assert flow["reason"] == "redownload_started"
    await ha.async_block_till_done(wait_background_tasks=True)


async def test_setup_does_not_wait_for_the_import(ha, fake_api, account_entry):
    gate = asyncio.Event()
    api = fake_api(rows=recent_rows(), gate=gate)
    entry = account_entry()
    entry.add_to_hass(ha)
    try:
        async with asyncio.timeout(2):
            await ha.config_entries.async_setup(entry.entry_id)
        assert entry.state is ConfigEntryState.LOADED
    finally:
        gate.set()
        await ha.async_block_till_done(wait_background_tasks=True)
    assert api.logins == 1


async def test_first_import_logs_in_once_and_stores_data(
    ha, fake_api, account_entry, read_stats
):
    api = fake_api(rows=recent_rows())
    entry = account_entry()
    await start(ha, entry)
    assert [s for _, _, s in await read_stats(USAGE)] == [10.0, 20.0, 30.0]
    assert entry.data["initial_import_done"] is True
    # Saving the "done" flag must not reload the entry and log in again.
    assert api.logins == 1


async def test_empty_first_import_is_tried_again_later(ha, fake_api, account_entry):
    fake_api(rows=[])
    entry = account_entry()
    await start(ha, entry)
    assert not entry.data.get("initial_import_done")


async def test_changing_the_interval_takes_effect(ha, fake_api, account_entry):
    fake_api(rows=recent_rows())
    entry = account_entry()
    await start(ha, entry)
    flow = await ha.config_entries.options.async_init(entry.entry_id)
    flow = await ha.config_entries.options.async_configure(
        flow["flow_id"], {"next_step_id": "settings"}
    )
    await ha.config_entries.options.async_configure(
        flow["flow_id"], {"refresh_interval_hours": 48}
    )
    await ha.async_block_till_done(wait_background_tasks=True)
    assert ha.data[DOMAIN][entry.entry_id].update_interval == timedelta(hours=48)


async def test_rejected_password_asks_for_a_new_one(ha, fake_api, account_entry):
    # The login script is the only source of this message; keep them in step.
    assert BAD_PASSWORD in _LOGIN_JS
    fake_api(auth_error=SoCalGasAuthError(BAD_PASSWORD))
    await start(ha, account_entry())
    assert len(reauth_flows(ha)) == 1


async def test_rejected_password_is_not_tried_again(ha, fake_api, account_entry):
    api = fake_api(auth_error=SoCalGasAuthError(BAD_PASSWORD))
    await start(ha, account_entry())
    async_fire_time_changed(ha, dt_util.utcnow() + timedelta(hours=25))
    await ha.async_block_till_done(wait_background_tasks=True)
    assert api.logins == 1


async def test_connection_failure_is_retried_next_cycle(ha, fake_api, account_entry):
    api = fake_api(auth_error=SoCalGasConnectionError("site down"))
    await start(ha, account_entry())
    async_fire_time_changed(ha, dt_util.utcnow() + timedelta(hours=25))
    await ha.async_block_till_done(wait_background_tasks=True)
    assert api.logins == 2


async def test_entering_a_new_password_resumes_imports(
    ha, fake_api, account_entry, read_stats
):
    api = fake_api(rows=recent_rows(), auth_error=SoCalGasAuthError(BAD_PASSWORD))
    entry = account_entry()
    await start(ha, entry)
    api.auth_error = None
    (flow,) = reauth_flows(ha)
    result = await ha.config_entries.flow.async_configure(
        flow["flow_id"],
        {"username": "user@example.com", "password": "new-fake-password"},
    )
    await ha.async_block_till_done(wait_background_tasks=True)
    assert result["reason"] == "reauth_successful"
    assert entry.data["password"] == "new-fake-password"
    assert len(await read_stats(USAGE)) == 3


@pytest.mark.parametrize(
    "errors",
    [
        {"auth_error": SoCalGasConnectionError("site down")},
        {"auth_error": SoCalGasAuthError("Could not capture AccessToken from browser session.")},
        {"download_error": SoCalGasAuthError("AccessToken expired")},
    ],
)
async def test_other_failures_do_not_ask_for_a_password(ha, fake_api, account_entry, errors):
    fake_api(**errors)
    await start(ha, account_entry())
    assert reauth_flows(ha) == []


async def test_failed_first_import_is_reported(ha, fake_api, account_entry):
    fake_api(auth_error=SoCalGasConnectionError("site down"))
    await start(ha, account_entry())
    assert any("site down" in m for m in notifications(ha))


@pytest.mark.parametrize(
    "errors",
    [
        {"auth_error": SoCalGasConnectionError("site down")},
        {"download_error": SoCalGasConnectionError("site down")},
    ],
)
async def test_failed_redownload_is_reported(ha, fake_api, account_entry, errors):
    api = fake_api(rows=recent_rows())
    entry = account_entry(initial_import_done=True)
    await start(ha, entry)
    for name, value in errors.items():
        setattr(api, name, value)
    await redownload(ha, entry)
    assert any("site down" in m for m in notifications(ha))


async def test_successful_redownload_leaves_no_notification(ha, fake_api, account_entry):
    fake_api(rows=recent_rows())
    entry = account_entry(initial_import_done=True)
    await start(ha, entry)
    await redownload(ha, entry)
    assert notifications(ha) == []


async def test_browserless_token_stays_out_of_logs_and_notifications(
    ha, fake_api, account_entry, caplog
):
    caplog.set_level(logging.DEBUG)
    fake_api(auth_error=SoCalGasConnectionError(LEAKY))
    entry = account_entry()
    await start(ha, entry)
    await redownload(ha, entry)
    assert "Cannot connect to Browserless" in caplog.text
    assert "s3cr3t" not in caplog.text
    assert "s3cr3t" not in " ".join(notifications(ha))


async def credentials_flow(ha):
    flow = await ha.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    flow = await ha.config_entries.flow.async_configure(
        flow["flow_id"], {"next_step_id": "credentials"}
    )
    return await ha.config_entries.flow.async_configure(
        flow["flow_id"],
        {
            "username": "user@example.com",
            "password": "not-a-real-password",
            "browserless_url": "http://browserless:3000?token=s3cr3t",
        },
    )


async def test_token_stays_out_of_logs_during_setup(ha, fake_api, caplog):
    fake_api(auth_error=SoCalGasConnectionError(LEAKY))
    result = await credentials_flow(ha)
    assert result["errors"] == {"base": "cannot_connect"}
    assert "Cannot connect to Browserless" in caplog.text
    assert "s3cr3t" not in caplog.text


async def test_same_account_cannot_be_added_twice(ha, fake_api, account_entry):
    fake_api(rows=recent_rows())
    account_entry().add_to_hass(ha)
    result = await credentials_flow(ha)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_password_prompt_keeps_the_browserless_address(ha, fake_api, account_entry):
    address = "http://10.0.0.5:3000?token=abc"
    api = fake_api(auth_error=SoCalGasAuthError(BAD_PASSWORD))
    entry = account_entry(browserless_url=address)
    await start(ha, entry)
    api.auth_error = None
    (flow,) = reauth_flows(ha)
    form = await ha.config_entries.flow.async_configure(flow["flow_id"])
    # The form's own defaults are what the user submits after retyping a password.
    submitted = form["data_schema"](
        {"username": "user@example.com", "password": "new-fake-password"}
    )
    await ha.config_entries.flow.async_configure(flow["flow_id"], submitted)
    await ha.async_block_till_done(wait_background_tasks=True)
    assert entry.data["browserless_url"] == address


async def test_single_day_redownload_covers_that_day(ha, fake_api, account_entry):
    api = fake_api(rows=recent_rows())
    entry = account_entry(initial_import_done=True)
    await start(ha, entry)
    api.downloads.clear()
    await redownload(ha, entry, days_ago=(3, 3))
    day = datetime.now().date() - timedelta(days=3)
    ((first, last),) = api.downloads
    assert first.date() < last.date()
    assert first.date() <= day <= last.date()


async def test_crash_during_first_import_is_reported(ha, fake_api, account_entry):
    fake_api(rows=recent_rows())
    with patch(
        "custom_components.socalgas.statistics.async_import_to_ha",
        side_effect=RuntimeError("database is locked"),
    ):
        await start(ha, account_entry())
    (message,) = notifications(ha)
    assert "database is locked" in message


async def test_crash_during_redownload_is_reported(ha, fake_api, account_entry):
    fake_api(rows=recent_rows())
    entry = account_entry(initial_import_done=True)
    await start(ha, entry)
    with patch(
        "custom_components.socalgas.statistics.async_import_to_ha",
        side_effect=RuntimeError("database is locked"),
    ):
        await redownload(ha, entry)
    (message,) = notifications(ha)
    assert "database is locked" in message


async def test_unloading_mid_download_clears_the_progress_message(
    ha, fake_api, account_entry
):
    api = fake_api(rows=recent_rows())
    downloading = asyncio.Event()

    async def hang(start_date, end_date):
        downloading.set()
        await asyncio.Event().wait()

    api.download_green_button = hang
    entry = account_entry()
    entry.add_to_hass(ha)
    await ha.config_entries.async_setup(entry.entry_id)
    async with asyncio.timeout(2):
        await downloading.wait()
    assert notifications(ha)
    await ha.config_entries.async_unload(entry.entry_id)
    await ha.async_block_till_done()
    assert notifications(ha) == []


async def test_long_outage_is_filled_in(ha, fake_api, account_entry, read_stats):
    last_hour = dt_util.utcnow().replace(minute=0, second=0, microsecond=0) - timedelta(days=60)
    await async_merge_and_import(
        ha,
        [GreenButtonReading(last_hour, 3600, 0.1, 0.2)],
        "home",
    )
    await read_stats(USAGE)
    api = fake_api(rows=recent_rows())
    with patch("custom_components.socalgas.coordinator.CHUNK_PAUSE_SECONDS", 0):
        await start(ha, account_entry(initial_import_done=True))
    assert api.downloads[0][0] <= last_hour
    assert api.downloads[-1][1].date() == datetime.now(ZoneInfo("America/Los_Angeles")).date()
    # No gap between consecutive requests, and none longer than the API allows.
    for (_, end), (begin, _) in zip(api.downloads, api.downloads[1:], strict=False):
        assert begin == end
    assert all(end - begin <= timedelta(days=30) for begin, end in api.downloads)


async def test_download_skips_hours_not_published_yet(
    ha, fake_api, account_entry, read_stats
):
    rows = recent_rows()
    fake_api(rows=[*rows, (rows[0][0] + timedelta(hours=5), 0, 0)])
    await start(ha, account_entry())
    assert len(await read_stats(USAGE)) == len(rows)


async def test_download_with_only_placeholders_counts_as_empty(ha, fake_api, account_entry):
    fake_api(rows=[(t, 0, 0) for t, _, _ in recent_rows()])
    entry = account_entry()
    await start(ha, entry)
    assert notifications(ha) == []
    assert not entry.data.get("initial_import_done")


async def reload(ha, entry):
    await ha.config_entries.async_reload(entry.entry_id)
    await ha.async_block_till_done(wait_background_tasks=True)


async def pass_time(ha, freezer, **delta):
    freezer.tick(timedelta(**delta))
    async_fire_time_changed(ha)
    await ha.async_block_till_done(wait_background_tasks=True)


async def test_restart_soon_after_an_update_does_not_log_in(
    ha, fake_api, account_entry, freezer
):
    api = fake_api(rows=recent_rows())
    entry = account_entry()
    await start(ha, entry)
    freezer.tick(timedelta(hours=10))
    await reload(ha, entry)
    assert api.logins == 1
    # The original schedule still holds: 24 hours after the last update.
    await pass_time(ha, freezer, hours=13)
    assert api.logins == 1
    await pass_time(ha, freezer, hours=2)
    assert api.logins == 2
    # And it keeps repeating after that.
    await pass_time(ha, freezer, hours=25)
    assert api.logins == 3


async def test_restart_long_after_an_update_logs_in(ha, fake_api, account_entry, freezer):
    api = fake_api(rows=recent_rows())
    entry = account_entry()
    await start(ha, entry)
    await ha.config_entries.async_unload(entry.entry_id)
    freezer.tick(timedelta(hours=30))
    await ha.config_entries.async_setup(entry.entry_id)
    await ha.async_block_till_done(wait_background_tasks=True)
    assert api.logins == 2


async def test_restart_after_a_failed_update_tries_again(ha, fake_api, account_entry):
    api = fake_api(auth_error=SoCalGasConnectionError("site down"))
    entry = account_entry(initial_import_done=True)
    await start(ha, entry)
    await reload(ha, entry)
    assert api.logins == 2


async def test_refreshing_more_than_twice_a_day_is_not_offered(ha, fake_api, account_entry):
    fake_api(rows=recent_rows())
    entry = account_entry()
    await start(ha, entry)
    flow = await ha.config_entries.options.async_init(entry.entry_id)
    flow = await ha.config_entries.options.async_configure(
        flow["flow_id"], {"next_step_id": "settings"}
    )
    with pytest.raises(InvalidData):
        await ha.config_entries.options.async_configure(
            flow["flow_id"], {"refresh_interval_hours": 11}
        )


async def test_existing_hourly_setting_is_slowed_down(ha, fake_api, account_entry):
    fake_api(rows=recent_rows())
    entry = account_entry()
    entry.add_to_hass(ha)
    ha.config_entries.async_update_entry(entry, options={"refresh_interval_hours": 1})
    await start(ha, entry)
    assert ha.data[DOMAIN][entry.entry_id].update_interval == timedelta(hours=12)
    # The settings form must open with a value it will accept.
    flow = await ha.config_entries.options.async_init(entry.entry_id)
    flow = await ha.config_entries.options.async_configure(
        flow["flow_id"], {"next_step_id": "settings"}
    )
    assert flow["data_schema"]({})["refresh_interval_hours"] == 12


async def submit_new_password(ha):
    (flow,) = reauth_flows(ha)
    result = await ha.config_entries.flow.async_configure(
        flow["flow_id"],
        {"username": "user@example.com", "password": "new-fake-password"},
    )
    await ha.async_block_till_done(wait_background_tasks=True)
    return result


async def test_new_password_logs_in_once(ha, fake_api, account_entry, read_stats):
    api = fake_api(rows=recent_rows(), auth_error=SoCalGasAuthError(BAD_PASSWORD))
    await start(ha, account_entry())
    api.auth_error = None
    api.logins = 0
    await submit_new_password(ha)
    assert len(await read_stats(USAGE)) == 3
    assert api.logins == 1


async def test_new_password_for_another_account_is_refused(ha, fake_api, account_entry):
    api = fake_api(rows=recent_rows(), auth_error=SoCalGasAuthError(BAD_PASSWORD))
    entry = account_entry(account_number="9999999999")
    await start(ha, entry)
    api.auth_error = None
    result = await submit_new_password(ha)
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "wrong_account"}
    assert api.closes == 2  # by the failed update, then by the refused login
    assert entry.data["account_number"] == "9999999999"
    assert entry.data["password"] == "not-a-real-password"


async def test_setup_login_is_only_used_by_its_own_account(
    ha, fake_api, account_entry, read_stats
):
    """A second account's login must not feed the first account's history."""
    api = fake_api(rows=recent_rows())
    other = account_entry(account_number="9999999999", initial_import_done=True)
    await start(ha, other)
    api.logins = 0
    flow = await credentials_flow(ha)
    for answer in ({"account_name": "Second"}, {"lookback_days": 5}):
        flow = await ha.config_entries.flow.async_configure(flow["flow_id"], answer)
    # The first account happens to refresh before the new entry starts.
    with patch.object(ha.config_entries, "async_setup", return_value=True):
        await ha.config_entries.flow.async_configure(flow["flow_id"], {})
        assert api.logins == 1
        await ha.data[DOMAIN][other.entry_id].async_refresh()
    assert api.logins == 2


async def test_evening_download_does_not_ask_for_tomorrow(
    ha, fake_api, account_entry, freezer
):
    freezer.move_to("2026-12-24T03:00:00+00:00")  # 7 PM on the 23rd in Los Angeles
    api = fake_api(rows=[])
    await start(ha, account_entry())
    # The API client sends the calendar date of whatever it is given.
    assert api.downloads[0][0].strftime("%m/%d/%y") == "12/18/26"
    assert api.downloads[-1][1].strftime("%m/%d/%y") == "12/23/26"


def cookie_entry(account_entry, **data):
    entry = account_entry(cookie="sid=pasted", **data)
    login = {"username", "password", "browserless_url"}
    return type(entry)(
        domain=DOMAIN, version=2, title="Home",
        data={k: v for k, v in entry.data.items() if k not in login},
    )


async def cookie_flow(ha):
    flow = await ha.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert "cookie" in flow["menu_options"]
    flow = await ha.config_entries.flow.async_configure(
        flow["flow_id"], {"next_step_id": "cookie"}
    )
    return await ha.config_entries.flow.async_configure(
        flow["flow_id"], {"cookie": "sid=pasted"}
    )


async def test_setup_with_a_cookie_imports_data(ha, fake_api, read_stats):
    api = fake_api(rows=recent_rows(), updated_cookie="sid=updated")
    flow = await cookie_flow(ha)
    for answer in ({"account_name": "Home"}, {"lookback_days": 5}, {}):
        flow = await ha.config_entries.flow.async_configure(flow["flow_id"], answer)
    await ha.async_block_till_done(wait_background_tasks=True)
    assert flow["type"] is FlowResultType.CREATE_ENTRY
    assert flow["result"].data["cookie"] == "sid=updated"
    assert "password" not in flow["result"].data
    assert len(await read_stats(USAGE)) == 3
    assert api.logins == 1


@pytest.mark.parametrize(
    ("error", "shown"),
    [
        (SoCalGasSessionExpired("expired"), "invalid_cookie"),
        (SoCalGasConnectionError("site down"), "site_unavailable"),
    ],
)
async def test_unusable_cookie_is_explained(ha, fake_api, error, shown):
    fake_api(auth_error=error)
    result = await cookie_flow(ha)
    assert result["step_id"] == "cookie"
    assert result["errors"] == {"base": shown}


async def test_cookie_screens_link_to_the_login_page(ha, fake_api, account_entry):
    fake_api(auth_error=SoCalGasSessionExpired("expired"))
    setup = await cookie_flow(ha)
    await start(ha, cookie_entry(account_entry))
    (flow,) = reauth_flows(ha)
    reauth = await ha.config_entries.flow.async_configure(flow["flow_id"])
    texts = await async_get_translations(ha, "en", "config", {DOMAIN})
    for form in (setup, reauth):
        text = texts[f"component.{DOMAIN}.config.step.{form['step_id']}.description"]
        shown = text.format(**form["description_placeholders"])
        assert "(https://myaccount.socalgas.com)" in shown


async def test_cookie_for_a_known_account_is_not_added_twice(ha, fake_api, account_entry):
    fake_api()
    account_entry().add_to_hass(ha)
    assert (await cookie_flow(ha))["reason"] == "already_configured"


async def test_cookies_updated_by_the_site_are_kept(ha, fake_api, account_entry):
    fake_api(rows=recent_rows(), updated_cookie="sid=updated")
    entry = cookie_entry(account_entry)
    await start(ha, entry)
    assert entry.data["cookie"] == "sid=updated"
    assert entry.data["initial_import_done"] is True
    fake_api(rows=recent_rows(), updated_cookie="sid=newer")
    await redownload(ha, entry)
    assert entry.data["cookie"] == "sid=newer"


async def test_running_update_does_not_replace_a_new_cookie(ha, fake_api, account_entry):
    gate = asyncio.Event()
    fake_api(rows=recent_rows(), gate=gate, updated_cookie="sid=updated")
    entry = cookie_entry(account_entry)
    entry.add_to_hass(ha)
    await ha.config_entries.async_setup(entry.entry_id)
    ha.config_entries.async_update_entry(entry, data={**entry.data, "cookie": "sid=new"})
    gate.set()
    await ha.async_block_till_done(wait_background_tasks=True)
    assert entry.data["cookie"] == "sid=new"


async def test_expired_session_asks_for_a_new_cookie(
    ha, fake_api, account_entry, read_stats
):
    api = fake_api(rows=recent_rows(), auth_error=SoCalGasSessionExpired("expired"))
    entry = cookie_entry(account_entry)
    await start(ha, entry)
    (flow,) = reauth_flows(ha)
    assert flow["step_id"] == "reauth_cookie"
    result = await ha.config_entries.flow.async_configure(
        flow["flow_id"], {"cookie": "sid=stale"}
    )
    assert result["errors"] == {"base": "invalid_cookie"}
    api.auth_error = None
    api.logins = 0
    result = await ha.config_entries.flow.async_configure(
        flow["flow_id"], {"cookie": "sid=new"}
    )
    await ha.async_block_till_done(wait_background_tasks=True)
    assert result["reason"] == "reauth_successful"
    assert entry.data["cookie"] == "sid=new"
    assert len(await read_stats(USAGE)) == 3
    assert api.logins == 1


async def test_site_outage_does_not_ask_for_a_cookie(ha, fake_api, account_entry):
    fake_api(auth_error=SoCalGasConnectionError("site down"))
    await start(ha, cookie_entry(account_entry))
    assert reauth_flows(ha) == []


async def test_redownload_with_an_expired_session_asks_for_a_cookie(
    ha, fake_api, account_entry
):
    api = fake_api(rows=recent_rows())
    entry = cookie_entry(account_entry)
    await start(ha, entry)
    api.auth_error = SoCalGasSessionExpired("expired")
    await redownload(ha, entry)
    (flow,) = reauth_flows(ha)
    assert flow["step_id"] == "reauth_cookie"
    assert any("expired" in m for m in notifications(ha))


@pytest.mark.parametrize("log_in", [cookie_flow, credentials_flow])
async def test_abandoned_setup_closes_its_connection(ha, fake_api, log_in):
    api = fake_api()
    flow = await log_in(ha)
    assert flow["step_id"] == "account_name"
    assert api.closes == 0
    ha.config_entries.flow.async_abort(flow["flow_id"])
    await ha.async_block_till_done()
    assert api.closes == 1


async def test_finished_setup_leaves_its_connection_to_the_entry(ha, fake_api):
    api = fake_api(rows=recent_rows())
    flow = await cookie_flow(ha)
    for answer in ({"account_name": "Home"}, {"lookback_days": 5}):
        flow = await ha.config_entries.flow.async_configure(flow["flow_id"], answer)
    with patch.object(ha.config_entries, "async_setup", return_value=True):
        await ha.config_entries.flow.async_configure(flow["flow_id"], {})
        await ha.async_block_till_done()
    assert api.closes == 0
