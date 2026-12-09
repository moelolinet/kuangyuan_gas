"""Daily/monthly consumption end-to-end tests with a real recorder.

The integration derives both values from recorder history of its own
cumulative usage sensor.  The tests seed that history directly (with proper
metadata rows) and then check the computed sensors.
"""

from __future__ import annotations

from datetime import timedelta, timezone

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from homeassistant.components.recorder import get_instance
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME, STATE_UNAVAILABLE
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from conftest import BASE_URL
from custom_components.kuangyuan_gas import usage
from custom_components.kuangyuan_gas.const import (
    CONF_ACCOUNTS,
    CONF_BASE_URL,
    CONF_ENTITY_KEYS,
    CONF_LOW_BALANCE,
    CONF_RECHARGE_PAGES,
    CONF_SCAN_INTERVAL,
    CONF_SELECTED_UNOS,
    DOMAIN,
)

ACCOUNTS = [
    {
        "uno": "UNO000001",
        "tel": "13800000001",
        "owner": "张**三",
        "address": "某某区某某路1号101室",
        "category": "我家",
    },
    {
        "uno": "UNO000002",
        "tel": "13900000002",
        "owner": "李**四",
        "address": "某某区某某路2号202室",
        "category": "父母家",
    },
]

# The usage sensor is what both windows are computed from, so every test here
# asks for it for every meter the entry names - a meter with no usage sensor has
# no window to report, whatever else is displayed.
USAGE_KEYS = ["balance", "usage", "daily_usage", "monthly_usage", "supply",
              "low_balance", "updated_at", "last_recharge_amount",
              "last_recharge_time", "recharge_count", "refresh"]


@pytest.fixture(autouse=True)
def _recorder_first(recorder_mock, enable_custom_integrations):
    """Start the recorder before hass: the plugin requires that order."""
    yield


def build_entry(
    portal_url,
    entry_id="usage_entry",
    selected=("UNO000001",),
    accounts=None,
):
    """An entry for the meters named in ``selected``.

    The default is the single meter almost every test works with; the two-window
    tests name both, so nothing has to be patched onto an entry after the fact.
    ``accounts`` is the list the portal is taken to have reported, which is what
    limits the meters a selection can actually name.
    """
    return MockConfigEntry(
        domain=DOMAIN,
        title="旷远燃气 usage",
        data={
            CONF_USERNAME: "13800000001",
            CONF_PASSWORD: "secret",
            CONF_BASE_URL: portal_url,
            CONF_ACCOUNTS: accounts if accounts is not None else ACCOUNTS[:1],
            CONF_SELECTED_UNOS: list(selected),
            CONF_ENTITY_KEYS: USAGE_KEYS,
            CONF_SCAN_INTERVAL: 1800,
            CONF_LOW_BALANCE: 20.0,
            CONF_RECHARGE_PAGES: 1,
        },
        source="user",
        entry_id=entry_id,
        unique_id=f"{portal_url}|usage|{entry_id}",
    )


def ids_for(hass, entry_id):
    registry = er.async_get(hass)

    def _id(key):
        return registry.async_get_entity_id(
            "sensor", DOMAIN, f"{entry_id}_UNO000001_{key}"
        )

    return {
        "entry": entry_id,
        "usage": _id("usage"),
        "daily": _id("daily_usage"),
        "monthly": _id("monthly_usage"),
    }



def _epoch(moment):
    """Epoch seconds of a naive UTC datetime, the convention of the recorder."""
    if moment.tzinfo is None:
        return moment.replace(tzinfo=timezone.utc).timestamp()
    return moment.timestamp()


def _naive_now():
    """Naive UTC reference time, so seeding never depends on the machine zone."""
    return dt_util.utcnow().replace(tzinfo=None)


def _boundary(kind):
    """The window boundary the integration itself uses, as a naive local datetime.

    Taking the boundary from the integration instead of recomputing it here is what
    keeps these tests honest whatever time zone runs them.
    """
    window = (
        usage.month_window(dt_util.now())
        if kind == "month"
        else usage.day_window(dt_util.now())
    )
    return window.start.replace(tzinfo=None)


