"""A slot controls only its own entity, and only users who may control that entity can change it."""
import pytest
from conftest import ALL_WEEK, BOILER, LAMP, make_slot
from homeassistant.core import Context
from homeassistant.exceptions import ServiceValidationError, Unauthorized

ON = {"name": "switch.turn_on", "value": {}}
FOREIGN = {"name": "shell_command.reboot", "value": {}}
NEW_SLOT = {"entity_id": BOILER, "time": "07:45", "weekdays": ALL_WEEK, "duration": 15, "service_start": ON}


@pytest.mark.parametrize(
    ("service", "data"),
    [
        ("set_items", {"items": []}),
        ("add_item", NEW_SLOT),
        ("update_item", {"id": "07:45", "time": "09:00"}),
        ("delete_item", {"id": "07:45"}),
        ("set_enabled", {"enabled": False}),
        ("toggle_enabled", {}),
        ("enable_all_slots", {}),
        ("set_active_button", {"entity_id": BOILER, "button_id": "b", "timer_end": 1, "duration": 1}),
        ("clear_active_button", {"entity_id": BOILER}),
        ("set_entity_max_runtime", {"entities": []}),
    ],
)
async def test_read_only_user_cannot_change_anything(sim, hass_read_only_user, service, data):
    await sim.start([make_slot("07:45", 15)], {BOILER: 60})
    before = dict(sim.entry.options)
    with pytest.raises(Unauthorized):
        await sim.call(service, context=Context(user_id=hass_read_only_user.id), **data)
    assert dict(sim.entry.options) == before


async def test_regular_user_can_manage_slots(sim):
    user = await sim.hass.auth.async_create_user("family", group_ids=["system-users"])
    await sim.start()
    await sim.call("add_item", context=Context(user_id=user.id), **NEW_SLOT)
    await sim.run_to(7, 46)
    assert sim.state() == "on"


@pytest.mark.parametrize("key", ["service_start", "service_end"])
@pytest.mark.parametrize("service", ["add_item", "set_items", "update_item"])
async def test_service_of_another_domain_is_rejected(sim, service, key):
    await sim.start([make_slot("07:45", 15)])
    before = dict(sim.entry.options)
    slot = {**NEW_SLOT, key: FOREIGN}
    data = {"add_item": slot, "set_items": {"items": [slot]}, "update_item": {"id": "07:45", key: FOREIGN}}[service]
    with pytest.raises(ServiceValidationError):
        await sim.call(service, **data)
    assert dict(sim.entry.options) == before


async def test_stored_slot_with_foreign_service_does_not_run_it(sim):
    ran = []

    async def _reboot(call):
        ran.append(call)

    sim.hass.services.async_register("shell_command", "reboot", _reboot)
    await sim.start([make_slot("07:45", 15, start=FOREIGN, end=FOREIGN)])
    await sim.run_to(8, 1)
    assert ran == []


@pytest.mark.parametrize("target", [{"entity_id": LAMP}, {"entity_id": [BOILER, LAMP]}])
async def test_slot_payload_cannot_reach_another_entity(sim, target):
    await sim.start([make_slot("07:45", 15, start={"name": "switch.turn_on", "value": target})])
    await sim.run_to(7, 46)
    assert (sim.state(BOILER), sim.state(LAMP)) == ("on", "off")


async def test_slot_payload_cannot_reach_area_or_device(sim):
    seen = []

    async def _on(call):
        seen.append(dict(call.data))

    await sim.start([make_slot("07:45", 15, start={"name": "switch.turn_on", "value": {"area_id": "a", "device_id": "d"}})])
    sim.hass.services.async_register("switch", "turn_on", _on)
    await sim.run_to(7, 46)
    assert seen and all(data == {"entity_id": BOILER} for data in seen)


async def test_moving_slot_to_another_entity_moves_control(sim):
    await sim.start([make_slot("07:45", 15)])
    await sim.call("update_item", id="07:45", entity_id=LAMP)
    await sim.run_to(7, 46)
    assert (sim.state(BOILER), sim.state(LAMP)) == ("off", "on")
