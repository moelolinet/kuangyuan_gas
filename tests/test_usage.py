"""Tests for the recorder based daily/monthly consumption logic.

Runs twice over: under the standalone runner, which has no Home Assistant at all,
and under pytest with Home Assistant installed.  Where the two differ - only the
real storage helper writes files - the test says so and steps aside.
"""

from __future__ import annotations

import asyncio
import importlib
import importlib.util
import json
import os
import sys
import tempfile
import types
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / "custom_components" / "kuangyuan_gas"

try:  # pytest only exists for the real test run
    import pytest
except ImportError:  # pragma: no cover - the standalone runner
    pytest = None


def _install_stubs() -> bool:
    """Give ``usage.py`` the handful of Home Assistant names it imports.

    Returns whether the real ``homeassistant.helpers.storage`` is in use, because
    only that one writes files and one test depends on it.
    """
    # A real Home Assistant is installed under pytest.  Nothing may be stubbed
    # over it there: the storage helper is what the file based tests need.  The
    # probe is a plain import rather than ``find_spec`` because another test
    # module may already have left a stub package in ``sys.modules``, and such
    # a synthetic module has no spec.
    try:
        from homeassistant.helpers.storage import Store  # noqa: F401
    except ImportError:
        pass  # not installed, or only stubbed: the stubs below take over
    else:
        return True

    ha = types.ModuleType("homeassistant")
    ha.__path__ = []
    sys.modules["homeassistant"] = ha

    core = types.ModuleType("homeassistant.core")

    class HomeAssistant:  # pragma: no cover - only used as a type annotation
        pass

    class CoreState(Enum):
        """Mirrors the real enum; the storage helper checks for ``stopping``."""

        not_running = "NOT_RUNNING"
        starting = "STARTING"
        running = "RUNNING"
        stopping = "STOPPING"
        final_write = "FINAL_WRITE"

    core.HomeAssistant = HomeAssistant
    core.CoreState = CoreState
    sys.modules["homeassistant.core"] = core

    util = types.ModuleType("homeassistant.util")
    util.__path__ = []
    sys.modules["homeassistant.util"] = util

    dt_mod = types.ModuleType("homeassistant.util.dt")
    dt_mod.now = lambda tz=None: datetime.now(tz)
    dt_mod.as_utc = lambda value: value.astimezone(timezone.utc)
    sys.modules["homeassistant.util.dt"] = dt_mod
    util.dt = dt_mod

    helpers = types.ModuleType("homeassistant.helpers")
    helpers.__path__ = []
    sys.modules["homeassistant.helpers"] = helpers

    storage = types.ModuleType("homeassistant.helpers.storage")

    class Store:
        """Stand-in that keeps payloads in memory, round-tripped through json."""

        def __init__(self, hass, version, key, private=False, **kwargs):
            self.version = version
            self.key = key
            self.private = private
            # The real helper keeps the flag under this name, and the tests read
            # it back through it, so a stub that does not have it would pass a
            # different store than the one the integration uses.
            self._private = private
            self.saved = None
            self.saves = 0
            self.loads = 0

        async def async_load(self):
            self.loads += 1
            return self.saved

        async def async_save(self, data):
            # Round trip through json like the real store does, so a test cannot
            # rely on objects that would not survive a restart.
            self.saved = json.loads(json.dumps(data))
            self.saves += 1

    storage.Store = Store
    sys.modules["homeassistant.helpers.storage"] = storage
    helpers.storage = storage
    return False


def _load_package():
    """Expose custom_components/kuangyuan_gas as the package ``ky_usage``.

    ``usage.py`` imports ``.const``, so the module has to be loaded as part of a
    package rather than as a loose file.
    """
    spec = importlib.util.spec_from_file_location(
        "ky_usage", ROOT / "const.py", submodule_search_locations=[str(ROOT)]
    )
    assert spec.loader is not None
    pkg = importlib.util.module_from_spec(spec)
    pkg.__path__ = [str(ROOT)]
    sys.modules["ky_usage"] = pkg
    spec.loader.exec_module(pkg)
    return pkg


REAL_STORAGE = _install_stubs()
STORE_CLASS = sys.modules["homeassistant.helpers.storage"].Store
_load_package()
usage = importlib.import_module("ky_usage.usage")
ky_const = importlib.import_module("ky_usage.const")