def _oldest_usable_day_baseline(day_boundary):
    """The oldest row a day lookup can still return, mirroring the query itself.

    ``usage`` decides in one place how far a day baseline may reach back; the tests
    derive that same limit instead of hardcoding three days and drifting apart.
    """
    return day_boundary - max(usage.LOOKBACK, usage.LOOKAHEAD)



def _epoch(moment):
    """Epoch seconds of a naive UTC datetime, the convention of the recorder."""
    if moment.tzinfo is None:
        return moment.replace(tzinfo=timezone.utc).timestamp()
    return moment.timestamp()


def _naive_now():
    """Naive UTC reference time, so seeding never depends on the machine zone."""
    return dt_util.utcnow().replace(tzinfo=None)


def _boundary(kind):
    """The window boundary the integration itself uses, as a naive local datetime.

    Taking the boundary from the integration instead of recomputing it here is what
    keeps these tests honest whatever time zone runs them.
    """
    window = (
        usage.month_window(dt_util.now())
        if kind == "month"
        else usage.day_window(dt_util.now())
    )
    return window.start.replace(tzinfo=None)


def _oldest_usable_day_baseline(day_boundary):
    """The oldest row a day lookup can still return, mirroring the query itself.

    ``usage`` decides in one place how far a day baseline may reach back; the tests
    derive that same limit rather than hardcode a number and drift apart from it.
    """
    return day_boundary - max(usage.LOOKBACK, usage.LOOKAHEAD)


def _point_between(after, before):
    """A naive UTC datetime between two limits, a quarter of the way along.

    The slack on both sides keeps a seeded reading inside its intended window even
    if the suite runs a few minutes after the instants the test measured against.
    """
    span = before - after
    assert span > timedelta(minutes=30), "the two limits are too close together"
    return after + span / 4


def _today_point():
    """A reading of today: past the day boundary, yet already in the past.

    ``None`` means today is too young for that, and the caller skips.  The margin
    is generous: every part of this suite measures minutes, and a test that lands
    one second on the wrong side of midnight - as the clock did while these lines
    were being written - is not a test of the integration.
    """
    day_boundary = _boundary("day")
    elapsed = _naive_now() - day_boundary
    if elapsed < timedelta(hours=1):
        return None
    # An hour at the very most clear of the boundary, and never later than now.
    return day_boundary + min(elapsed / 2, timedelta(minutes=30))


async def seed_history(hass, recorder, entity_id, points):
    """Insert recorded states for ``entity_id`` at the given timestamps.

    The integration only looks at the recorder, so this is exactly the data a real
    installation would have accumulated over time.  ``points`` takes naive UTC
    datetimes, the format the recorder itself stores.  The session is borrowed and
    released the way ``test_recorder_access.py`` pins down.
    """
    from homeassistant.components.recorder import db_schema

    def _write() -> None:
        session = recorder.get_session()
        try:
            meta = (
                session.query(db_schema.StatesMeta)
                .filter(db_schema.StatesMeta.entity_id == entity_id)
                .one_or_none()
            )
            if meta is None:
                meta = db_schema.StatesMeta(entity_id=entity_id)
                session.add(meta)
                session.flush()
            for when, value in points:
                ts = _epoch(when)
                session.add(
                    db_schema.States(
                        entity_id=entity_id,
                        state=str(value),
                        attributes=None,
                        last_changed=when,
                        last_changed_ts=ts,
                        last_reported_ts=ts,
                        last_updated=when,
                        last_updated_ts=ts,
                        old_state_id=None,
                        attributes_id=None,
                        context_id=None,
                        context_user_id=None,
                        context_parent_id=None,
                        origin_idx=0,
                        context_id_bin=b"",
                        context_user_id_bin=None,
                        context_parent_id_bin=None,
                        metadata_id=meta.metadata_id,
                    )
                )
            session.commit()
        finally:
            session.close()

    await get_instance(hass).async_add_executor_job(_write)
    await hass.async_block_till_done()


