"""The "Run for" button together with slots, restarts, wrong browser clocks and slow relays."""
import pytest
from conftest import BOILER, make_slot

LATER = make_slot("23:00", 30)


async def _runs_until(sim, hour, minute):
    """The device is on one minute before the given time and off one minute after it."""
    await sim.run_to(*divmod(hour * 60 + minute - 1, 60))
    assert sim.state() == "on"
    await sim.run_to(hour, minute + 1)
    assert sim.state() == "off"


def _button(sim, hour, minute):
    end_ms = int(sim.at(hour, minute).timestamp() * 1000)
    return {BOILER: {"button_id": "b", "timer_end": end_ms, "duration": 20}}


# Right after a slot


async def test_button_pressed_right_after_a_slot_runs_its_full_time(sim):
    await sim.start([make_slot("07:45", 15)])
    await sim.run_to(8, 5)
    await sim.press_button(20)
    await _runs_until(sim, 8, 25)


async def test_device_left_on_by_a_slot_is_still_turned_off(sim):
    sim.hass.states.async_set(BOILER, "unavailable")
    await sim.start([make_slot("07:00", 28)])
    await sim.run_to(7, 32)
    await sim.set_state("on")
    await sim.run_to(7, 33)
    assert sim.state() == "off"


# Wrong browser clock


@pytest.mark.parametrize("clock_error", [-600, -30, 30, 600])
async def test_wrong_browser_clock_does_not_change_the_run(sim, clock_error):
    await sim.start([LATER])
    await sim.press_button(20, clock_error=clock_error)
    assert sim.buttons[BOILER]["timer_end"] == int(sim.at(7, 50).timestamp() * 1000)
    await _runs_until(sim, 7, 50)


async def test_card_with_a_fast_clock_does_not_cancel_a_running_button(sim):
    await sim.start([LATER])
    await sim.press_button(20)
    await sim.run_to(7, 40)
    await sim.clear_button()
    await _runs_until(sim, 7, 50)
    assert sim.buttons == {}


# Relay that reports late


async def test_late_report_after_switching_buttons_keeps_the_new_button(sim):
    await sim.start([LATER])
    await sim.set_state("on")
    await sim.register_button(20)
    await sim.set_state("off")
    await sim.clear_button()
    await sim.set_state("on")
    await _runs_until(sim, 7, 50)


async def test_update_before_the_relay_reports_on_keeps_the_button(sim):
    await sim.start([LATER])
    await sim.register_button(20)
    sim.hass.states.async_set(BOILER, "off", {"linkquality": 80})
    await sim.hass.async_block_till_done()
    await sim.set_state("on")
    await _runs_until(sim, 7, 50)


async def test_switching_off_soon_after_the_press_cancels_the_button(sim):
    await sim.start([LATER])
    await sim.press_button(20)
    await sim.run_to(7, 30, 5)
    await sim.clear_button()
    await sim.set_state("off")
    await sim.run_to(7, 31)
    assert sim.buttons == {}
    await sim.set_state("on")
    await sim.run_to(8, 0)
    assert sim.state() == "on"


async def test_press_replaces_a_turn_off_that_was_never_confirmed(sim):
    await sim.start([make_slot("07:20", 40)])
    await sim.set_state("on")
    sim.ignore_off = True
    await sim.run_to(8, 0, 5)
    assert sim.state() == "on"
    sim.ignore_off = False
    await sim.press_button(20)
    await _runs_until(sim, 8, 20)


# Button and slot overlap: the device runs until the later end


async def test_slot_ending_during_a_button_run_does_not_cut_it(sim):
    await sim.start([make_slot("07:45", 15)])
    await sim.run_to(7, 40)
    await sim.press_button(60)
    await sim.run_to(7, 50)
    assert sim.turn_off_times[BOILER] == int(sim.at(8, 40, 1).timestamp() * 1000)
    await _runs_until(sim, 8, 40)


async def test_button_ending_inside_a_slot_does_not_cut_the_slot(sim):
    await sim.start([make_slot("07:45", 60)])
    await sim.run_to(7, 40)
    await sim.press_button(20)
    await sim.run_to(8, 5)
    assert sim.state() == "on"
    assert sim.buttons == {}
    assert sim.turn_off_times[BOILER] == int(sim.at(8, 45).timestamp() * 1000)
    await _runs_until(sim, 8, 45)


async def test_button_pressed_inside_a_slot_does_not_cut_the_slot(sim):
    await sim.start([make_slot("07:20", 60)])
    await sim.run_to(7, 40)
    await sim.set_state("off")
    await sim.press_button(20)
    await _runs_until(sim, 8, 20)


async def test_button_ends_normally_when_the_slot_is_disabled_meanwhile(sim):
    await sim.start([make_slot("07:45", 60)])
    await sim.run_to(7, 40)
    await sim.press_button(20)
    await sim.run_to(7, 50)
    await sim.call("set_enabled", enabled=False)
    await _runs_until(sim, 8, 0)


async def test_limit_ends_a_button_run_that_outlasts_a_slot(sim):
    await sim.start([make_slot("07:45", 15)], {BOILER: 30})
    await sim.run_to(7, 40)
    await sim.press_button(60)
    await _runs_until(sim, 8, 10)


# A slot without duration only starts the device


async def test_button_ends_inside_a_slot_without_duration(sim):
    await sim.start([make_slot("07:20")])
    await sim.press_button(20)
    await _runs_until(sim, 7, 50)
    await sim.run_to(8, 30)
    assert sim.state() == "off"


async def test_limit_is_not_undone_by_a_slot_without_duration(sim):
    await sim.start([make_slot("07:40")], {BOILER: 30})
    await _runs_until(sim, 8, 10)
    await sim.run_to(9, 0)
    assert sim.state() == "off"


async def test_next_slot_starts_after_a_turn_off_in_a_slot_without_duration(sim):
    await sim.start([make_slot("07:40"), make_slot("08:30", 10)])
    await sim.run_to(8, 0)
    await sim.set_state("off")
    await sim.run_to(8, 29)
    assert sim.state() == "off"
    await sim.run_to(8, 31)
    assert sim.state() == "on"


# Restart


async def test_restart_does_not_end_a_running_button(sim):
    sim.hass.states.async_set(BOILER, "on")
    await sim.start([LATER], active_buttons=_button(sim, 7, 50))
    assert sim.count("turn_off") == 0
    await _runs_until(sim, 7, 50)


async def test_restart_right_after_a_slot_waits_for_a_late_device_with_a_button(sim):
    sim.hass.states.async_set(BOILER, "unavailable")
    await sim.start([make_slot("07:00", 28)], active_buttons=_button(sim, 7, 50))
    await sim.run_to(7, 32)
    await sim.set_state("on")
    await _runs_until(sim, 7, 50)