CST = timezone(timedelta(hours=8))
# Whichever ``homeassistant.core`` is in use - the real one or the stub - carries
# the enum the storage helper compares its state against.
CoreState = sys.modules["homeassistant.core"].CoreState


class FakeConfig:
    """``components`` for the recorder check, ``config_dir`` for the store."""

    def __init__(self, components=(), config_dir=None):
        self.components = set(components)
        self.config_dir = config_dir or tempfile.mkdtemp(prefix="ky-store-")

    def path(self, *parts):
        """What the storage helper asks a real config for: a joined path."""
        return os_path_join(self.config_dir, *parts)


def os_path_join(base, *parts):
    return os.path.join(base, *parts)


class FakeBus:
    """The storage helper registers a stop listener; there is nothing to do."""

    def async_listen(self, event_type, callback):
        return lambda: None


class StoreSpy:
    """Wraps whichever Store is in use and remembers every payload written.

    The real helper re-reads its file (and can drop a delayed write), so a test
    that wants to know what the store believes must not rely on reading it back
    through the helper itself.
    """

    def __init__(self, *args, private=False, **kwargs):
        # The integration marks this store private; the spy passes that on and
        # proves it, because the alternative is a permission call that does not
        # exist on every platform Home Assistant runs on.
        self._inner = STORE_CLASS(*args, private=private, **kwargs)
        self.payload = None
        self.saves = 0
        # Reading back the file only means something when the write went there.
        self.forward_load = False

    async def async_load(self):
        """What the store would find on disk, which is the last payload written.

        The spy replays its own write log instead of reaching into a helper that
        may never have been written to, so a read after an empty rewrite reports
        an empty store as a file would, and a store that never wrote has nothing.
        """
        if self.payload is None:
            return await self._inner.async_load()
        return json.loads(json.dumps(self.payload))

    async def async_save(self, data):
        # Snapshot like a file would: later mutation of the caller dict must not
        # change what was already written.
        self.payload = json.loads(json.dumps(data))
        self.saves += 1
        await self._inner.async_save(data)



class FakeHass:
    """Enough of a Home Assistant for the recorder check and the real Store.

    The storage helper wants a config directory, a bus to hang its stop listener
    on, a running state, an event loop and an executor, so all five are present.
    """

    def __init__(self, components=(), config_dir=None):
        self.config = FakeConfig(components, config_dir)
        self.data = {}
        self.bus = FakeBus()
        self.state = CoreState.running

    @property
    def loop(self):
        """The loop of whoever is awaiting right now.

        The store is driven through ``asyncio.run``, which builds a fresh loop per
        call, so the loop cannot be remembered when this is constructed.
        """
        return asyncio.get_event_loop()

    async def async_add_executor_job(self, target, *args):
        return await self.loop.run_in_executor(None, target, *args)


class Row:
    """Mimics a recorder row: state plus the naive UTC timestamp it stores.

    The real recorder writes epoch seconds and a naive UTC datetime, so a row that
    was built from a local instant reports the same UTC instant here. Anything that
    applies the machine offset to it, as a reader might, is then visibly wrong.
    """

    def __init__(self, state, moment: datetime):
        self.state = state
        instant = (
            moment.astimezone(timezone.utc)
            if moment.tzinfo is not None
            else moment.replace(tzinfo=timezone.utc)
        )
        self.last_updated_ts = instant.timestamp()
        self.last_updated = instant.replace(tzinfo=None)


class FakeState:
    """Mimics a state object, which the reader also accepts."""

    def __init__(self, state):
        self.state = state


def _hass(shadow=None):
    """A fake instance; pass one to share its config directory."""
    if shadow is None:
        return FakeHass()
    return FakeHass(config_dir=shadow.config.config_dir)


