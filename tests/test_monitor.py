"""Regression tests for DeviceMonitor's tick/record wiring.

These caught a real bug found against live hardware on 2026-07-19: mDNS TXT
updates are edge-triggered (they only fire when the value changes), so a
sustained, unchanging "streaming" reading produces exactly ONE event, not a
steady stream of them. The periodic tick used to feed the debouncer a bare
"no information" signal every second, which let off_delay_seconds elapse and
falsely report OFF mid-stream, then immediately flip back ON once the next
confirming observation arrived (because the internal streak counter was never
reset by an explicit "false" reading) -- producing exactly the ~20s ON/OFF
flapping seen in production. The fix: re-derive the combined state from cached
per-source observations on every tick instead of feeding raw None.
"""

from __future__ import annotations

import asyncio

from custom_components.airport_express import state
from custom_components.airport_express.models import DeviceConfig
from custom_components.airport_express.monitor import DeviceMonitor


class FakeClock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t

    def advance(self, secs: float) -> None:
        self.t += secs


def _device(**kw) -> DeviceConfig:
    base = dict(name="Test", id="test", ip="1.2.3.4", off_delay_seconds=20,
                confirm_observations=1)
    base.update(kw)
    return DeviceConfig(**base)


def test_tick_reaffirms_cached_active_state_past_off_delay():
    """A source that's still (cached) active must NOT time out to OFF just
    because no NEW mDNS event has arrived within off_delay_seconds -- that's
    the normal, expected behaviour for a sustained, unchanging stream."""

    async def _run() -> list[bool]:
        clock = FakeClock()
        device = _device(off_delay_seconds=20)
        events: list[bool] = []
        mon = DeviceMonitor(
            device, info_poll_seconds=999, on_state=lambda d, a: events.append(a),
            monotonic=clock,
        )
        await mon._record(state.Observation("airplay", True, "0x804"))
        assert events == [True]

        # simulate 30s of ticks with no new mDNS event (mirrors a real,
        # unchanging, still-active stream) -- must stay ON
        for _ in range(30):
            clock.advance(1)
            await mon._tick_once()
        return events

    assert asyncio.run(_run()) == [True]


def test_tick_still_clears_after_genuine_stop():
    """Once the real signal actually goes inactive, the off-delay must still
    clear the sensor after off_delay_seconds -- the fix must not make it stick
    on forever."""

    async def _run() -> list[bool]:
        clock = FakeClock()
        device = _device(off_delay_seconds=20)
        events: list[bool] = []
        mon = DeviceMonitor(
            device, info_poll_seconds=999, on_state=lambda d, a: events.append(a),
            monotonic=clock,
        )
        await mon._record(state.Observation("airplay", True, "0x804"))
        for _ in range(10):
            clock.advance(1)
            await mon._tick_once()

        await mon._record(state.Observation("airplay", False, "0x4"))
        clock.advance(21)
        await mon._tick_once()
        return events

    assert asyncio.run(_run()) == [True, False]


async def test_a_stale_active_mdns_reading_cannot_pin_the_sensor_on():
    """The bug this was written for, seen in production 2026-08-19.

    mDNS TXT updates are edge-triggered. Miss the packet announcing the end of
    a stream and the cached reading stays ACTIVE; combine()'s "any source
    active wins" rule then honours it indefinitely, and the /info cross-check
    that correctly reads idle can never overrule it. The sensor -- and the
    amplifier it switches -- stayed on until the integration was reloaded.
    """
    clock = FakeClock()
    device = DeviceConfig(name="Court yard", id="court_yard", ip="192.168.1.137",
                          off_delay_seconds=10, confirm_observations=1)
    reported: list[bool] = []
    monitor = DeviceMonitor(
        device=device, info_poll_seconds=45,
        on_state=lambda dev, active: reported.append(active), monotonic=clock,
    )

    # Streaming: mDNS says so, and the sensor turns on.
    await monitor._record(state.Observation("airplay", True, "0x804"))
    assert reported == [True]

    # The stream ends, but that mDNS update never arrives. Only /info notices.
    clock.advance(60)
    await monitor._record(state.Observation("info", False, "4"))
    clock.advance(60)
    await monitor._tick_once()

    assert reported == [True, False], "stale mDNS reading should have aged out"


async def test_a_refreshed_active_reading_keeps_the_sensor_on():
    """The other half: a source that keeps confirming must never age out."""
    clock = FakeClock()
    device = DeviceConfig(name="Court yard", id="court_yard", ip="192.168.1.137",
                          off_delay_seconds=10, confirm_observations=1)
    reported: list[bool] = []
    monitor = DeviceMonitor(
        device=device, info_poll_seconds=45,
        on_state=lambda dev, active: reported.append(active), monotonic=clock,
    )

    await monitor._record(state.Observation("airplay", True, "0x804"))
    for _ in range(6):                      # 4.5 minutes of steady streaming
        clock.advance(45)
        await monitor._record(state.Observation("info", True, "2052"))
        await monitor._tick_once()

    assert reported == [True]


async def test_a_reading_that_changes_without_a_transition_is_still_announced():
    """/info lags mDNS: it catches up after the sensor is already on."""
    states: list[bool] = []
    readings: list[dict[str, str]] = []
    monitor = DeviceMonitor(
        device=_device(), info_poll_seconds=45,
        on_state=lambda dev, active: states.append(active), monotonic=FakeClock(),
        on_observation=lambda: readings.append(
            {source: obs.raw for source, obs in monitor.latest.items()}
        ),
    )

    await monitor._record(state.Observation("info", False, "4"))
    await monitor._record(state.Observation("airplay", True, "0x804"))
    assert states == [False, True]
    assert readings == []                   # on_state already covered both

    await monitor._record(state.Observation("info", True, "2052"))
    assert states == [False, True]
    assert readings == [{"info": "2052", "airplay": "0x804"}]

    # Repeats of the same reading, and bare ticks, have nothing to announce.
    await monitor._record(state.Observation("info", True, "2052"))
    await monitor._tick_once()
    assert len(readings) == 1