async def _setup(hass, entry):
    """Set one config entry up and return its entity ids plus coordinator."""
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    ids = ids_for(hass, entry.entry_id)
    assert all(ids.values()), ids
    return ids, hass.data[DOMAIN][entry.entry_id].coordinator


async def _forget_store(coord):
    """Drop whatever the first poll decided, so a test starts from a blank slate.

    The setup poll runs against an empty recorder, so it takes the reading the
    portal happens to report as the baseline of both windows.  A test that seeds
    its own history afterwards has to start without that answer anywhere: not in
    the payload, not among the remembered readings, not in the index of live
    windows, and not in the file - and it must not be read back from the file
    either, which is what the reload flag is for.
    """
    store = coord._baseline_store
    store._data.clear()
    store._exact.clear()
    store._live.clear()
    # The payload is gone from memory and from the file; only a read can put
    # anything back, so the flag that says "already read" has to go with it.
    store._loaded = False
    await store.async_flush()


async def _seed(hass, recorder_mock, entity_id, hours_ago_pairs):
    """Record readings a given number of hours ago, oldest first."""
    now = _naive_now()
    await seed_history(
        hass,
        recorder_mock,
        entity_id,
        [(now - timedelta(hours=hours), value) for hours, value in hours_ago_pairs],
    )


async def _purge_row(hass, recorder, value):
    """Delete the recorded rows whose state text is ``value``.

    This is what the recorder does on its schedule to its oldest rows, which is the
    trigger of the reported bug.
    """
    from homeassistant.components.recorder import db_schema

    def _delete() -> int:
        session = recorder.get_session()
        try:
            removed = (
                session.query(db_schema.States)
                .filter(db_schema.States.state == value)
                .delete(synchronize_session=False)
            )
            session.commit()
            return removed
        finally:
            session.close()

    removed = await get_instance(hass).async_add_executor_job(_delete)
    await hass.async_block_till_done()
    assert removed >= 1, f"no recorded row with state {value} existed"


async def test_daily_and_monthly_computed_from_history(hass, fake_portal, recorder_mock):
    """Daily = since local midnight, monthly = since the 1st at midnight.

    The portal reports a cumulative reading of 45.67 (see conftest).  A reading from
    before the 1st and one from before midnight both exist, so neither window needs a
    substitute and nothing is written to the store.
    """
    day_boundary = _boundary("day")
    month_boundary = _boundary("month")
    if day_boundary <= month_boundary:
        pytest.skip("needs a day other than the first of the month")
    if _naive_now() - day_boundary < timedelta(hours=25):
        pytest.skip("needs a full day so the boundary readings stay separated")
    if month_boundary - _oldest_usable_day_baseline(day_boundary) <= timedelta(minutes=30):
        pytest.skip("needs room between the two limits a reading has to fit between")
    old_point = _point_between(_oldest_usable_day_baseline(day_boundary), month_boundary)
    today_point = _today_point()
    if today_point is None:
        pytest.skip("needs an hour of today so a reading can follow midnight")

    entry = build_entry(BASE_URL)
    ids, coord = await _setup(hass, entry)
    await _forget_store(coord)
    await seed_history(
        hass, recorder_mock, ids["usage"], [(old_point, 28.0), (today_point, 40.0)]
    )
    await coord.async_refresh()
    await hass.async_block_till_done()

    daily = hass.states.get(ids["daily"])
    monthly = hass.states.get(ids["monthly"])
    assert daily is not None and monthly is not None
    assert float(daily.state) == pytest.approx(5.67, abs=0.02), daily.state
    assert float(monthly.state) == pytest.approx(17.67, abs=0.02), monthly.state
    for state, baseline in ((daily, 40.0), (monthly, 28.0)):
        assert state.attributes["source"] == "home_assistant_recorder"
        assert state.attributes["baseline_usage"] == pytest.approx(baseline)
        assert state.attributes["baseline_source"] == "before_boundary"
        assert state.attributes["baseline_frozen"] is False
        assert state.attributes["baseline_at"], "when the boundary reading was taken"
    assert not coord._baseline_store._data, "an exact baseline needs no freezing"


