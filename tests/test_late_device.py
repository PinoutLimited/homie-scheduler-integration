"""Devices that show up late or miss a command: Zigbee relays after a restart or a lost connection."""
from datetime import datetime, timedelta

import pytest
from conftest import BOILER, make_slot
from homeassistant.exceptions import ServiceValidationError
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import async_fire_time_changed

SLOT = make_slot("08:00", 30)


async def test_slot_runs_when_the_device_is_back_just_after_the_start(sim):
    await sim.start([SLOT])
    await sim.run_to(7, 59)
    await sim.set_state("unavailable")
    await sim.run_to(8, 0, 30)
    await sim.set_state("off")
    await sim.run_to(8, 1)
    assert sim.state() == "on"
    await sim.run_to(8, 31)
    assert sim.state() == "off"


async def test_slot_goes_on_after_a_restart_with_a_late_device(sim):
    sim.freezer.move_to(sim.at(8, 10))
    sim.hass.states.async_remove(BOILER)
    await sim.start([SLOT])
    await sim.run_to(8, 11)
    await sim.set_state("off")
    await sim.run_to(8, 12)
    assert sim.state() == "on"


async def test_slot_without_duration_is_not_started_late(sim):
    sim.freezer.move_to(sim.at(8, 10))
    sim.hass.states.async_remove(BOILER)
    await sim.start([make_slot("08:00")])
    await sim.run_to(8, 11)
    await sim.set_state("off")
    await sim.run_to(8, 12)
    assert sim.state() == "off"


@pytest.mark.parametrize("before", [None, "unavailable"])
async def test_device_left_on_is_switched_off_when_it_appears_after_a_restart(sim, before):
    sim.freezer.move_to(sim.at(9, 0))
    if before:
        await sim.set_state(before)
    else:
        sim.hass.states.async_remove(BOILER)
    await sim.start([SLOT], {BOILER: 60})
    await sim.run_to(9, 1)
    await sim.set_state("on")
    await sim.run_to(9, 2)
    assert sim.state() == "off"


async def test_switching_on_by_hand_works_after_a_slot_whose_turn_on_was_lost(sim):
    async def _lost(call):
        """The device keeps reporting off."""

    sim.hass.services.async_register("switch", "turn_on", _lost)
    await sim.start([SLOT])
    await sim.run_to(9, 0)
    assert sim.state() == "off"
    await sim.set_state("on")
    await sim.run_to(9, 5)
    assert sim.state() == "on"


async def test_slot_runs_on_the_morning_the_clock_changes(sim):
    await sim.hass.config.async_set_time_zone("Asia/Nicosia")
    evening = datetime(2027, 3, 27, 19, 0, tzinfo=dt_util.get_default_time_zone())
    sim.freezer.move_to(evening)
    await sim.start([make_slot("06:00", 30)])
    now, morning = dt_util.as_utc(evening), dt_util.as_utc(evening.replace(day=28, hour=6, second=5))
    while now < morning:
        now = min(morning, now + timedelta(minutes=1))
        sim.freezer.move_to(now)
        async_fire_time_changed(sim.hass, now)
        await sim.hass.async_block_till_done()
    assert sim.state() == "on"


async def test_a_button_that_cannot_be_registered_is_an_error(sim):
    await sim.start([SLOT])
    with pytest.raises(ServiceValidationError):
        await sim.hass.services.async_call(
            "homie_scheduler",
            "set_active_button",
            {"entry_id": "gone", "entity_id": BOILER, "button_id": "b", "timer_end": 1, "duration": 30},
            blocking=True,
        )


async def test_button_registered_before_the_device_reports_on(sim):
    """The card registers the end first and switches on after that."""
    await sim.start([SLOT], {BOILER: 60})
    await sim.run_to(9, 0)
    await sim.register_button(20)
    await sim.run_to(9, 0, 8)
    await sim.set_state("on")
    await sim.run_to(9, 19)
    assert sim.state() == "on"
    await sim.run_to(9, 21)
    assert sim.state() == "off"
