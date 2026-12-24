"""Shared fixtures. Tests run against a real Home Assistant and recorder."""
import logging
from contextlib import contextmanager
from unittest.mock import patch

import pytest
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.statistics import statistics_during_period
from homeassistant.config_entries import SOURCE_USER
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.socalgas.const import DOMAIN

from .helpers import FakeAPI, green_button_zip

# The HA test plugin logs every SQL statement, which makes large imports slow.
logging.getLogger("sqlalchemy.engine").setLevel(logging.WARNING)


@pytest.fixture
def ha(recorder_mock, enable_custom_integrations, hass):
    """Home Assistant with a real recorder and this integration available."""
    return hass


@pytest.fixture
def upload_file(tmp_path):
    """Make HA's file-upload lookup return a synthetic export."""

    @contextmanager
    def _use(rows):
        path = tmp_path / "export.zip"
        path.write_bytes(green_button_zip(rows))

        @contextmanager
        def fake(hass, file_id):
            yield path

        with patch("custom_components.socalgas.config_flow.process_uploaded_file", fake):
            yield

    return _use


@pytest.fixture
def fake_api():
    """Replace the API client everywhere with a FakeAPI built by the test."""
    patches = []

    def _install(**kwargs) -> FakeAPI:
        api = FakeAPI(**kwargs)
        for module in ("coordinator", "config_flow"):
            p = patch(f"custom_components.socalgas.{module}.SoCalGasAPI", api)
            p.start()
            patches.append(p)
        return api

    yield _install
    for p in patches:
        p.stop()


@pytest.fixture
def account_entry():
    """Build a config entry that logs in automatically."""

    def _make(**data) -> MockConfigEntry:
        return MockConfigEntry(
            domain=DOMAIN,
            version=2,
            title="Home",
            data={
                "account_name": "Home",
                "username": "user@example.com",
                "password": "not-a-real-password",
                "browserless_url": "http://browserless:3000",
                "account_number": "1234567890",
                "lookback_days": 5,
                **data,
            },
        )

    return _make


@pytest.fixture
def read_stats(ha):
    """Read back what was stored: [(utc start, state, sum), ...]."""

    async def _read(statistic_id):
        await get_instance(ha).async_block_till_done()
        result = await get_instance(ha).async_add_executor_job(
            statistics_during_period, ha, dt_util.utc_from_timestamp(0), None,
            {statistic_id}, "hour", None, {"state", "sum"},
        )
        return [
            (dt_util.utc_from_timestamp(r["start"]), r["state"], r["sum"])
            for r in result.get(statistic_id, [])
        ]

    return _read


@pytest.fixture
def add_by_upload(ha, upload_file):
    """Run the whole file-upload setup flow and return its final result."""

    async def _add(name, rows):
        with upload_file(rows):
            flow = await ha.config_entries.flow.async_init(
                DOMAIN, context={"source": SOURCE_USER}
            )
            flow = await ha.config_entries.flow.async_configure(
                flow["flow_id"], {"next_step_id": "upload"}
            )
            flow = await ha.config_entries.flow.async_configure(
                flow["flow_id"], {"uploaded_file": "0" * 32}
            )
            assert flow["step_id"] == "upload_name"
            flow = await ha.config_entries.flow.async_configure(
                flow["flow_id"], {"account_name": name}
            )
            await ha.async_block_till_done()
            return flow

    return _add


@pytest.fixture
def upload_more(ha, upload_file):
    """Upload a further file through an existing entry's options."""

    async def _more(entry, rows):
        with upload_file(rows):
            flow = await ha.config_entries.options.async_init(entry.entry_id)
            flow = await ha.config_entries.options.async_configure(
                flow["flow_id"], {"next_step_id": "upload"}
            )
            flow = await ha.config_entries.options.async_configure(
                flow["flow_id"], {"uploaded_file": "0" * 32}
            )
            await ha.async_block_till_done()
            return flow

    return _more
