"""Daily and monthly gas consumption derived from Home Assistant history.

The values are computed **only** from this integration's own cumulative usage
sensor as stored by the Home Assistant recorder.  The portal is never asked for
them.

Definitions (local time, exactly as requested):

* daily   - ``usage(now) - usage(today 00:00)``
* monthly - ``usage(now) - usage(1st of this month 00:00)``

Baseline selection, in order of preference:

1. the last recorded reading at or before the boundary.  A month window searches
   without a lower bound, because the newest reading before the 1st is the best
   available description of that boundary however old it is; a day window only
   accepts a recent one, see LOOKBACK.
2. the first reading shortly after the boundary (poll cadence gap),
3. the very first reading ever recorded for that sensor - this is what makes
   the value work when the integration was installed in the middle of the
   window, instead of staying unknown forever.

A 2) or 3) baseline is a *substitute*: it does not describe the boundary.  Such
a baseline is *frozen* for its whole window and, because Home Assistant purges
history older than its retention period (twelve days by default, in the small
hours of the morning), it is written to the store so that it survives a restart.
An exact baseline is only *remembered*, in memory: it states that a reading
really was taken at or before the boundary, which stays true once the recorder
has deleted the row.

Either way the store stands behind exactly one window of each kind, which is
what bounds the file: when the day rolls over the day baseline is dropped, and
when the month rolls over the month baseline is dropped.  A value can never be
carried across a boundary, so a window that was resolved with a substitute is
re-resolved from the history of the new window instead of inheriting a stale
number.  Both dispositions say so in their provenance (``+stored`` for a frozen
substitute, while a remembered exact reading keeps the provenance it was found
under, because it names the boundary the reading was really taken at).

Whatever baseline is chosen, the consumption itself is recomputed on every
poll, so an increasing cumulative reading always increases daily/monthly usage.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Mapping

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import USAGE_STORE_KEY

_LOGGER = logging.getLogger(__name__)

# How far before a *day* boundary the last reading is searched for.  Polls are
# usually 30 minutes apart; three days leaves room for a paused integration
# while staying an indexed range scan.  A month boundary is searched without a
# lower bound instead, see UNBOUNDED: the newest reading before the 1st is the
# best available description of the boundary no matter how old it is, and the
# ordering column is indexed, so the lookup stays a single indexed seek.
LOOKBACK = timedelta(days=3)

# Sentinel for a search without a lower bound.
UNBOUNDED: timedelta | None = None
# Default grace after the boundary, used when the caller does not know the
# polling interval.
LOOKAHEAD = timedelta(minutes=10)

INVALID_STATES = frozenset({"unknown", "unavailable", "none", ""})

# Provenance labels, exposed as entity attributes for troubleshooting.
SOURCE_BEFORE = "before_boundary"
SOURCE_AFTER = "after_boundary"
SOURCE_FIRST = "first_recorded"
# The window holds no usable boundary reading, so the oldest reading of the
# window itself stands in.  Better than the oldest reading of all, because it
# at least measures gas burned inside the window.
SOURCE_WINDOW_START = "window_start_recorded"
# Suffix marking a baseline that only stands in for its window, so a purge of the
# history cannot move it.
STORED_SUFFIX = "+stored"

USAGE_STORE_VERSION = 1


@dataclass(frozen=True, slots=True)
class UsageWindow:
    """One aggregation window: a local midnight boundary."""

    kind: str
    start: datetime


@dataclass(frozen=True, slots=True)
class Baseline:
    """A baseline reading and where it came from."""

    value: float
    source: str
    # When the baseline row was taken out of the recorder.  Only informative:
    # it lets a log or the entity attributes show how old the boundary reading is.
    observed_at: datetime | None = None

    @property
    def exact(self) -> bool:
        """Whether the reading was taken at (or before) the boundary."""
        return self.source.startswith(SOURCE_BEFORE)

    @property
    def substitute(self) -> bool:
        """Whether the baseline only stands in for the real boundary reading.

        Substitutes have to be frozen: they depend on which rows happen to be
        in the recorder right now, and Home Assistant keeps deleting the oldest
        ones.
        """
        return not self.exact

    @property
    def stored(self) -> bool:
        """Whether this baseline came from the frozen store."""
        return self.source.endswith(STORED_SUFFIX)

    def frozen(self) -> "Baseline":
        """This baseline as a frozen one: it stands in for its whole window."""
        if self.stored:
            return self
        return replace(self, source=self.source + STORED_SUFFIX)

def day_window(now: datetime) -> UsageWindow:
    """Window covering today, starting at local midnight."""
    return UsageWindow(
        kind="day",
        start=now.replace(hour=0, minute=0, second=0, microsecond=0),
    )


def month_window(now: datetime) -> UsageWindow:
    """Window covering the current month, starting on its 1st at midnight."""
    return UsageWindow(
        kind="month",
        start=now.replace(day=1, hour=0, minute=0, second=0, microsecond=0),
    )


def compute_consumption(current: Any, baseline: Any) -> float | None:
    """Difference between the current and the baseline reading.

    ``None`` is returned for missing data and for a negative difference
    (meter replacement / reset), so a reset never shows up as a huge negative
    consumption.
    """
    if isinstance(baseline, Baseline):
        baseline = baseline.value
    if current is None or baseline is None:
        return None
    try:
        delta = float(current) - float(baseline)
    except (TypeError, ValueError):
        return None
    if delta < 0:
        return None
    return _round(delta)


def _round(delta: float) -> float:
    """Normalise a difference between two meter readings.

    Readings carry four decimals but a real meter only moves by a tenth of a
    cubic metre at a time.  ``358.56 - 358.45`` is ``0.10999999999999944``,
    which a plain ``round(..., 3)`` happily returns as ``0.11`` while an
    equality check against ``0.11`` fails.  Deciding on hundredths first
    matches how a meter is read and keeps the reported state equal to what it
    is compared against.
    """
    return round(delta, 2)


def _window_expired(kind: Any, window_start: Any, now: datetime) -> bool:
    """Whether the window that started at ``window_start`` has ended.

    ``now`` must fall inside the window when the answer is False, so the rule
    is simply "does this start still describe the window we are in today":

    * a day window is the one that started at the most recent local midnight,
    * a month window is the one that started on the most recent local 1st.

    A start in the future cannot be the live window (the clock has not reached
    it), and neither can a start from a previous day or month.  Anything the
    store cannot interpret is treated as expired and dropped.

    Both instants are compared as instants, not as wall clock text: a baseline
    frozen before a shift of the machine time zone or a DST change still
    describes the window that has already been started, and dropping it would
    make the monthly value jump.
    """
    if not isinstance(window_start, datetime):
        return True
    if kind == "day":
        current = now.replace(hour=0, minute=0, second=0, microsecond=0)
    elif kind == "month":
        current = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    else:
        return True
    return _epoch(window_start) != _epoch(current)


def _to_float(value: Any) -> float | None:
    """Read a numeric value out of a recorded state or a raw string."""
    value = getattr(value, "state", value)
    if value is None:
        return None
    text = str(value).strip()
    if text.lower() in INVALID_STATES:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def recorder_available(hass: HomeAssistant) -> bool:
    """Whether the recorder component is loaded in this instance."""
    return "recorder" in hass.config.components


def select_baseline(
    rows: Iterable[Any],
    boundary: datetime,
    *,
    grace: timedelta = LOOKAHEAD,
) -> Baseline | None:
    """Pick a baseline out of recorded rows.

    Kept separate from the database code so the ordering rules are testable
    without a recorder.  ``rows`` may arrive in any order.
    """
    cutoff = _epoch(boundary)
    grace_end = _epoch(boundary + max(grace, LOOKAHEAD))
    before: tuple[float, float] | None = None
    after: tuple[float, float] | None = None
    first_in_window: tuple[float, float] | None = None
    first_ever: tuple[float, float] | None = None

    for row in rows:
        value = _to_float(getattr(row, "state", row))
        if value is None:
            continue
        stamp = _row_timestamp(row)
        if stamp is None:
            continue
        if first_ever is None or stamp < first_ever[0]:
            first_ever = (stamp, value)
        if stamp > cutoff and (first_in_window is None or stamp < first_in_window[0]):
            first_in_window = (stamp, value)
        if stamp <= cutoff:
            if before is None or stamp > before[0]:
                before = (stamp, value)
        elif stamp <= grace_end and (after is None or stamp < after[0]):
            after = (stamp, value)

    moment = _from_epoch
    if before is not None:
        return Baseline(before[1], SOURCE_BEFORE, moment(before[0]))
    if after is not None:
        return Baseline(after[1], SOURCE_AFTER, moment(after[0]))
    # Nothing usable at the boundary itself: prefer the first reading of the
    # window, because that at least measures consumption inside it, and only
    # fall back to the oldest row of all (an install that happened after the
    # boundary) so the value is never unknown once any history exists.
    if first_in_window is not None:
        return Baseline(
            first_in_window[1], SOURCE_WINDOW_START, moment(first_in_window[0])
        )
    if first_ever is not None:
        return Baseline(first_ever[1], SOURCE_FIRST, moment(first_ever[0]))
    return None


def _epoch(moment: datetime) -> float:
    """Epoch seconds of ``moment``, treating a naive value as UTC.

    Recorded timestamps are naive UTC.  Comparing them against a wall clock
    that is aware (or naive in some other zone) would shift the boundary by the
    zone offset, so all three queries convert through the same rule.
    """
    if moment.tzinfo is None:
        return moment.replace(tzinfo=timezone.utc).timestamp()
    return moment.timestamp()


def _as_local(moment: Any) -> datetime | None:
    """Return ``moment`` as a naive local datetime, the recorder convention.

    Recorded timestamps are stored naive UTC; test doubles may pass local or
    aware values, so both are accepted.
    """
    if isinstance(moment, datetime) and moment.tzinfo is not None:
        return dt_util.as_utc(moment).replace(tzinfo=None)
    return moment


def _local_zone() -> Any:
    """The instance time zone, falling back to the machine time zone."""
    getter = getattr(dt_util, "DEFAULT_TIME_ZONE", None)
    if getter is not None:
        return getter
    try:
        return dt_util.now().tzinfo
    except Exception:  # noqa: BLE001 - diagnostics only
        return None


def _from_epoch(stamp: Any) -> datetime | None:
    """Convert a recorded epoch timestamp into a local datetime, best effort.

    Only used for diagnostics (entity attributes and debug logs); a failure to
    interpret a timestamp must never stop a baseline from being used.
    """
    try:
        return datetime.fromtimestamp(float(stamp), tz=_local_zone())
    except (TypeError, ValueError, OverflowError, OSError):  # pragma: no cover
        return None


def _row_timestamp(row: Any) -> float | None:
    """Epoch seconds of a recorded row, comparable with ``_epoch``.

    The recorder holds its timestamps as naive UTC, and ``last_updated`` is that
    same instant as a naive datetime.  ``_epoch`` treats a naive value as UTC for
    exactly that reason, so the two are read the same way here.  Applying the
    machine offset instead would move every reading by hours in either direction:
    a boundary reading would silently fall out of the search window, and a purge
    would look like a jump.
    """
    for attribute in ("last_updated_ts", "last_changed_ts"):
        value = getattr(row, attribute, None)
        if isinstance(value, (int, float)):
            return float(value)
    # A naive datetime from the recorder is UTC by convention; an aware one is
    # whatever it says it is. Either way ``_epoch`` is the only reading of it.
    for attribute in ("last_updated", "last_changed"):
        moment = getattr(row, attribute, None)
        if isinstance(moment, datetime):
            return _epoch(moment)
    return None


async def async_read_baselines(
    hass: HomeAssistant,
    entity_ids: Iterable[str],
    start: datetime,
    *,
    grace: timedelta = LOOKAHEAD,
    lookback: timedelta | None = LOOKBACK,
) -> dict[str, Baseline]:
    """Return the baseline reading at ``start`` for each entity.

    Three queries per entity at most, all on indexed columns, executed in the
    recorder's executor so the event loop is never blocked:

    1. newest reading at or before the boundary (searched ``lookback`` back),
    2. oldest reading in ``[boundary, boundary + grace]``,
    3. oldest reading ever recorded, which covers an install that happened
       after the boundary.
    """
    wanted = [entity_id for entity_id in entity_ids if entity_id]
    if not wanted or not recorder_available(hass):
        return {}

    from homeassistant.components.recorder import db_schema, get_instance

    # The recorder keeps naive UTC, so the whole query works in epoch seconds
    # computed from naive UTC instants; that stays right whatever the test or
    # machine clock calls "now".
    cutoff = _epoch(start)
    lower_bound = (
        start - max(lookback, LOOKAHEAD) if lookback is not UNBOUNDED else None
    )
    in_range = (
        ()
        if lower_bound is None
        else (db_schema.States.last_updated_ts >= _epoch(lower_bound),)
    )
    latest = _epoch(start + max(grace, LOOKAHEAD))
    invalid = tuple(INVALID_STATES)

    def _read() -> dict[str, Baseline]:
        result: dict[str, Baseline] = {}
        instance = get_instance(hass)
        session = instance.get_session()
        try:
            usable = (
                db_schema.States.state.isnot(None),
                db_schema.States.state.notin_(invalid),
            )
            for entity_id in wanted:
                meta = (
                    session.query(db_schema.StatesMeta.metadata_id)
                    .filter(db_schema.StatesMeta.entity_id == entity_id)
                    .one_or_none()
                )
                if meta is None:
                    continue
                metadata_id = meta[0]

                def _one(*conditions, descending: bool = True):
                    query = session.query(
                        db_schema.States.state, db_schema.States.last_updated_ts
                    ).filter(
                        db_schema.States.metadata_id == metadata_id,
                        *conditions,
                    )
                    order = (
                        db_schema.States.last_updated_ts.desc()
                        if descending
                        else db_schema.States.last_updated_ts.asc()
                    )
                    return query.order_by(order).limit(1).one_or_none()

                baselines: list[Baseline] = []

                # 1. newest reading at or before the boundary
                row = _one(
                    db_schema.States.last_updated_ts <= cutoff,
                    *in_range,
                    *usable,
                )
                if row is not None and (value := _to_float(row[0])) is not None:
                    baselines.append(Baseline(value, SOURCE_BEFORE, _from_epoch(row[1])))

                # 2. oldest reading just after the boundary
                if not baselines:
                    row = _one(
                        db_schema.States.last_updated_ts > cutoff,
                        db_schema.States.last_updated_ts <= latest,
                        *usable,
                        descending=False,
                    )
                    if row is not None and (value := _to_float(row[0])) is not None:
                        baselines.append(
                            Baseline(value, SOURCE_AFTER, _from_epoch(row[1]))
                        )

                # 3. first reading of the window, else the oldest reading of all,
                #    which covers an integration installed part way through
                if not baselines:
                    row = _one(
                        db_schema.States.last_updated_ts > cutoff,
                        *usable,
                        descending=False,
                    )
                    if row is not None and (value := _to_float(row[0])) is not None:
                        baselines.append(
                            Baseline(value, SOURCE_WINDOW_START, _from_epoch(row[1]))
                        )
                if not baselines:
                    row = _one(*usable, descending=False)
                    if row is not None and (value := _to_float(row[0])) is not None:
                        baselines.append(
                            Baseline(value, SOURCE_FIRST, _from_epoch(row[1]))
                        )

                if baselines:
                    result[entity_id] = baselines[0]

            session.rollback()
            session.close()
        except Exception as err:  # noqa: BLE001 - history must never break polling
            _LOGGER.debug("Reading usage history failed: %s", err)
            try:
                session.rollback()
                session.close()
            except Exception:  # noqa: BLE001
                pass
            return {}
        return result

    try:
        return await get_instance(hass).async_add_executor_job(_read)
    except Exception as err:  # noqa: BLE001
        _LOGGER.debug("Recorder unavailable for usage history: %s", err)
        return {}


class BaselineStore:
    """Baselines frozen per window, so that trimming history cannot move them.

    The recorder deletes its oldest rows on a schedule (by default it keeps
    twelve days, and the purge runs in the small hours of the morning).  An
    exact baseline describes a reading taken at or before the boundary, so it
    stays correct even once that row is gone.  A substitute baseline - the first
    reading after the boundary, or the oldest row that existed when the window
    started - only describes the database as it looked at that moment.  Freezing
    it keeps ``monthly usage`` constant across the nightly purge instead of
    letting it jump every day around the purge time, which is the bug this class
    exists to prevent.

    Entries are dropped when their window rolls over, so a month baseline lives
    for one calendar month and a day baseline for one day.
    """

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        self._hass = hass
        self._entry_id = entry_id
        self._lock = asyncio.Lock()
        # The payload is a meter reading, so it is marked private and the helper
        # is told to grant no permissions beyond the ones the file already has.
        # Home Assistant calls ``os.fchmod`` for anything not private, and that
        # call does not exist on every platform this integration runs on.
        self._store = Store(
            hass,
            USAGE_STORE_VERSION,
            f"{USAGE_STORE_KEY}.{entry_id}",
            private=True,
        )
        self._data: dict[str, dict[str, Any]] = {}
        self._loaded = False
        # Set when a read fails, so the next refresh tries again rather than
        # treating an unreadable store as an empty one for the rest of the run.
        self._failed_to_read = False
        # Exact baselines are correct by definition - the reading really was
        # taken at or before the boundary - so they are looked up once per window
        # and kept in memory only.
        self._exact: dict[str, Baseline] = {}
        # The window of each kind the store currently stands behind.  An entry
        # outside of it is stale, which is what keeps a day baseline from being
        # used to describe today after the clock or the file has moved on.
        self._live: dict[str, datetime] = {}
        # The instant the store is judged by.  A test that works with fixed dates
        # has to say what "now" means, or the machine clock would treat every
        # entry as ancient and drop it.
        self._window_now = dt_util.now

    @staticmethod
    def _key(kind: str, entity_id: str, window_start: datetime) -> str:
        return f"{kind}|{entity_id}|{_stamp(window_start)}"

    async def async_load(self) -> None:
        """Read the stored baselines once (survives restarts and reloads)."""
        if self._loaded:
            return
        async with self._lock:
            if self._loaded:
                return
            try:
                saved = await self._store.async_load()
            except Exception as err:  # noqa: BLE001 - fall back to the recorder
                # Say so, and keep the flag down: an unreadable store is not a
                # read one, so a later refresh gets another chance at it instead
                # of being told, once and for all, that nothing was stored.
                _LOGGER.warning("Usage baseline store unreadable: %s", err)
                saved = None
                self._failed_to_read = True
            # Only usable rows are kept, so a damaged file degrades to a fresh
            # lookup instead of yielding half a baseline later on.
            self._data = (
                {
                    key: value
                    for key, value in saved.items()
                    if isinstance(value, dict)
                }
                if isinstance(saved, dict)
                else {}
            )
            self._loaded = not getattr(self, "_failed_to_read", False)
            self._failed_to_read = False
            # A baseline belongs to the window it was taken for and to nothing
            # else, so the payload itself decides what the store stands behind: the
            # newest window of each kind is adopted and the rows of older ones -
            # which an interrupted rollover could have left behind - are dropped, so
            # one file cannot describe two days.
            self._live = _claimed_windows(self._data)
            for kind, start in self._live.items():
                self._forget_older(kind, start)
            # An entry whose window the clock has passed cannot describe the one we
            # are in either.  Pruning is a side effect of loading, and a file it
            # could not rewrite still leaves the store without those entries.
            try:
                if self.forget_expired_windows():
                    await self.async_flush()
            except Exception as err:  # noqa: BLE001 - keep what was loaded
                _LOGGER.debug("Usage baseline prune failed: %s", err)

    def live_window(self, kind: str) -> datetime | None:
        """The window of this kind the store currently stands behind, if any.

        Exactly one window per kind can be described at a time: a value from the
        day before says nothing about today, so it is dropped as soon as a new day
        begins, and the same holds for the 1st of a month.
        """
        return self._live.get(kind)

    def get(
        self, kind: str, entity_id: str, window_start: datetime
    ) -> Baseline | None:
        """Return the known baseline of one meter and window, if any.

        An entry only answers for the window it was taken for: a value from the day
        before says nothing about today, and one the store has since superseded for
        that same window is not the baseline either.  Nothing is quietly dropped
        here - a window that has ended is noticed by the coordinator, which drops
        it and looks again - so the answer is a plain read of what is held.
        """
        live = self.live_window(kind)
        if live is not None and _epoch(live) != _epoch(window_start):
            return None
        exact = self._exact.get(self._key(kind, entity_id, window_start))
        if exact is not None:
            return exact
        raw = self._data.get(self._key(kind, entity_id, window_start))
        if not isinstance(raw, dict):
            return None
        value = _to_float(raw.get("value"))
        source = raw.get("source")
        stored_start = _parse_stamp(raw.get("window_start"))
        if (
            value is None
            or not isinstance(source, str)
            or stored_start is None
            or stored_start != window_start
        ):
            return None
        return Baseline(value, source, _parse_stamp(raw.get("observed_at")))
    def _record(self, kind: str, entity_id: str, window_start: datetime,
                baseline: Baseline) -> None:
        """Write one baseline row into the payload the store keeps.

        The row carries the frozen provenance, so what comes back from the file
        reads the same as the value the caller was given.
        """
        # One window has one baseline: a value remembered from an earlier lookup
        # of this very window goes, or it would be served instead of this one.
        self._exact.pop(self._key(kind, entity_id, window_start), None)
        stored = baseline.frozen()
        self._data[self._key(kind, entity_id, window_start)] = {
            "kind": kind,
            "entity_id": entity_id,
            "window_start": _stamp(window_start),
            "value": stored.value,
            "source": stored.source,
            "observed_at": (
                _stamp(stored.observed_at) if stored.observed_at is not None else None
            ),
        }

    def _payload(self) -> dict[str, Any]:
        """A plain copy of the rows, as they would be written to disk.

        The helper must not end up sharing the live dictionary: it hands what it is
        given to an executor thread, and a later change here would otherwise show up
        in a write already in flight.
        """
        return {key: dict(row) for key, row in self._data.items()}

    async def async_put(
        self, kind: str, entity_id: str, window_start: datetime, baseline: Baseline
    ) -> Baseline:
        """Stand by ``baseline`` for this whole window, on disk.

        Used for a substitute baseline: it only describes the history database as it
        looked right now, and Home Assistant keeps deleting its oldest rows.
        Returns the frozen baseline, whose provenance carries ``STORED_SUFFIX`` so
        the UI can tell it from a freshly looked-up one.

        Every meter shares the one payload, so the rows of the other meters have to
        survive the write. They cannot be read back out of ``self._data`` at this
        point either: that is what this call is about to rewrite. The rows already
        belonging to this window are the ones kept, and the new one joins them.
        """
        await self.async_load()
        async with self._lock:
            # Nothing is judged by the instant it happens, so this write cannot
            # fail because the clock disagrees with the caller: the value is
            # adopted for the window named, the payload is trimmed to it, and that
            # is also what keeps the file bounded.
            self._live.pop(kind, None)
            current = self._payload()
            kept = {
                key: row
                for key, row in current.items()
                if not key.startswith(f"{kind}|")
                or _parse_stamp(key.split("|", 2)[2]) == window_start
            }
            self._data = kept
            self._record(kind, entity_id, window_start, baseline)
            self._adopt(kind, window_start)
            await self._store.async_save(self._payload())
            return self.get(kind, entity_id, window_start) or baseline.frozen()
    def remember_exact(
        self, kind: str, entity_id: str, window_start: datetime, baseline: Baseline
    ) -> Baseline:
        """Stand by an exact ``baseline`` for this whole window, in memory only.

        An exact baseline describes a reading taken at or before the boundary, so it
        stays correct whatever the recorder does with that row, and there is no
        reason to write it out.  It still has to be findable, so it goes into the
        index of live windows, and a window whose exact baseline is known is never
        written to disk at all.
        """
        # A remembered reading keeps the provenance it was found under: it names
        # the boundary it was taken at, which is what the attribute is for.  It is
        # held in memory only - the file would buy nothing, since the fact it
        # records cannot be undone by a purge - and it supersedes whatever weaker
        # value the payload still carries for the same window.
        key = self._key(kind, entity_id, window_start)
        self._exact[key] = baseline
        self._data.pop(key, None)
        self._live[kind] = window_start
        self._forget_older(kind, window_start)
        return baseline

    def _adopt(self, kind: str, window_start: datetime) -> None:
        """Stand behind ``kind``'s window and forget anything older."""
        self._live[kind] = window_start
        self._forget_older(kind, window_start)

    async def async_flush(self) -> None:
        """Write the current payload out, ignoring a device that refuses it.

        Called after a rollover has been noticed: losing the write only means the
        same pruning happens again on the next load, so an unwritable config
        directory must not spoil a refresh.
        """
        try:
            await self._store.async_save(self._payload())
        except Exception as err:  # noqa: BLE001
            _LOGGER.info("Usage baseline store save failed: %s", err)

    def forget_expired_windows(self, now: datetime | None = None) -> int:
        """Forget every entry whose window the clock has already passed.

        Called after loading a file and by the coordinator at the start of a
        refresh: an entry is only ever consulted for its own window, so a day-old
        baseline is worthless once a new day has begun, and keeping it would bill
        yesterday's gas as today's.  A window has exactly one baseline, so whatever
        is left of a kind whose live window is gone goes with it.
        """
        now = now or self._window_now()
        # Only a window with a value behind it is a window at all, so the claim is
        # re-read from the entries rather than remembered: the key is the only
        # place a row records its window, and neither a remembered reading nor a
        # half-written file may name a window the store has no value for.
        live = {
            kind: start
            for kind, start in _claimed_windows({**self._data, **self._exact}).items()
            if not _window_expired(kind, start, now)
        }
        removed = _prune(self._data, self._exact, now, live)
        self._live = live
        for kind in ("day", "month"):
            current = live.get(kind)
            if current is None:
                removed += self._forget_kind(kind)
                continue
            for mapping in (self._data, self._exact):
                for key in [
                    k
                    for k in mapping
                    if k.startswith(f"{kind}|")
                    and _parse_stamp(k.split("|", 2)[2]) != current
                ]:
                    mapping.pop(key, None)
                    removed += 1
        return removed

    def _forget_kind(self, kind: str) -> int:
        """Drop every entry of one kind, whichever half of the store holds it."""
        removed = 0
        for mapping in (self._data, self._exact):
            for key in [k for k in mapping if k.startswith(f"{kind}|")]:
                mapping.pop(key, None)
                removed += 1
        return removed

    def _forget_older(self, kind: str, window_start: datetime) -> int:
        """Forget the entries of one kind that describe an earlier window."""
        removed = 0
        for mapping in (self._data, self._exact):
            for key in list(mapping):
                if not key.startswith(f"{kind}|"):
                    continue
                start = _parse_stamp(key.split("|", 2)[2])
                if start is None or _epoch(start) < _epoch(window_start):
                    mapping.pop(key, None)
                    removed += 1
        return removed


