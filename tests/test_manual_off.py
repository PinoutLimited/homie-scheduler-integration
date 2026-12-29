"""Switching a device off by hand while its slot is running."""
import pytest
from conftest import BOILER, make_slot
from pytest_homeassistant.common import async_fire_time_changed


async def _switch_off(sim):
    await sim.hass.services.async_call("switch", "turn_off", {"entity_id": BOILER}, blocking=True)
    await sim.hass.async_block_till_done()


@pytest.mark.parametrize("second", [11, 59])
async def test_stays_off_when_switched_off_right_after_the_start(sim, second):
    await sim.start([make_slot("08:00", 30)])
    await sim.run_to(8, 0, second)
    assert sim.state() == "on"
    await _switch_off(sim)
    assert sim.state() == "off"
    await sim.run_to(8, 35)
    assert sim.count("turn_on") == 1


async def test_stays_off_when_switched_off_later_in_the_slot(sim):
    await sim.start([make_slot("08:00", 30)])
    await sim.run_to(8, 10)
    await _switch_off(sim)
    await sim.run_to(8, 35)
    assert sim.count("turn_on") == 1


async def test_the_next_slot_still_starts(sim):
    await sim.start([make_slot("08:00", 30), make_slot("08:10", 10)])
    await sim.run_to(8, 0, 11)
    await _switch_off(sim)
    await sim.run_to(8, 9)
    assert sim.state() == "off"
    await sim.run_to(8, 11)
    assert sim.state() == "on"


async def test_the_same_slot_starts_the_next_day(sim):
    await sim.start([make_slot("08:00", 30)])
    await sim.run_to(8, 0, 11)
    await _switch_off(sim)
    await sim.run_to(8, 35)
    sim.freezer.move_to(sim.at(8, 0, 1).replace(day=29))
    async_fire_time_changed(sim.hass, sim.at(8, 0, 1).replace(day=29))
    await sim.hass.async_block_till_done()
    assert sim.state() == "on"