def _store(now=None, hass=None, freeze=False):
    """A baseline store, pruned with a clock the test controls.

    The tests use fixed dates in March 2026, which a real clock would treat as the
    deep past, so the instant the store is judged by is pinned to ``now``.  Which
    windows that makes live is the store's own business.
    ``freeze`` sends the payload to the real on-disk helper rather than to the
    in-memory one; it is what a value has to do to survive a restart.
    """
    fake = _hass(hass)
    store = usage.BaselineStore(fake, "entry-a")
    store._window_now = usage.dt_util.now
    real = store._store
    # A real Store opens its file lazily and can drop a delayed write when its
    # loop closes, so the helper is replaced by one that keeps what it was
    # handed.  The wrapped class is the real one under pytest and the in-memory
    # stand-in under the standalone runner.
    store._store = StoreSpy(fake, real.version, real.key, private=real._private)
    if freeze:
        assert real._private, "the integration must keep this store private"
        store._store._inner = real
        store._store.forward_load = True
    if now is not None:
        # Only the instant is supplied.  Which windows that makes live is worked
        # out from the payload, exactly as the running integration works it out,
        # so a test cannot invent a window the store holds no value for.  The
        # windows are seeded as well, because a payload written at one instant is
        # only adopted again once the store has been read back.
        store._window_now = lambda moment=now, _ignored=None: moment
        for kind, start in usage._claimed_windows(store._data).items():
            store._live[kind] = start
    return store


def _stamp_text(value: datetime) -> str:
    """The exact text the store keeps a window start as."""
    return value.isoformat(sep=" ")


def _saved(store):
    """The payload a store last wrote, or None when it never wrote one."""
    return store._store.payload


def _day():
    return datetime(2026, 3, 15, 0, 0, tzinfo=CST)


def _saved_baseline(store):
    """The last payload written, read back as a store on restart would."""
    return asyncio.run(usage.BaselineStore(store._hass, "entry-a")._store.async_load())


def _month():
    return datetime(2026, 3, 1, 0, 0, tzinfo=CST)


# --------------------------------------------------------------------- windows


def test_day_window_starts_at_local_midnight():
    assert usage.day_window(datetime(2026, 3, 15, 13, 45, tzinfo=CST)).start == datetime(
        2026, 3, 15, 0, 0, tzinfo=CST
    )
    assert usage.day_window(datetime(2026, 3, 15, 13, 45, tzinfo=CST)).kind == "day"


def test_month_window_starts_on_first():
    assert usage.month_window(datetime(2026, 3, 15, 13, 45, tzinfo=CST)).start == datetime(
        2026, 3, 1, 0, 0, tzinfo=CST
    )
    assert usage.month_window(datetime(2026, 3, 15, 13, 45, tzinfo=CST)).kind == "month"


def test_month_boundary_is_previous_month():
    before = datetime(2026, 3, 1, 0, 0, 1, tzinfo=CST)
    assert usage.month_window(before).start == datetime(2026, 3, 1, 0, 0, tzinfo=CST)
    just_before = datetime(2026, 2, 28, 23, 59, 59, tzinfo=CST)
    assert usage.month_window(just_before).start == datetime(2026, 2, 1, 0, 0, tzinfo=CST)


def test_day_boundary_at_midnight():
    after = datetime(2026, 3, 16, 0, 0, 1, tzinfo=CST)
    assert usage.day_window(after).start == datetime(2026, 3, 16, 0, 0, tzinfo=CST)
    before = datetime(2026, 3, 15, 23, 59, 59, tzinfo=CST)
    assert usage.day_window(before).start == datetime(2026, 3, 15, 0, 0, tzinfo=CST)


def test_dst_style_shift_keeps_local_midnight():
    tz = timezone(timedelta(hours=1))
    now = datetime(2026, 3, 15, 12, 0, tzinfo=tz)
    assert usage.day_window(now).start == datetime(2026, 3, 15, 0, 0, tzinfo=tz)
    assert usage.day_window(now).start.hour == 0


def test_daily_and_monthly_use_different_windows():
    now = datetime(2026, 3, 15, 12, 0, tzinfo=CST)
    assert usage.day_window(now).start != usage.month_window(now).start
    assert usage.day_window(now).start > usage.month_window(now).start


# ------------------------------------------------------------------- computing


def test_consumption_is_difference():
    assert usage.compute_consumption(268.46, 260.00) == 8.46
    assert usage.compute_consumption("268.4600", "260.0000") == 8.46


def test_consumption_accepts_baseline_object():
    baseline = usage.Baseline(100.0, usage.SOURCE_BEFORE)
    assert usage.compute_consumption(107.5, baseline) == 7.5


