"""A change to the settings in the very moment a timer is due must not lose what the timer was to do."""
from conftest import BOILER, LAMP, make_slot


async def _change_something_else(sim, hour, minute, second=0):
    """At the given time, before any timer due by then has fired, a card saves another device's settings."""
    sim.freezer.move_to(sim.at(hour, minute, second))
    await sim.call("clear_active_button", entity_id=LAMP)


async def test_button_end(sim):
    await sim.start([make_slot("23:00", 30)])
    await sim.press_button(20)
    await sim.run_to(7, 49, 55)
    await _change_something_else(sim, 7, 50, 1)
    await sim.run_to(7, 51)
    assert sim.state() == "off"
    assert sim.buttons == {}


async def test_button_end_inside_a_slot(sim):
    await sim.start([make_slot("07:40", 30)])
    await sim.press_button(20)
    await sim.run_to(7, 49, 55)
    await _change_something_else(sim, 7, 50, 1)
    await sim.run_to(8, 9)
    assert sim.state() == "on"
    await sim.run_to(8, 11)
    assert sim.state() == "off"


async def test_slot_end(sim):
    await sim.start([make_slot("07:40", 20)])
    await sim.run_to(7, 59, 55)
    assert sim.state() == "on"
    await _change_something_else(sim, 8, 0)
    await sim.run_to(8, 1)
    assert sim.state() == "off"


async def test_slot_start(sim):
    await sim.start([make_slot("07:40", 20)])
    await sim.run_to(7, 39, 55)
    await _change_something_else(sim, 7, 40)
    await sim.run_to(7, 41)
    assert sim.state() == "on"


async def test_max_runtime(sim):
    await sim.start([], {BOILER: 20})
    await sim.set_state("on")
    await sim.run_to(7, 49, 55)
    await _change_something_else(sim, 7, 50, 1)
    await sim.run_to(7, 51)
    assert sim.state() == "off"


async def test_changing_the_running_slot_itself_does_not_switch_the_device(sim):
    await sim.start([make_slot("07:40", 60)])
    await sim.run_to(8, 0)
    await sim.call("update_item", id="07:40", enabled=False)
    await sim.run_to(8, 5)
    assert sim.state() == "on"
