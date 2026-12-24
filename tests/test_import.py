"""Data import: what ends up in Home Assistant's long-term statistics."""
from datetime import datetime, timezone

import pytest
from homeassistant.data_entry_flow import FlowResultType

USAGE = "socalgas:gas_consumption_home"
COST = "socalgas:gas_cost_home"


def utc(*args):
    return datetime(*args, tzinfo=timezone.utc)


async def test_upload_stores_usage_and_cost_at_the_right_hour(add_by_upload, read_stats):
    # Midnight and 1 AM on a summer day in Los Angeles are 07:00 and 08:00 UTC.
    result = await add_by_upload(
        "Home", [(datetime(2026, 7, 1, 0), 6, 12), (datetime(2026, 7, 1, 1), 10, 20)]
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert await read_stats(USAGE) == [
        (utc(2026, 7, 1, 7), 6.0, 6.0),
        (utc(2026, 7, 1, 8), 10.0, 16.0),
    ]
    assert await read_stats(COST) == [
        (utc(2026, 7, 1, 7), 0.12, 0.12),
        (utc(2026, 7, 1, 8), 0.20, 0.32),
    ]


@pytest.mark.parametrize(
    ("name", "statistic_id"),
    [
        ("Gas 1234", "socalgas:gas_consumption_gas_1234"),
        ("Mom's House", "socalgas:gas_consumption_mom_s_house"),
        ("Beach-Condo", "socalgas:gas_consumption_beach_condo"),
        ("Home ", "socalgas:gas_consumption_home"),
    ],
)
async def test_any_account_name_can_be_imported(add_by_upload, read_stats, name, statistic_id):
    result = await add_by_upload(name, [(datetime(2026, 7, 1, 0), 6, 12)])
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert len(await read_stats(statistic_id)) == 1


async def test_reimporting_the_november_clock_change_does_not_double_count(
    ha, add_by_upload, upload_more, read_stats
):
    # Clocks go back on 2026-11-01. SoCal Gas lists 1 AM once.
    rows = [(datetime(2026, 11, 1, hour), 10, 20) for hour in range(4)]
    result = await add_by_upload("Home", rows)
    await read_stats(USAGE)
    await upload_more(result["result"], rows)
    assert [s for _, _, s in await read_stats(USAGE)] == [10.0, 20.0, 30.0, 40.0]


async def test_adding_an_account_again_continues_its_totals(ha, add_by_upload, read_stats):
    first = await add_by_upload("Home", [(datetime(2026, 7, 1, 0), 50, 100)])
    await read_stats(USAGE)
    await ha.config_entries.async_remove(first["result"].entry_id)

    await add_by_upload("Home", [(datetime(2026, 7, 2, 0), 10, 20)])
    assert [s for _, _, s in await read_stats(USAGE)] == [50.0, 60.0]
    assert [s for _, _, s in await read_stats(COST)] == [1.0, 1.2]


async def test_uploading_older_data_shifts_later_totals(
    add_by_upload, upload_more, read_stats
):
    result = await add_by_upload("Home", [(datetime(2026, 7, 2, 0), 10, 20)])
    await read_stats(USAGE)
    await upload_more(result["result"], [(datetime(2023, 1, 1, 0), 50, 100)])
    # More than two years apart: later totals must still move up.
    assert [s for _, _, s in await read_stats(USAGE)] == [50.0, 60.0]


async def test_two_accounts_cannot_share_a_name(add_by_upload):
    await add_by_upload("Mom House", [(datetime(2026, 7, 1, 0), 6, 12)])
    result = await add_by_upload("mom house", [(datetime(2026, 7, 1, 0), 9, 18)])
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"account_name": "name_in_use"}


@pytest.mark.parametrize("name", ["", "---", "!!!"])
async def test_account_name_without_letters_or_digits_is_rejected(add_by_upload, name):
    result = await add_by_upload(name, [(datetime(2026, 7, 1, 0), 6, 12)])
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"account_name": "invalid_name"}


async def test_new_data_after_a_long_gap_continues_the_totals(
    add_by_upload, upload_more, read_stats
):
    result = await add_by_upload("Home", [(datetime(2023, 1, 1, 0), 50, 100)])
    await read_stats(USAGE)
    await upload_more(result["result"], [(datetime(2026, 7, 1, 0), 10, 20)])
    assert [s for _, _, s in await read_stats(USAGE)] == [50.0, 60.0]
    assert [s for _, _, s in await read_stats(COST)] == [1.0, 1.2]


async def test_hours_not_published_yet_are_not_stored_as_zero(add_by_upload, read_stats):
    # SoCal Gas pads the last day with zeros; a zero before later usage is real.
    day = [(1, 10, 20), (2, 0, 0), (3, 10, 20), (4, 0, 0), (5, 0, 0)]
    await add_by_upload("Home", [(datetime(2026, 7, 1, h), v, c) for h, v, c in day])
    assert [state for _, state, _ in await read_stats(USAGE)] == [10.0, 0.0, 10.0]


async def test_uploading_an_old_file_keeps_newer_readings(
    add_by_upload, upload_more, read_stats
):
    day1 = [(datetime(2026, 7, 1, h), 10, 20) for h in range(2)]
    day2 = [(datetime(2026, 7, 2, h), 10, 20) for h in range(2)]
    result = await add_by_upload("Home", day1 + day2)
    await read_stats(USAGE)
    await upload_more(result["result"], day1 + [(t, 0, 0) for t, _, _ in day2])
    assert [state for _, state, _ in await read_stats(USAGE)] == [10.0] * 4