async def test_fresh_install_starts_at_zero_and_grows(hass, fake_portal, recorder_mock):
    """With no earlier reading the first poll becomes the baseline.

    Nothing has been recorded before the current reading, so that reading itself
    becomes the baseline of both windows and the values start at zero.  Whether it
    is taken as a reading shortly after midnight or as the first of the window - the
    two differ only by how soon after the boundary the poll happened to run - it is a
    substitute either way, so it is frozen and the nightly purge cannot move it; every
    later, higher reading still increases the value.

    The first poll has to have happened in the window being measured, so the suite
    waits for an hour of the day to have passed rather than assume the clock.
    """
    if _today_point() is None:
        pytest.skip("needs an hour of today so the first poll lies inside today")
    entry = build_entry(BASE_URL, entry_id="fresh_install")
    ids, coord = await _setup(hass, entry)

    daily = hass.states.get(ids["daily"])
    monthly = hass.states.get(ids["monthly"])
    assert daily is not None and monthly is not None
    assert float(daily.state) == pytest.approx(0.0, abs=0.001), daily.state
    assert float(monthly.state) == pytest.approx(0.0, abs=0.001), monthly.state
    for state in (daily, monthly):
        assert state.attributes["baseline_source"].endswith(usage.STORED_SUFFIX), (
            "the first reading of a window stands in for it, so it is frozen"
        )
        assert state.attributes["baseline_source"].startswith(usage.SOURCE_AFTER) or (
            state.attributes["baseline_source"].startswith(usage.SOURCE_WINDOW_START)
        ), state.attributes["baseline_source"]
    assert daily.attributes["baseline_frozen"] is True
    assert daily.attributes["baseline_at"], "when the substitute was taken"

    # The meter now reports more gas used: both values must increase.
    fake_portal.balances["UNO000001"] = (123.45, 47.67, "已通气")
    await coord.async_refresh()
    await hass.async_block_till_done()

    daily = hass.states.get(ids["daily"])
    monthly = hass.states.get(ids["monthly"])
    assert float(daily.state) == pytest.approx(2.0, abs=0.02), daily.state
    assert float(monthly.state) == pytest.approx(2.0, abs=0.02), monthly.state
    assert daily.attributes["baseline_usage"] == pytest.approx(45.67)


async def test_mid_month_install_still_reports_a_value(hass, fake_portal, recorder_mock):
    """Installed after the 1st: the value must work, not stay unknown forever.

    One reading sits between the month boundary and today, so nothing precedes the
    boundary and that reading stands in for it.  A substitute depends on which rows
    exist right now, so it is frozen for the rest of the window.  The day window has
    its own reading from after midnight, so the two windows end up with different
    baselines and report different numbers.
    """
    day_boundary = _boundary("day")
    month_boundary = _boundary("month")
    if day_boundary <= month_boundary:
        pytest.skip("needs a day other than the first of the month")
    # A reading between the month boundary and today, a quarter of the way along,
    # with slack on both sides so it stays inside the month wherever it runs.
    inside_month = day_boundary - month_boundary
    assert inside_month > timedelta(minutes=30), "the month has only just started"
    old_point = month_boundary + inside_month / 4
    today_point = _today_point()
    if today_point is None:
        pytest.skip("needs an hour of today so a reading can follow midnight")

    entry = build_entry(BASE_URL, entry_id="mid_month")
    ids, coord = await _setup(hass, entry)
    await _forget_store(coord)
    await seed_history(
        hass, recorder_mock, ids["usage"], [(old_point, 30.0), (today_point, 38.0)]
    )
    await coord.async_refresh()
    await hass.async_block_till_done()

    monthly = hass.states.get(ids["monthly"])
    daily = hass.states.get(ids["daily"])
    assert monthly.state not in (STATE_UNAVAILABLE, "unknown"), monthly.state
    # Today: 45.67 - 38.00, from a reading genuinely taken after midnight.
    assert float(daily.state) == pytest.approx(7.67, abs=0.02), daily.state
    assert daily.attributes["baseline_usage"] == pytest.approx(38.0)
    assert daily.attributes["baseline_source"] == "before_boundary"
    assert daily.attributes["baseline_frozen"] is False
    # This month: 45.67 - 30.00, from a substitute that is now frozen.
    assert float(monthly.state) == pytest.approx(15.67, abs=0.02), monthly.state
    assert monthly.attributes["baseline_usage"] == pytest.approx(30.0)
    assert monthly.attributes["baseline_source"] == "window_start_recorded+stored"
    assert monthly.attributes["baseline_frozen"] is True
    assert coord._baseline_store._data, "the substitute is written to disk"


