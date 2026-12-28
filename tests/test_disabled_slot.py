"""A disabled slot must never influence the device, even while its time window is running."""
from datetime import datetime, timedelta

import pytest
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.homie_scheduler.scheduler import SchedulerCoordinator

ENTITY = "switch.boiler"
TZ = "Asia/Nicosia"


def _slot(time: str, duration: int, enabled: bool) -> dict:
    return {
        "id": time,
        "entity_id": ENTITY,
        "enabled": enabled,
        "time": time,
        "duration": duration,
        "weekdays": [0, 1, 2, 3, 4, 5, 6],
        "service_start": {"name": "switch.turn_on", "value": {"entity_id": ENTITY}},
        "service_end": {"name": "switch.turn_off", "value": {"entity_id": ENTITY}},
    }


@pytest.fixture(name="mock_bluetooth_adapters")
def _no_bluetooth():
    """Not needed here; the stock fixture depends on the exact habluetooth version."""


@pytest.fixture
async def run(hass, freezer):
    """Start a coordinator at 07:30 and return a function that moves the clock."""
    await hass.config.async_set_time_zone(TZ)
    zone = dt_util.get_time_zone(TZ)
    freezer.move_to(datetime(2026, 12, 28, 7, 30, tzinfo=zone))

    async def _on(call):
        hass.states.async_set(ENTITY, "on")

    async def _off(call):
        hass.states.async_set(ENTITY, "off")

    hass.services.async_register("switch", "turn_on", _on)
    hass.services.async_register("switch", "turn_off", _off)
    hass.states.async_set(ENTITY, "off")
    coordinators = []

    async def _start(items):
        entry = MockConfigEntry(
            domain="homie_scheduler",
            version=3,
            options={
                "enabled": True,
                "items": items,
                "entity_max_runtime": {ENTITY: 60},
            },
        )
        entry.add_to_hass(hass)
        coordinator = SchedulerCoordinator(hass, entry)
        coordinators.append(coordinator)
        await coordinator.async_start()
        await hass.async_block_till_done()

        async def _to(hour, minute, second=1):
            target = datetime(2026, 12, 28, hour, minute, second, tzinfo=zone)
            while dt_util.now() < target:
                freezer.move_to(min(target, dt_util.now() + timedelta(seconds=20)))
                async_fire_time_changed(hass, dt_util.utcnow())
                await hass.async_block_till_done()
            return hass.states.get(ENTITY).state

        return _to

    yield _start
    for coordinator in coordinators:
        await coordinator.async_stop()


async def test_slot_ends_on_time_when_disabled_slot_starts_at_its_end(run):
    to = await run([_slot("07:45", 15, True), _slot("08:00", 30, False)])
    assert await to(7, 46) == "on"
    assert await to(8, 1) == "off"
    assert await to(8, 40) == "off"


async def test_manual_turn_off_is_kept_during_disabled_slot(hass, run):
    to = await run([_slot("07:00", 15, True), _slot("08:00", 30, False)])
    assert await to(8, 13) == "off"
    hass.states.async_set(ENTITY, "on")
    await hass.async_block_till_done()
    hass.states.async_set(ENTITY, "off")
    await hass.async_block_till_done()
    assert await to(8, 14) == "off"


async def test_disabled_slot_does_not_start(run):
    to = await run([_slot("08:00", 30, False)])
    assert await to(8, 5) == "off"


async def test_enabled_adjacent_slot_still_extends_run(run):
    to = await run([_slot("07:45", 15, True), _slot("08:00", 30, True)])
    assert await to(8, 1) == "on"
    assert await to(8, 31) == "off"
