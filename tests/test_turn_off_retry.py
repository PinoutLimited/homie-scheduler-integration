"""A turn-off is repeated, with pauses, until the device reports off."""
from conftest import AC, BOILER, make_slot


async def test_lost_turn_off_at_slot_end_is_repeated(sim):
    await sim.start([make_slot("07:45", 15)])
    await sim.run_to(7, 59)
    sim.ignore_off = True
    await sim.run_to(8, 1)
    assert sim.state() == "on"
    sim.ignore_off = False
    await sim.run_to(8, 3)
    assert sim.state() == "off"


async def test_lost_turn_off_at_limit_is_repeated(sim):
    await sim.start([], {BOILER: 60})
    await sim.set_state("on")
    sim.ignore_off = True
    await sim.run_to(8, 31)
    sim.ignore_off = False
    await sim.run_to(8, 33)
    assert sim.state() == "off"


async def test_failing_turn_off_service_is_repeated(sim):
    await sim.start([make_slot("07:45", 15)])
    await sim.run_to(7, 59)
    sim.fail_off = True
    await sim.run_to(8, 1)
    sim.fail_off = False
    await sim.run_to(8, 3)
    assert sim.state() == "off"


async def test_unresponsive_device_is_not_flooded(sim):
    """Limit reached inside a slot used to send commands in a tight loop."""
    await sim.start([make_slot("07:45", 180)], {BOILER: 60})
    await sim.run_to(8, 44)
    before = sim.count("turn_off")
    sim.ignore_off = True
    await sim.run_to(8, 45, 5)
    assert sim.count("turn_off") - before == 1
    await sim.run_to(9, 45)
    assert 5 <= sim.count("turn_off") - before <= 20


async def test_slot_end_while_unavailable_applies_on_return(sim):
    await sim.start([make_slot("07:45", 15)])
    await sim.run_to(7, 50)
    await sim.set_state("unavailable")
    await sim.run_to(8, 30)
    await sim.set_state("on")
    await sim.run_to(8, 31)
    assert sim.state() == "off"


async def test_next_slot_cancels_pending_turn_off(sim):
    await sim.start([make_slot("07:45", 15), make_slot("08:05", 15)])
    await sim.run_to(7, 59)
    sim.ignore_off = True
    await sim.run_to(8, 5)
    sim.ignore_off = False
    await sim.run_to(8, 19)
    assert sim.state() == "on"
    await sim.run_to(8, 21)
    assert sim.state() == "off"


async def test_nothing_is_sent_after_off_is_confirmed(sim):
    await sim.start([make_slot("07:45", 15)])
    await sim.run_to(8, 1)
    sent = sim.count("turn_off")
    await sim.run_to(8, 20)
    await sim.set_state("on")
    await sim.run_to(9, 30)
    assert sim.state() == "on"
    assert sim.count("turn_off") == sent


async def test_slot_end_service_that_keeps_device_on_is_sent_once(sim):
    slot = make_slot(
        "07:45",
        15,
        AC,
        start={"name": "climate.set_hvac_mode", "value": {"hvac_mode": "cool"}},
        end={"name": "climate.set_hvac_mode", "value": {"hvac_mode": "fan_only"}},
    )
    await sim.start([slot])
    await sim.run_to(7, 59)
    before = sim.count("set_hvac_mode", AC)
    await sim.run_to(8, 0, 30)
    assert sim.state(AC) == "fan_only"
    assert sim.count("set_hvac_mode", AC) - before == 1
