"""The RUN FOR button switches the device off when its time is up."""
from conftest import BOILER, make_slot


def _button(sim, hour, minute):
    end_ms = int(sim.at(hour, minute).timestamp() * 1000)
    return {BOILER: {"button_id": "b", "timer_end": end_ms, "duration": 20}}


async def test_button_timer_survives_lost_connection(sim):
    await sim.start()
    await sim.press_button(20)
    await sim.run_to(7, 40)
    await sim.set_state("unavailable")
    await sim.set_state("on")
    await sim.run_to(7, 49)
    assert sim.state() == "on"
    await sim.run_to(7, 51)
    assert sim.state() == "off"


async def test_button_that_ended_while_unavailable_applies_on_return(sim):
    await sim.start()
    await sim.press_button(20)
    await sim.run_to(7, 40)
    await sim.set_state("unavailable")
    await sim.run_to(8, 30)
    await sim.set_state("on")
    await sim.run_to(8, 31)
    assert sim.state() == "off"


async def test_button_that_ended_during_downtime_applies_on_start(sim):
    sim.hass.states.async_set(BOILER, "on")
    await sim.start(active_buttons=_button(sim, 7, 20))
    assert sim.state() == "off"
    assert sim.entry.options["active_buttons"] == {}


async def test_button_that_ended_during_downtime_waits_for_late_device(sim):
    sim.hass.states.async_remove(BOILER)
    await sim.start(active_buttons=_button(sim, 7, 20))
    await sim.run_to(7, 32)
    await sim.set_state("on")
    await sim.run_to(7, 33)
    assert sim.state() == "off"


async def test_button_that_ended_during_downtime_does_not_cut_running_slot(sim):
    sim.hass.states.async_set(BOILER, "on")
    await sim.start([make_slot("07:25", 30)], active_buttons=_button(sim, 7, 20))
    await sim.run_to(7, 54)
    assert sim.state() == "on"
    await sim.run_to(7, 56)
    assert sim.state() == "off"


async def test_switching_off_by_hand_cancels_button(sim):
    await sim.start()
    await sim.press_button(20)
    await sim.run_to(7, 40)
    await sim.set_state("off")
    await sim.set_state("on")
    await sim.run_to(8, 0)
    assert sim.state() == "on"