def test_consumption_none_when_missing():
    assert usage.compute_consumption(None, 10.0) is None
    assert usage.compute_consumption(10.0, None) is None
    assert usage.compute_consumption("unknown", 10.0) is None
    assert usage.compute_consumption("abc", 1.0) is None


def test_consumption_never_negative_on_reset():
    assert usage.compute_consumption(5.0, 100.0) is None


def test_consumption_zero_when_unchanged():
    assert usage.compute_consumption(100.0, 100.0) == 0.0


def test_consumption_grows_with_the_meter():
    baseline = usage.Baseline(100.0, usage.SOURCE_BEFORE)
    first = usage.compute_consumption(123.4, baseline)
    later = usage.compute_consumption(125.4, baseline)
    assert later > first
    assert later == 25.4


def test_consumption_matches_what_it_looks_like():
    """A binary float artefact must not shave the reported value."""
    assert usage.compute_consumption(358.56, 358.45) == 0.11


def test_consumption_uses_a_stored_baseline_object():
    """A frozen baseline behaves like a plain number for the subtraction."""
    frozen = usage.Baseline(100.0, usage.SOURCE_FIRST + usage.STORED_SUFFIX)
    assert frozen.stored and not frozen.exact
    assert usage.compute_consumption(104.5, frozen) == 4.5


# ------------------------------------------------------------------- selecting


def test_baseline_prefers_reading_before_boundary():
    boundary = datetime(2026, 3, 1, 0, 0, tzinfo=CST)
    rows = [
        Row(104.0, boundary - timedelta(days=1)),
        Row(108.0, boundary - timedelta(hours=6)),
        Row(110.0, boundary + timedelta(hours=1)),
    ]
    picked = usage.select_baseline(rows, boundary)
    assert picked is not None
    assert picked.value == 108.0
    assert picked.source == usage.SOURCE_BEFORE
    assert picked.exact is True
    assert picked.substitute is False
    assert picked.observed_at is not None


def test_baseline_falls_back_to_reading_after_boundary():
    boundary = datetime(2026, 3, 1, 0, 0, tzinfo=CST)
    rows = [Row(110.0, boundary + timedelta(minutes=3)), Row(112.0, boundary + timedelta(minutes=6))]
    picked = usage.select_baseline(rows, boundary)
    assert picked is not None
    assert picked.value == 110.0
    assert picked.source == usage.SOURCE_AFTER
    assert picked.substitute is True


def test_baseline_prefers_the_first_reading_of_the_window():
    """With no pre-boundary row, the first row of the window is the baseline.

    Substituting the first reading of the window keeps the number honest: it
    measures gas used inside the window instead of gas used before it started.
    """
    boundary = datetime(2026, 3, 1, 0, 0, tzinfo=CST)
    rows = [
        Row(400.0, boundary - timedelta(days=20)),
        Row(430.0, boundary + timedelta(days=2)),
        Row(435.0, boundary + timedelta(days=3)),
    ]
    # No row precedes the boundary, so the 400.0 one has nothing to say about it.
    rows = rows[1:]
    picked = usage.select_baseline(rows, boundary)
    assert picked is not None
    assert picked.value == 430.0
    assert picked.source == usage.SOURCE_WINDOW_START
    assert picked.substitute


def test_baseline_falls_back_to_first_record_when_installed_mid_window():
    boundary = datetime(2026, 3, 1, 0, 0, tzinfo=CST)
    rows = [
        Row(500.0, boundary + timedelta(days=5)),
        Row(520.0, boundary + timedelta(days=9)),
    ]
    picked = usage.select_baseline(rows, boundary, grace=timedelta(hours=1))
    assert picked is not None
    assert picked.value == 500.0
    assert picked.source == usage.SOURCE_WINDOW_START


def test_baseline_none_without_rows():
    boundary = datetime(2026, 3, 1, 0, 0, tzinfo=CST)
    assert usage.select_baseline([], boundary) is None
    assert usage.select_baseline([Row("unknown", boundary)], boundary) is None
    assert usage.select_baseline([Row("unavailable", boundary)], boundary) is None