def _claimed_windows(data: Mapping[str, Any]) -> dict[str, datetime]:
    """The newest window of each kind a payload claims to describe.

    The key is the only place a stored row records its window, so the index of
    live windows is rebuilt from the keys rather than trusted from the payload:
    a half-written file cannot make the store claim a window it has no value for.
    """
    claimed: dict[str, datetime] = {}
    for key in data:
        if not isinstance(key, str):
            continue
        parts = key.split("|", 2)
        if len(parts) != 3:
            continue
        kind, start = parts[0], _parse_stamp(parts[2])
        if kind not in ("day", "month") or start is None:
            continue
        current = claimed.get(kind)
        if current is None or _epoch(start) > _epoch(current):
            claimed[kind] = start
    return claimed


def _prune(
    data: dict[str, Any],
    exact: dict[str, Any],
    now: datetime,
    live: dict[str, datetime] | None = None,
) -> int:
    """Drop the entries of ``data``/``exact`` that no longer apply.

    Only the live window of each kind is kept - ``live`` says which one, and it
    defaults to the window ``now`` falls inside.  A day baseline therefore lives
    until the next local midnight and a month baseline until the next local 1st,
    which is what bounds the store file.  Anything unparseable, and anything
    whose window can no longer be the one being described, is dropped as well.
    """
    live = live or {"day": day_window(now).start, "month": month_window(now).start}
    removed = 0
    for key in list(data) + [k for k in exact if k not in data]:
        raw = data.get(key)
        kind = key.split("|", 1)[0] if isinstance(key, str) else None
        stored_start = _parse_stamp(key.split("|", 2)[2]) if isinstance(key, str) else None
        if _entry_is_stale(kind, stored_start, now, live):
            data.pop(key, None)
            exact.pop(key, None)
            removed += 1
    return removed