async def test_month_baseline_survives_the_nightly_purge(hass, fake_portal, recorder_mock):
    """The reported bug: the month value jumped every day around three at night.

    Home Assistant deletes its oldest history rows on a schedule.  When the month
    baseline was simply the oldest row that happened to exist, that delete moved the
    baseline and with it the reported consumption.  A substitute is frozen for its
    window instead, so the purge changes nothing.
    """
    entry = build_entry(BASE_URL, entry_id="purge_stable")
    ids, coord = await _setup(hass, entry)
    await _forget_store(coord)
    fake_portal.balances["UNO000001"] = (123.45, 310.0, "已通气")
    if _today_point() is None:
        pytest.skip("needs an hour of today so a reading can lie in the past")
    await _seed(hass, recorder_mock, ids["usage"], [(2, 300.0), (1, 305.0)])
    await coord.async_refresh()
    await hass.async_block_till_done()

    first = hass.states.get(ids["monthly"])
    assert first is not None
    assert first.attributes["baseline_usage"] == pytest.approx(300.0)
    assert first.attributes["baseline_frozen"] is True
    assert float(first.state) == pytest.approx(10.0, abs=0.02), first.state

    await _purge_row(hass, recorder_mock, "300.0")
    await coord.async_refresh()
    await hass.async_block_till_done()

    second = hass.states.get(ids["monthly"])
    assert second is not None
    assert second.attributes["baseline_usage"] == pytest.approx(300.0), (
        "a frozen baseline must not follow the recorder as it is trimmed"
    )
    assert second.state == first.state, "the reported month value must not move"