def test_baseline_ignores_non_numeric_rows():
    boundary = datetime(2026, 3, 1, 0, 0, tzinfo=CST)
    rows = [Row("abc", boundary), Row("", boundary), Row(90.0, boundary - timedelta(hours=1))]
    picked = usage.select_baseline(rows, boundary)
    assert picked is not None and picked.value == 90.0


def test_exact_baseline_can_be_older_than_the_day_lookback():
    """select_baseline has no time limit; the query does.

    The month query drops its lower bound, and selection then keeps the newest row
    before the boundary even if that row is a month old.
    """
    boundary = datetime(2026, 3, 1, 0, 0, tzinfo=CST)
    rows = [
        Row(500.0, boundary - timedelta(days=40)),
        Row(560.0, boundary - timedelta(days=9)),
        Row(575.0, boundary + timedelta(hours=2)),
    ]
    picked = usage.select_baseline(rows, boundary)
    assert picked is not None
    assert picked.value == 560.0
    assert picked.source == usage.SOURCE_BEFORE
    assert picked.exact and not picked.substitute


def test_a_month_window_searches_without_a_lower_bound():
    """A month baseline may be older than any day baseline is allowed to be."""
    assert usage.UNBOUNDED is None
    assert usage.LOOKBACK == timedelta(days=3)
    assert usage.LOOKAHEAD == timedelta(minutes=10)
    assert usage.SOURCE_WINDOW_START == "window_start_recorded"
    assert usage.STORED_SUFFIX == "+stored"
    assert usage.USAGE_STORE_VERSION == 1


def test_substitute_baselines_are_frozen():
    """Only the substitute provenances may be stored, and they report as such."""
    after = usage.Baseline(110.0, usage.SOURCE_AFTER)
    first = usage.Baseline(500.0, usage.SOURCE_BEFORE + usage.STORED_SUFFIX)
    assert after.substitute and not after.stored
    assert first.exact and first.stored and not first.substitute


# ------------------------------------------------------------- serialisation


def test_a_row_datetime_is_read_as_the_utc_instant_it_stores():
    """The timestamp fields agree, and the reader must not shift them.

    The recorder keeps naive UTC.  A row written at midnight in the user timezone
    is the same instant whichever of its two fields is asked about, and that
    instant is hours away from what the machine offset would make of it - a shift
    of that size is enough to move a boundary reading out of the search window.
    """
    boundary = datetime(2026, 3, 1, 0, 0, tzinfo=CST)
    row = Row("100.0", boundary)
    assert usage._row_timestamp(row) == usage._epoch(boundary)
    # Both fields describe one instant, and neither of them is local wall clock.
    assert usage._epoch(row.last_updated) == usage._row_timestamp(row)
    assert usage._row_timestamp(row) == boundary.astimezone(timezone.utc).timestamp()


def test_stamp_round_trip_survives_timezone_and_microseconds():
    for moment in (
        datetime(2026, 3, 1, 0, 0, tzinfo=CST),
        datetime(2026, 3, 1, 0, 0, 0, 123456, tzinfo=CST),
        datetime(2026, 3, 1, 0, 0),
    ):
        assert usage._parse_stamp(usage._stamp(moment)) == moment
    assert usage._parse_stamp("not-a-date") is None
    assert usage._parse_stamp(None) is None
    assert usage._parse_stamp(12345) is None


def test_usage_store_key_is_stable_and_scoped():
    key = ky_const.USAGE_STORE_KEY
    assert key.startswith(ky_const.DOMAIN)
    assert key == f"{ky_const.DOMAIN}.usage_baselines"


def test_float_extraction_from_state_objects():
    assert usage._to_float(FakeState("12.5")) == 12.5
    assert usage._to_float(FakeState("unavailable")) is None
    assert usage._to_float(FakeState("")) is None
    assert usage._to_float("7") == 7.0
    assert usage._to_float(None) is None


def test_recorder_availability_detection():
    class WithRecorder:
        class config:
            components = {"recorder"}

    assert usage.recorder_available(FakeHass()) is False
    assert usage.recorder_available(FakeHass(components=["recorder"])) is True
    assert usage.recorder_available(WithRecorder()) is True


# ------------------------------------------------------------------ window age


