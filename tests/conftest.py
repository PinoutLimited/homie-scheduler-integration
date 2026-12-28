"""Shared fixtures: the whole integration in a Home Assistant core, with a simulated clock and relays."""
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from awesomeversion import AwesomeVersion
from homeassistant.const import __version__ as HA_VERSION
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

# Import our package before HA puts its own test config directory (with another custom_components) on the path.
sys.path.insert(0, str(Path(__file__).parents[1]))
import custom_components.homie_scheduler  # noqa: E402, F401
from custom_components.homie_scheduler.scheduler import SchedulerCoordinator  # noqa: E402

MIN_HA_VERSION = "2026.12.2"
if AwesomeVersion(HA_VERSION) < MIN_HA_VERSION:
    # pytest-homeassistant pins the Home Assistant version it was released with
    pytest.exit(f"Tests need Home Assistant {MIN_HA_VERSION} or newer, found {HA_VERSION}", returncode=3)

DOMAIN = "homie_scheduler"
BOILER = "switch.boiler"
LAMP = "switch.lamp"
AC = "climate.ac"
ALL_WEEK = [0, 1, 2, 3, 4, 5, 6]


def make_slot(time, duration=None, entity_id=BOILER, *, slot_id=None, start=None, end=None):
    domain = entity_id.split(".")[0]
    slot = {
        "id": slot_id or time,
        "entity_id": entity_id,
        "enabled": True,
        "time": time,
        "weekdays": ALL_WEEK,
        "service_start": start or {"name": f"{domain}.turn_on", "value": {"entity_id": entity_id}},
    }
    if duration is not None:
        slot["duration"] = duration
        slot["service_end"] = end or {"name": f"{domain}.turn_off", "value": {"entity_id": entity_id}}
    return slot


class Sim:
    """Controls the clock and the simulated devices."""

    def __init__(self, hass, freezer):
        self.hass = hass
        self.freezer = freezer
        self.entry = None
        self.calls = []  # (service, entity_id) in order
        self.ignore_off = False  # the turn-off command is lost on the way to the device
        self.fail_off = False  # the turn-off service raises

    def at(self, hour, minute, second=0):
        return datetime(2026, 12, 28, hour, minute, second, tzinfo=dt_util.UTC)

    def state(self, entity_id=BOILER):
        return self.hass.states.get(entity_id).state

    def count(self, service, entity_id=BOILER):
        return self.calls.count((service, entity_id))

    async def set_state(self, state, entity_id=BOILER):
        self.hass.states.async_set(entity_id, state)
        await self.hass.async_block_till_done()

    async def run_to(self, hour, minute, second=1):
        target = self.at(hour, minute, second)
        while dt_util.utcnow() < target:
            self.freezer.move_to(min(target, dt_util.utcnow() + timedelta(seconds=10)))
            async_fire_time_changed(self.hass, dt_util.utcnow())
            await self.hass.async_block_till_done()

    async def start(self, items=(), limits=None, **options):
        self.entry = MockConfigEntry(
            domain=DOMAIN,
            version=3,
            data={"name": "Homie Scheduler"},
            options={
                "enabled": True,
                "items": list(items),
                "entity_max_runtime": limits or {},
                **options,
            },
        )
        self.entry.add_to_hass(self.hass)
        assert await self.hass.config_entries.async_setup(self.entry.entry_id)
        await self.hass.async_block_till_done()

    async def call(self, service, *, context=None, **data):
        await self.hass.services.async_call(
            DOMAIN, service, {"entry_id": self.entry.entry_id, **data}, blocking=True, context=context
        )
        await self.hass.async_block_till_done()

    async def press_button(self, minutes, *, clock_error=0):
        """What the "Run for" card does: switch on, then register the button.

        clock_error: how many minutes the browser's clock is ahead.
        """
        await self.set_state("on")
        await self.register_button(minutes, clock_error=clock_error)

    async def register_button(self, minutes, *, clock_error=0):
        end = dt_util.utcnow() + timedelta(minutes=minutes + clock_error)
        await self.call(
            "set_active_button",
            entity_id=BOILER,
            button_id="b",
            timer_end=int(end.timestamp() * 1000),
            duration=minutes,
        )

    async def clear_button(self):
        """Every open card does this when it sees the device go off, or thinks the time is up."""
        await self.call("clear_active_button", entity_id=BOILER)

    @property
    def buttons(self):
        return self.entry.options["active_buttons"]

    @property
    def turn_off_times(self):
        return self.hass.states.get("sensor.homie_scheduler_info").attributes["max_runtime_turn_off_times"]


@pytest.fixture(name="mock_bluetooth_adapters")
def _no_bluetooth():
    """Not needed here; the stock fixture depends on the exact habluetooth version."""


@pytest.fixture
async def sim(hass, freezer, monkeypatch, enable_custom_integrations):
    await hass.config.async_set_time_zone("UTC")
    for component in ("switch", "climate"):
        assert await async_setup_component(hass, component, {})

    async def _no_history(self):
        """The recorder is not running in these tests."""

    monkeypatch.setattr(SchedulerCoordinator, "_async_refresh_last_runs_from_history", _no_history)
    sim = Sim(hass, freezer)
    freezer.move_to(sim.at(7, 30))

    def _handler(service, state):
        async def _handle(call):
            ids = call.data["entity_id"]
            for entity_id in [ids] if isinstance(ids, str) else ids:
                sim.calls.append((service, entity_id))
                if state == "off" and sim.fail_off:
                    raise RuntimeError("device did not answer")
                current = hass.states.get(entity_id)
                if current is None or current.state == "unavailable" or (state == "off" and sim.ignore_off):
                    continue
                hass.states.async_set(entity_id, state or call.data["hvac_mode"])

        return _handle

    for domain in ("switch", "climate"):
        hass.services.async_register(domain, "turn_on", _handler("turn_on", "on"))
        hass.services.async_register(domain, "turn_off", _handler("turn_off", "off"))
    hass.services.async_register("climate", "set_hvac_mode", _handler("set_hvac_mode", None))
    for entity_id in (BOILER, LAMP, AC):
        hass.states.async_set(entity_id, "off")

    yield sim
    if sim.entry:
        await hass.config_entries.async_unload(sim.entry.entry_id)
        await hass.async_block_till_done()