async def test_the_day_rollover_lets_today_be_measured_from_today(
    hass, fake_portal, recorder_mock
):
    """A baseline of a finished window cannot describe the running one.

    This is the user-visible half of the bug: a day measured from a value left over
    from the day before charges yesterday gas as today, and the number moves again
    when that value is finally re-derived.  One window, one baseline, and the window
    is decided by the clock - never inherited.
    """
    day_boundary = _boundary("day")
    if _naive_now() - day_boundary < timedelta(hours=1):
        pytest.skip("needs an hour of today so a reading can lie in the past")

    entry = build_entry(BASE_URL, entry_id="day_rollover")
    ids, coord = await _setup(hass, entry)
    store = coord._baseline_store
    # One reading of today and one from before the 1st, so each window answers from
    # its own bounds: today can only be measured from the reading of today, because
    # that is the single row inside them.
    await _forget_store(coord)
    await seed_history(
        hass,
        recorder_mock,
        ids["usage"],
        [
            (_boundary("month") - timedelta(days=1), 280.0),
            (_today_point(), 305.0),
        ],
    )
    fake_portal.balances["UNO000001"] = (123.45, 307.0, "已通气")
    await coord.async_refresh()
    await hass.async_block_till_done()

    daily = hass.states.get(ids["daily"])
    monthly = hass.states.get(ids["monthly"])
    assert daily.attributes["baseline_usage"] == pytest.approx(305.0)
    assert float(daily.state) == pytest.approx(2.0, abs=0.02), daily.state
    assert monthly.attributes["baseline_usage"] == pytest.approx(280.0)
    assert float(monthly.state) == pytest.approx(27.0, abs=0.02), monthly.state
    # Both answers describe a boundary reading, so neither had to be written out:
    # a value that says "a reading really was taken by then" cannot drift when the
    # recorder trims the row, and the store keeps it in memory for the window.
    assert not store._data, "exact baselines need no payload"
    assert len(store._exact) == 2, store._exact

    # A leftover of yesterday arrives: the value a freeze kept when that day had
    # its own window and no boundary reading.  The store stands behind one day at
    # a time and that is today, so the leftover can be dropped without a second
    # thought, and today keeps being measured from its own reading.
    await store.async_put(
        "day",
        ids["usage"],
        day_boundary - timedelta(days=1),
        usage.Baseline(200.0, usage.SOURCE_AFTER),
    )
    assert store.get("day", ids["usage"], day_boundary) is None
    await coord.async_refresh()
    await hass.async_block_till_done()

    daily = hass.states.get(ids["daily"])
    assert daily.attributes["baseline_usage"] == pytest.approx(305.0), (
        "yesterday value cannot describe today"
    )
    assert float(daily.state) == pytest.approx(2.0, abs=0.02), daily.state
    assert not store._data, "the leftover went as quietly as it came"

    # When today itself ends, the store forgets it and rewrites the file, so a
    # restart finds nothing stale either: the rollover retires a baseline.
    store._window_now = lambda moment=day_boundary + timedelta(days=1): moment
    assert store.forget_expired_windows() >= 1
    assert store._data == {} and not store._exact, "nothing of a finished day is kept"
    await store.async_flush()
    assert await store._store.async_load() == {}, "nor is one left on disk"


async def test_two_meters_share_one_payload_without_losing_each_other(
    hass, fake_portal, recorder_mock
):
    """Freezing one meter must leave the other meter baseline in place.

    One store file covers the whole config entry, and each meter window is written
    one after the other.  Were a write to replace the payload instead of adding to
    it, whichever meter was frozen last would quietly delete the other one, and its
    number would be re-derived from whatever rows happened to be left.

    What the payload does collapse is the window, not the meter: it stands behind
    one day and one month at a time, so every meter of the same kind is asked about
    the same window - which is why a meter of today and a meter of yesterday cannot
    both be held.
    """
    entry = build_entry(
        BASE_URL,
        entry_id="two_meters",
        selected=["UNO000001", "UNO000002"],
        # Both meters are stored, as the portal reported them; the integration takes
        # its meters from the entry, and so does this test.
        accounts=ACCOUNTS,
    )
    ids, coord = await _setup(hass, entry)
    store = coord._baseline_store
    fake_portal.balances["UNO000002"] = (45.67, 320.0, "已通气")
    await coord.async_refresh()
    await hass.async_block_till_done()

    meters = coord.usage_entity_ids()
    assert sorted(meters) == ["UNO000001", "UNO000002"], sorted(meters)
    day = usage.day_window(usage.dt_util.now()).start
    month = usage.month_window(usage.dt_util.now()).start
    for index, entity_id in enumerate(sorted(meters.values())):
        await store.async_put(
            "day", entity_id, day, usage.Baseline(300.0 + index, usage.SOURCE_AFTER)
        )
    rows = sorted(store._data)
    for entity_id in meters.values():
        assert any(key.startswith(f"day|{entity_id}|") for key in rows), rows
        assert any(key.startswith(f"month|{entity_id}|") for key in rows), rows
    assert len(rows) == 4, "two meters, two windows each, one payload"

    # A day value for the day before moves the store day window back a day, and a
    # day window has one value per meter: the row of the other meter, of a window
    # the store no longer stands behind, goes rather than lingering to be served.
    await store.async_put(
        "day",
        sorted(meters.values())[1],
        day - timedelta(days=1),
        usage.Baseline(15.0, usage.SOURCE_AFTER),
    )
    after = sorted(store._data)
    assert any(
        f"|{(day - timedelta(days=1)).isoformat(sep=' ')}" in key for key in after
    ), after
    assert sum(1 for key in after if key.startswith("month|")) == 2, after
    assert sum(1 for key in after if key.startswith("day|")) == 1, after
    assert sorted(await store._store.async_load()) == after