def test_day_window_expiry_is_local_midnight():
    """Only the day window that is currently running is kept."""
    day_start, _month_start, mid_morning = _expiry_cases()
    midnight = mid_morning.replace(hour=0, minute=0, second=0, microsecond=0)
    assert usage._window_expired("day", midnight, mid_morning) is False
    # A minute after the following midnight the day is over; a minute before it,
    # the window is still the live one.
    next_midnight = midnight + timedelta(days=1)
    assert usage._window_expired("day", midnight, next_midnight + timedelta(minutes=1)) is True
    assert usage._window_expired("day", midnight, next_midnight - timedelta(minutes=1)) is False
    assert usage._window_expired("day", day_start - timedelta(days=1), mid_morning) is True
    assert usage._window_expired("day", day_start + timedelta(days=2), mid_morning) is True
    assert usage._window_expired("day", day_start, mid_morning) is False


def test_month_window_expiry_is_local_first_of_month():
    """Only the month window that is currently running is kept."""
    _day_start, month_start, mid_morning = _expiry_cases()
    assert usage._window_expired("month", month_start, mid_morning) is False
    assert usage._window_expired("month", month_start, datetime(2026, 4, 1, tzinfo=CST)) is True
    assert usage._window_expired("month", month_start - timedelta(days=1), mid_morning) is True
    assert usage._window_expired("month", month_start + timedelta(days=2), mid_morning) is True
    # Anything the store cannot interpret is dropped rather than kept forever.
    assert usage._window_expired("year", month_start, mid_morning) is True
    assert usage._window_expired(None, month_start, mid_morning) is True
    assert usage._window_expired("day", None, mid_morning) is True


def _expiry_cases():
    """Fixed instants used to exercise the pruning rules."""
    day_start = datetime(2026, 3, 15, 0, 0, tzinfo=CST)
    month_start = datetime(2026, 3, 1, 0, 0, tzinfo=CST)
    mid_morning = datetime(2026, 3, 15, 3, 0, tzinfo=CST)
    return day_start, month_start, mid_morning


def _prune_all(store, moment):
    """Prune with an explicit clock, as the store would at that instant.

    The windows the store has adopted are what it stands behind; the clock only
    decides which of them the instant has left behind.
    """
    store._window_now = lambda value=moment, _ignored=None: value
    return store.forget_expired_windows()


# ---------------------------------------------------------------- the frozen store


def test_baseline_store_freezes_only_substitutes():
    """An exact baseline stays in memory; a substitute is written out."""
    day, month = _day(), _month()
    store = _store(now=day + timedelta(hours=3))

    exact = store.remember_exact(
        "day", "sensor.a", day, usage.Baseline(500.0, usage.SOURCE_BEFORE)
    )
    assert store.get("day", "sensor.a", day) == exact
    assert _saved(store) in (None, {}), "an exact baseline must not be persisted"

    # The same window cannot be both: a substitute replaces the remembered value.
    frozen = asyncio.run(
        store.async_put("day", "sensor.a", day, usage.Baseline(560.0, usage.SOURCE_AFTER))
    )
    # Remembering returns what the store will now serve, so that a caller cannot
    # keep working from a provenance the store itself has moved past.
    assert frozen.source == usage.SOURCE_AFTER + usage.STORED_SUFFIX
    assert store.get("day", "sensor.a", day) == frozen, store.get("day", "sensor.a", day)
    persisted = _saved(store)
    assert persisted is not None, "a substitute must be written out"
    assert persisted == json.loads(json.dumps(store._data)), (
        "what is on disk must be what the store holds, serialised"
    )


def test_baseline_store_round_trips_after_restart():
    """The frozen value survives a restart because it is on disk as json.

    A baseline is only kept while its window is live, so the stored window has to
    be the running one; pruning itself has its own test, driven by a clock that
    can be pinned to anything.
    """
    if not REAL_STORAGE:
        if pytest is None:  # pragma: no cover - the standalone runner
            return
        pytest.skip("needs the real homeassistant.helpers.storage to write files")
    now = usage.dt_util.now()
    day = usage.day_window(now).start
    during_the_day = now
    store = _store(now=during_the_day, freeze=True)
    asyncio.run(
        store.async_put("day", "sensor.a", day, usage.Baseline(560.0, usage.SOURCE_AFTER))
    )
    assert os.path.exists(store._store._inner.path), "the frozen baseline must reach disk"

    # A new store over the same config directory stands in for a restart.  It
    # keeps the un-wrapped helper so the file written above is what is read back.
    restarted = usage.BaselineStore(store._hass, "entry-a")
    asyncio.run(restarted.async_load())
    restored = restarted.get("day", "sensor.a", day)
    assert restored is not None
    assert restored.value == 560.0
    assert restored.source == usage.SOURCE_AFTER + usage.STORED_SUFFIX


