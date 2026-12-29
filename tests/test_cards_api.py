"""What the dashboard cards send, including the versions already in use."""
import pytest
from conftest import AC, ALL_WEEK, make_slot
from homeassistant.setup import async_setup_component

PUMP = "input_boolean.pump"
SWITCH_ON = {"name": "switch.turn_on", "value": {"entity_id": PUMP}}
SWITCH_OFF = {"name": "switch.turn_off", "value": {"entity_id": PUMP}}


def cool(entity_id=AC):
    return {"name": "climate.set_hvac_mode", "value": {"entity_id": entity_id, "hvac_mode": "cool"}}


@pytest.mark.parametrize(
    "change",
    [{"clear_duration": True}, {"duration": None, "service_end": None}],
    ids=["cards up to 1.1.4", "current cards"],
)
async def test_duration_can_be_taken_away(sim, change):
    await sim.start([make_slot("08:00", 60, AC, start=cool())])
    await sim.call("update_item", id="08:00", **change)
    (item,) = sim.entry.options["items"]
    assert "duration" not in item
    assert "service_end" not in item
    assert "clear_duration" not in item


async def test_duration_stays_if_it_is_not_cleared(sim):
    await sim.start([make_slot("08:00", 60, AC, start=cool())])
    await sim.call("update_item", id="08:00", time="09:00", clear_duration=False)
    (item,) = sim.entry.options["items"]
    assert (item["time"], item["duration"]) == ("09:00", 60)


async def test_card_slot_works_for_a_device_that_is_not_a_switch(sim):
    """Cards up to 1.1.4 send switch.turn_on/turn_off for every device."""
    seen = []

    async def _toggle(call):
        seen.append((call.service, call.data["entity_id"]))
        sim.hass.states.async_set(PUMP, call.service.removeprefix("turn_"))

    assert await async_setup_component(sim.hass, "homeassistant", {})
    sim.hass.states.async_set(PUMP, "off")
    await sim.start()
    for service in ("turn_on", "turn_off"):
        sim.hass.services.async_register("input_boolean", service, _toggle)
    await sim.call(
        "add_item", entity_id=PUMP, time="07:45", weekdays=ALL_WEEK, duration=15,
        service_start=SWITCH_ON, service_end=SWITCH_OFF,
    )
    await sim.run_to(7, 46)
    assert sim.state(PUMP) == "on"
    await sim.run_to(8, 1)
    assert sim.state(PUMP) == "off"
