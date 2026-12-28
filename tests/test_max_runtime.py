"""The max run time stops the device however it came to be on and whatever happens to the schedule."""
from conftest import BOILER, LAMP, make_slot
from homeassistant.core import callback


async def test_limit_holds_after_scheduler_is_disabled_mid_slot(sim):
    await sim.start([make_slot("07:45", 180)], {BOILER: 60})
    await sim.run_to(7, 50)
    await sim.call("set_enabled", enabled=False)
    await sim.run_to(8, 44)
    assert sim.state() == "on"
    await sim.run_to(8, 46)
    assert sim.state() == "off"


async def test_limit_holds_for_manual_run_in_slot_window_while_disabled(sim):
    await sim.start([make_slot("07:45", 240)], {BOILER: 60}, enabled=False)
    await sim.run_to(8, 0)
    await sim.set_state("on")
    await sim.run_to(9, 1)
    assert sim.state() == "off"


async def test_limit_holds_after_running_slot_is_deleted(sim):
    await sim.start([make_slot("07:45", 15)], {BOILER: 60})
    await sim.run_to(7, 50)
    await sim.call("delete_item", id="07:45")
    await sim.run_to(8, 46)
    assert sim.state() == "off"


async def test_limit_added_during_a_run_counts_from_its_start(sim):
    await sim.start()
    await sim.set_state("on")
    await sim.run_to(8, 0)
    await sim.call("set_entity_max_runtime", entities=[{"entity_id": BOILER, "max_minutes": 60}])
    await sim.run_to(8, 29)
    assert sim.state() == "on"
    await sim.run_to(8, 31)
    assert sim.state() == "off"


async def test_limit_removed_during_a_run_no_longer_applies(sim):
    await sim.start([make_slot("23:00", 15)], {BOILER: 60})
    await sim.set_state("on")
    await sim.call("set_entity_max_runtime", entities=[])
    await sim.run_to(9, 0)
    assert sim.state() == "on"


async def test_limit_added_for_new_entity_while_disabled(sim):
    await sim.start(enabled=False)
    await sim.call("set_entity_max_runtime", entities=[{"entity_id": LAMP, "max_minutes": 10}])
    await sim.set_state("on", LAMP)
    await sim.run_to(7, 41)
    assert sim.state(LAMP) == "off"


async def test_limit_is_not_restarted_by_lost_connection(sim):
    await sim.start([], {BOILER: 60})
    await sim.set_state("on")
    for hour, minute in ((7, 55), (8, 20)):
        await sim.run_to(hour, minute)
        await sim.set_state("unavailable")
        await sim.set_state("on")
    await sim.run_to(8, 31)
    assert sim.state() == "off"


async def test_limit_that_passed_while_unavailable_applies_on_return(sim):
    await sim.start([], {BOILER: 60})
    await sim.set_state("on")
    await sim.run_to(8, 0)
    await sim.set_state("unavailable")
    await sim.run_to(9, 0)
    await sim.set_state("on")
    await sim.run_to(9, 1)
    assert sim.state() == "off"


async def test_new_run_gets_full_limit(sim):
    await sim.start([], {BOILER: 60})
    await sim.set_state("on")
    await sim.run_to(8, 0)
    await sim.set_state("off")
    await sim.run_to(8, 10)
    await sim.set_state("on")
    await sim.run_to(9, 9)
    assert sim.state() == "on"
    await sim.run_to(9, 11)
    assert sim.state() == "off"


async def test_shown_turn_off_time_follows_what_will_happen(sim):
    await sim.start([make_slot("07:45", 15)], {BOILER: 60})
    await sim.run_to(7, 46)
    slot_end_ms = int(sim.at(8, 0).timestamp() * 1000)
    assert sim.turn_off_times[BOILER] == slot_end_ms
    await sim.call("set_enabled", enabled=False)
    assert sim.turn_off_times[BOILER] - slot_end_ms in range(45 * 60_000, 46 * 60_000)


async def test_card_is_told_when_turn_off_time_changes(sim):
    """HA skips the update if the sensor hands out the same mutable dict every time."""
    shown = []

    @callback
    def _collect(event):
        if event.data["entity_id"] == "sensor.homie_scheduler_info" and event.data["new_state"]:
            shown.append(dict(event.data["new_state"].attributes["max_runtime_turn_off_times"]))

    sim.hass.bus.async_listen("state_changed", _collect)
    await sim.start([], {BOILER: 60})
    shown.clear()
    await sim.set_state("on")
    assert {BOILER: int(sim.at(8, 30).timestamp() * 1000)} in shown