async def test_month_search_reaches_back_further_than_the_day_search(
    hass, fake_portal, recorder_mock
):
    """A month baseline may be a month old; a day baseline must be one day old.

    Two recorded readings: one from before this month, one from inside today.  The
    month window has no lower bound, so its baseline is the month old row.  The day
    window only searches as far back as LOOKBACK, so that row is out of reach there
    and today is measured from today's own reading.  Were the day window as wide as
    the month one, both windows would share the month old baseline and today would
    charge last month's gas to today - 50.0 here instead of 10.0.
    """
    day_boundary = _boundary("day")
    month_boundary = _boundary("month")
    if month_boundary - _oldest_usable_day_baseline(day_boundary) < timedelta(days=2):
        pytest.skip("needs two days between the two lookback windows")
    today_point = _today_point()
    if today_point is None:
        pytest.skip("needs an hour of today so a reading can follow midnight")
    old_point = _point_between(_oldest_usable_day_baseline(day_boundary), month_boundary)

    entry = build_entry(BASE_URL, entry_id="lookback_width")
    ids, coord = await _setup(hass, entry)
    await _forget_store(coord)
    fake_portal.balances["UNO000001"] = (123.45, 450.0, "已通气")
    await seed_history(
        hass, recorder_mock, ids["usage"], [(old_point, 400.0), (today_point, 440.0)]
    )
    await coord.async_refresh()
    await hass.async_block_till_done()

    monthly = hass.states.get(ids["monthly"])
    daily = hass.states.get(ids["daily"])
    assert float(monthly.state) == pytest.approx(10.0, abs=0.02), monthly.state
    assert monthly.attributes["baseline_usage"] == pytest.approx(400.0)
    assert monthly.attributes["baseline_source"] == "before_boundary"
    assert monthly.attributes["baseline_frozen"] is False
    assert float(daily.state) == pytest.approx(10.0, abs=0.02), daily.state
    assert daily.attributes["baseline_usage"] == pytest.approx(440.0)
    assert daily.attributes["baseline_source"] == "before_boundary"
    assert daily.attributes["baseline_frozen"] is False
    assert not coord._baseline_store._data, "nothing had to be substituted"


async def test_purged_exact_baseline_keeps_being_reported(hass, fake_portal, recorder_mock):
    """An exact baseline stays valid after its row has been deleted.

    It records that a reading really was taken at or before the boundary, so the
    number does not depend on the row still existing once the recorder trimmed it.
    """
    day_boundary = _boundary("day")
    month_boundary = _boundary("month")
    if month_boundary - _oldest_usable_day_baseline(day_boundary) < timedelta(days=2):
        pytest.skip("needs two days between the two lookback windows")
    old_point = _point_between(_oldest_usable_day_baseline(day_boundary), month_boundary)

    entry = build_entry(BASE_URL, entry_id="purge_exact")
    ids, coord = await _setup(hass, entry)
    await _forget_store(coord)
    fake_portal.balances["UNO000001"] = (123.45, 450.0, "已通气")
    await seed_history(hass, recorder_mock, ids["usage"], [(old_point, 400.0)])
    await coord.async_refresh()
    await hass.async_block_till_done()

    monthly = hass.states.get(ids["monthly"])
    assert float(monthly.state) == pytest.approx(50.0, abs=0.02), monthly.state

    await _purge_row(hass, recorder_mock, "400.0")
    await coord.async_refresh()
    await hass.async_block_till_done()

    again = hass.states.get(ids["monthly"])
    assert float(again.state) == pytest.approx(50.0, abs=0.02), again.state
    assert again.attributes["baseline_usage"] == pytest.approx(400.0)
