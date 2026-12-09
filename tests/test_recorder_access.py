"""How a test may write to the recorder database.

The recorder runs in its own thread and commits its own session from a queue
watcher that the test framework does not start.  These tests pin down the
session discipline the seeded-history helpers rely on: a session can be borrowed,
written, committed and closed, and the recorder is left able to continue.
"""

from __future__ import annotations

import pytest

from homeassistant.components.recorder import get_instance


@pytest.fixture(autouse=True)
def _recorder_first(recorder_mock, enable_custom_integrations):
    """The recorder must start before hass, as the test plugin requires."""
    yield


async def test_recorder_session_can_be_borrowed_and_returned(hass, recorder_mock):
    """Borrow, write, commit and hand back: the pattern the usage tests use."""
    from homeassistant.components.recorder import db_schema

    def _write() -> int:
        session = recorder_mock.get_session()
        try:
            before = session.query(db_schema.StatesMeta).count()
            session.add(db_schema.StatesMeta(entity_id="sensor.probe_only"))
            session.commit()
            return session.query(db_schema.StatesMeta).count() - before
        finally:
            session.close()

    assert await get_instance(hass).async_add_executor_job(_write) == 1

    # A second borrow sees the row: the session is reusable after being handed back.
    def _count() -> int:
        session = recorder_mock.get_session()
        try:
            return (
                session.query(db_schema.StatesMeta)
                .filter(db_schema.StatesMeta.entity_id == "sensor.probe_only")
                .count()
            )
        finally:
            session.close()

    assert await get_instance(hass).async_add_executor_job(_count) == 1