def _entry_is_stale(
    kind: Any,
    window_start: Any,
    now: datetime,
    live: dict[str, datetime],
) -> bool:
    """Whether a stored or remembered baseline no longer describes a live window.

    Something written by an older version, or restored from a file that is only
    partly understood, has to go rather than be trusted.  The same holds for a
    window that has been overtaken: an entry cannot stand for a window it was
    never taken from.
    """
    if not isinstance(kind, str) or kind not in ("day", "month"):
        return True
    if not isinstance(window_start, datetime):
        return True
    if _window_expired(kind, window_start, now):
        return True
    return _epoch(window_start) != _epoch(live[kind])


async def async_resolve_baselines(
    hass: HomeAssistant,
    store: BaselineStore,
    windows: Iterable[UsageWindow],
    entity_ids: Iterable[str],
    *,
    grace: timedelta = LOOKAHEAD,
) -> dict[tuple[str, str], Baseline]:
    """Return the baseline of every (window, meter) pair.

    Frozen values are reused as they are.  A window without one is looked up
    once; an exact answer is simply kept for the current window, while a
    substitute is frozen so the nightly purge of the history database cannot
    move it later on.
    """
    now = dt_util.now()
    await store.async_load()
    result: dict[tuple[str, str], Baseline] = {}

    for window in windows:
        entities = [e for e in entity_ids if e]
        missing = []
        for entity_id in entities:
            known = store.get(window.kind, entity_id, window.start)
            if known is None:
                missing.append(entity_id)
                continue
            # Already standing behind this window: a frozen substitute, which asking
            # again would only let the recorder move, or a remembered exact reading,
            # which cannot drift at all.
            result[(window.kind, entity_id)] = known
        if not missing:
            continue
        # A day window may only use a recent boundary reading; a month window takes
        # the newest reading before the 1st whenever one exists.
        lookback = UNBOUNDED if window.kind == "month" else LOOKBACK
        found = await async_read_baselines(
            hass, missing, window.start, grace=grace, lookback=lookback
        )
        for entity_id, baseline in found.items():
            if not baseline.substitute:
                # A reading taken at or before the boundary describes the window
                # whatever the recorder then does with the row, so it is remembered
                # and never written out.
                result[(window.kind, entity_id)] = store.remember_exact(
                    window.kind, entity_id, window.start, baseline
                )
                continue
            try:
                baseline = await store.async_put(
                    window.kind, entity_id, window.start, baseline
                )
            except Exception as err:  # noqa: BLE001 - memory still serves the window
                _LOGGER.debug("Usage baseline could not be frozen: %s", err)
                baseline = baseline.frozen()
            result[(window.kind, entity_id)] = baseline
    del now
    return result


def _stamp(value: datetime) -> str:
    """Serialise a window start so ``_parse_stamp`` can restore it exactly."""
    return value.isoformat(sep=" ")


def _parse_stamp(text: Any) -> datetime | None:
    """Restore a window start written by ``_stamp``."""
    if not isinstance(text, str):
        return None
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None
