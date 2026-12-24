"""Imports that overlap or follow closely.

These use a database file, as a real installation does. With the default
in-memory database, reads wait for writes and hide the problem. For the same
reason nothing here reads the results back between imports.
"""
import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from homeassistant.components.recorder import get_instance

from custom_components.socalgas.green_button_parser import GreenButtonReading
from custom_components.socalgas.statistics import async_merge_and_import

USAGE = "socalgas:gas_consumption_home"
COST = "socalgas:gas_cost_home"
START = datetime(2025, 1, 1, 8, tzinfo=timezone.utc)


@pytest.fixture
def recorder_db_url(tmp_path):
    return f"sqlite:///{tmp_path / 'ha.db'}"


def hours(first, count):
    return [
        GreenButtonReading(START + timedelta(hours=h), 3600, 0.1, 0.2)
        for h in range(first, first + count)
    ]


async def test_import_right_after_a_large_one_continues_its_total(ha, read_stats):
    # 9,500 hours is about the 13 months SoCal Gas allows in one export.
    await async_merge_and_import(ha, hours(0, 9500), "home")
    await async_merge_and_import(ha, hours(9500, 1), "home")
    totals = [s for _, _, s in await read_stats(USAGE)]
    assert len(totals) == 9501
    assert totals[-2:] == [95000.0, 95010.0]


async def test_simultaneous_imports_keep_one_running_total(ha, read_stats):
    await asyncio.gather(
        async_merge_and_import(ha, hours(0, 1), "home"),
        async_merge_and_import(ha, hours(1, 1), "home"),
    )
    assert [s for _, _, s in await read_stats(USAGE)] == [10.0, 20.0]


async def test_import_while_the_previous_one_is_being_written(ha, read_stats):
    # The recorder has taken the last job (cost) off its queue but may not have
    # committed it yet, so an empty queue does not mean the data is there.
    await async_merge_and_import(ha, hours(0, 9500), "home")
    async with asyncio.timeout(10):
        while not get_instance(ha)._queue.empty():
            await asyncio.sleep(0)
    await async_merge_and_import(ha, hours(9500, 1), "home")
    assert (await read_stats(USAGE))[-1][2] == 95010.0
    assert (await read_stats(COST))[-1][2] == 1900.2