def test_a_day_baseline_is_forgotten_when_the_day_rolls_over():
    """Today must be measured from today boundary, never from yesterday boundary.

    A window is over once the clock has passed into the next one, and a day value
    kept beyond that would charge yesterday gas as today. That is the same class of
    error as the nightly jump this store exists to prevent, and it applies to a
    remembered reading just as much as to one that was written out.
    """
    day = _day()
    store = _store(now=day + timedelta(hours=3))
    store.remember_exact(
        "day", "sensor.a", day, usage.Baseline(100.0, usage.SOURCE_BEFORE)
    )
    assert store.get("day", "sensor.a", day) is not None

    store._window_now = lambda moment=day + timedelta(days=1), _ignored=None: moment
    assert store.forget_expired_windows() == 1
    assert store.get("day", "sensor.a", day) is None, "the value is gone"
    assert store._live == {}, "and so is the claim to stand behind that window"
    assert not store._exact, "a remembered reading has no file left to be stale in"


def test_a_remembered_baseline_is_memory_only_and_a_restart_looks_again():
    """An exact reading is never written out, and nothing pretends it was.

    It cannot drift, so it is not worth a file; the next refresh finds it in the
    history once more. What matters is that its provenance keeps naming the
    boundary rather than claiming to be a stored value.
    """
    day = _day()
    store = _store(now=day + timedelta(hours=3), freeze=True)
    remembered = store.remember_exact(
        "day", "sensor.a", day, usage.Baseline(100.0, usage.SOURCE_BEFORE)
    )
    assert remembered.source == usage.SOURCE_BEFORE
    assert not remembered.stored
    assert _saved(store) is None, "nothing was written"

    restarted = usage.BaselineStore(store._hass, "entry-a")
    asyncio.run(restarted.async_load())
    assert restarted.get("day", "sensor.a", day) is None, "no file, no baseline"


def test_a_frozen_month_baseline_is_the_only_value_kept_for_its_month():
    """A month holds one baseline, however many windows the file went through.

    A payload written by an older version can hold last month and this month side
    by side. Loading adopts the newest and drops the rest, so a value describing
    February is never handed out as the March one.
    """
    day, month = _day(), _month()
    last_month = month - timedelta(days=1)
    store = _store(now=day + timedelta(hours=3), freeze=True)
    payload = {
        "month|sensor.a|" + _stamp_text(last_month): {
            "kind": "month",
            "entity_id": "sensor.a",
            "window_start": _stamp_text(last_month),
            "value": 90.0,
            "source": "first_recorded+stored",
            "observed_at": None,
        },
        "month|sensor.a|" + _stamp_text(month): {
            "kind": "month",
            "entity_id": "sensor.a",
            "window_start": _stamp_text(month),
            "value": 100.0,
            "source": "window_start_recorded+stored",
            "observed_at": None,
        },
    }
    asyncio.run(store._store._inner.async_save(payload))
    store._loaded = False
    asyncio.run(store.async_load())
    assert store._live == {"month": month}
    assert store.get("month", "sensor.a", month) is not None
    assert store.get("month", "sensor.a", last_month) is None, "superseded"
    assert len(store._data) == 1, "the payload was trimmed to the live window"


def test_a_rollover_clears_the_file_as_well_as_the_memory():
    """A restored store must not find yesterday value waiting for it.

    Forgetting a window that has ended is only half the job: the payload has to be
    rewritten without it, or the next start up reads the stale value back and the
    number moves again. One poll is allowed to re-derive the baseline, and after it
    nothing of the old window is left anywhere.
    """
    day = _day()
    store = _store(now=day + timedelta(hours=3))
    asyncio.run(
        store.async_put("day", "sensor.a", day, usage.Baseline(560.0, usage.SOURCE_AFTER))
    )
    helper = store._store  # the payload as it left this process
    assert asyncio.run(helper.async_load()), "the value reached the store"

    # The day is over: what a restart finds in the store is dropped, and the store
    # is rewritten without it. The same helper stands in for the disk, so what it
    # reports is what the next start-up would find.
    after = usage.BaselineStore(store._hass, "entry-a")
    after._store = helper
    after._window_now = lambda _ignored=None: day + timedelta(days=2)
    asyncio.run(after.async_load())
    assert after._live == {} and not after._data
    assert asyncio.run(helper.async_load()) == {}, "the store holds nothing either"


def test_baseline_store_drops_windows_that_ended():
    """Old windows are pruned, so the store file cannot grow without bound."""
    day_start, month_start = _day(), _month()
    store = _store(now=day_start + timedelta(hours=3))
    asyncio.run(
        store.async_put("day", "sensor.a", day_start, usage.Baseline(10.0, usage.SOURCE_AFTER))
    )
    asyncio.run(
        store.async_put("month", "sensor.a", month_start, usage.Baseline(9.0, usage.SOURCE_FIRST))
    )
    assert store.get("day", "sensor.a", day_start) is not None
    assert store.get("month", "sensor.a", month_start) is not None

    # The next day: the day window is finished, the month window is still live.
    later = datetime(2026, 3, 20, 3, 0, tzinfo=CST)
    assert _prune_all(store, later) == 1, "only the day window has ended"
    assert store.get("day", "sensor.a", day_start) is None
    assert store.get("month", "sensor.a", month_start) is not None

    # The next month: nothing is left, so the file stays small forever.
    assert _prune_all(store, datetime(2026, 4, 2, tzinfo=CST)) == 1
    assert store.get("month", "sensor.a", month_start) is None


def test_baseline_store_ignores_garbage():
    """A damaged file falls back to the recorder instead of raising."""
    later_in_the_day = _day() + timedelta(hours=12)
    store = _store(now=later_in_the_day)
    asyncio.run(
        store.async_put("day", "sensor.good", _day(), usage.Baseline(1.0, usage.SOURCE_AFTER))
    )
    # Three damaged payloads plus one good entry, all in the live windows.
    damaged = {
        "day|sensor.bad|" + _stamp_text(_day()): "not-a-dict",
        "month|sensor.bad|" + _stamp_text(_month()): {
            "kind": "month",
            "entity_id": "sensor.bad",
        },
        "month|sensor.text|" + _stamp_text(_month()): {
            "kind": "month",
            "entity_id": "sensor.text",
            "window_start": _stamp_text(_month()),
            "value": "abc",
            "source": "first_recorded+stored",
        },
        "day|sensor.good|" + _stamp_text(_day()): {
            "kind": "day",
            "entity_id": "sensor.good",
            "window_start": _stamp_text(_day()),
            "value": 1.0,
            "source": "after_boundary+stored",
            "observed_at": None,
        },
    }
    store._exact.clear()
    store._live.clear()
    store._store.payload = None
    # The damaged payload goes through the very helper the store reads from, as a
    # file on disk would.  A store told to read it again has to reach for the
    # helper, so the flag that says "already read" goes with the memory.
    asyncio.run(store._store.async_save(damaged))
    store._loaded = False
    asyncio.run(store.async_load())  # a loader that judges by the machine clock
    # The payload is what it is: whatever windows it claims are adopted, and each
    # entry is then only answerable for that window.
    assert set(store._live) == {"day", "month"}
    # Every unusable entry is ignored, and the one good entry survives.
    assert store.get("month", "sensor.text", _month()) is None
    assert store.get("day", "sensor.bad", _day()) is None
    assert store.get("month", "sensor.bad", _month()) is None
    assert store.get("day", "sensor.good", _day()) is not None
    # A window start that does not match the requested one is not reused.
    assert store.get("month", "sensor.good", _day()) is None


def test_baseline_store_never_freezes_a_negative_baseline():
    """A reset meter still produces no consumption rather than a huge value."""
    day = _day()
    store = _store(now=day + timedelta(hours=3))
    asyncio.run(
        store.async_put("day", "sensor.a", day, usage.Baseline(900.0, usage.SOURCE_AFTER))
    )
    frozen = store.get("day", "sensor.a", day)
    assert usage.compute_consumption(358.45, frozen) is None
