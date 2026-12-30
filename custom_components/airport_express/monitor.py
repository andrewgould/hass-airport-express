"""Per-device monitor: mDNS browsing, /info fallback poll, debounce, and the
plumbing that turns raw observations into debounced state changes.

The Zeroconf listener is intentionally thin — it just forwards TXT records to the
decision function in ``state.py``. All the "is it *really* on/off" judgement lives
in the debouncer so it's unit-testable without a network.
"""

from __future__ import annotations

import asyncio
import logging
import plistlib
import time
from collections.abc import Callable

import aiohttp
from zeroconf import ServiceStateChange, Zeroconf
from zeroconf.asyncio import AsyncServiceBrowser, AsyncServiceInfo, AsyncZeroconf

from . import state
from .models import DeviceConfig

log = logging.getLogger(__name__)

RAOP_TYPE = "_raop._tcp.local."
AIRPLAY_TYPE = "_airplay._tcp.local."

# Callback invoked with the debounced, confirmed boolean whenever it changes.
StateCallback = Callable[[DeviceConfig, bool], None]
# Callback invoked when a source's reading changes but the confirmed boolean doesn't.
ObservationCallback = Callable[[], None]


class Debouncer:
    """Hysteresis / off-delay so brief handshake blips don't flap the sensor.

    - Going ACTIVE requires ``confirm_observations`` consecutive active reads.
    - Going INACTIVE waits ``off_delay_seconds`` after the last active read.
    - A ``None`` observation (no information) is ignored — it neither confirms
      nor clears activity.

    ``monotonic`` is injectable so tests can drive time deterministically.
    """

    def __init__(
        self,
        device: DeviceConfig,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._device = device
        self._now = monotonic
        self._reported: bool | None = None       # last value we told the world
        self._active_streak = 0
        self._last_active_at: float | None = None

    def observe(self, active: bool | None) -> bool | None:
        """Feed one combined observation; return a new reported state or None."""
        now = self._now()

        if active is True:
            self._active_streak += 1
            self._last_active_at = now
            if (
                self._reported is not True
                and self._active_streak >= self._device.confirm_observations
            ):
                self._reported = True
                return True
            return None

        if active is False:
            self._active_streak = 0
            if self._reported is True:
                # honour off-delay before clearing
                if (
                    self._last_active_at is not None
                    and now - self._last_active_at < self._device.off_delay_seconds
                ):
                    return None
                self._reported = False
                return False
            if self._reported is None:
                self._reported = False
                return False
            return None

        # active is None -> no information; if we're waiting to clear, re-check delay
        if (
            self._reported is True
            and self._last_active_at is not None
            and now - self._last_active_at >= self._device.off_delay_seconds
        ):
            self._reported = False
            return False
        return None


class DeviceMonitor:
    """Owns the mDNS browser + /info poller for a single Express."""

    def __init__(
        self,
        device: DeviceConfig,
        info_poll_seconds: int,
        on_state: StateCallback,
        monotonic: Callable[[], float] = time.monotonic,
        session: aiohttp.ClientSession | None = None,
        on_observation: ObservationCallback | None = None,
    ) -> None:
        self._device = device
        self._info_poll_seconds = info_poll_seconds
        self._on_state = on_state
        self._on_observation = on_observation
        self._session = session
        self._now = monotonic
        self._debouncer = Debouncer(device, monotonic=monotonic)
        # source -> (observation, monotonic time it arrived). The timestamp is
        # the fix for a real failure: mDNS TXT updates are edge-triggered, so a
        # missed "stream stopped" packet leaves a cached ACTIVE reading that
        # combine()'s "any source active wins" rule will honour forever. That
        # pinned the sensor on -- and the amplifier it drives -- until the
        # integration was reloaded by hand.
        self._latest: dict[str, tuple[state.Observation, float]] = {}
        self._known_services: set[tuple[str, str]] = set()
        self._lock = asyncio.Lock()
        self._browser: AsyncServiceBrowser | None = None
        self._azc: AsyncZeroconf | None = None

    @property
    def latest(self) -> dict[str, state.Observation]:
        """Most recent reading per source, for entity attributes/diagnostics."""
        return {source: obs for source, (obs, _at) in self._latest.items()}

    @property
    def _observation_ttl(self) -> float:
        """How long a reading may be trusted.

        Comfortably longer than the poll interval that refreshes it, so a
        healthy source is never discarded; short enough that a stale one can't
        outlive a couple of cross-checks.
        """
        return max(self._info_poll_seconds * 2.5, 60.0)

    # --- public API ----------------------------------------------------------
    async def start(self, azc: AsyncZeroconf) -> None:
        self._azc = azc
        self._browser = AsyncServiceBrowser(
            azc.zeroconf,
            [RAOP_TYPE, AIRPLAY_TYPE],
            handlers=[self._on_service_state_change],
        )
        log.info("watching mDNS for device %s", self._device.id)

    async def poll_loop(self) -> None:
        """Cross-check both sources on a timer, so neither can go stale unseen.

        Re-querying mDNS matters as much as polling /info: a multicast update
        announcing the end of a stream can simply not arrive, and without an
        active re-query nothing would ever correct the cached value.
        """
        while True:
            try:
                await self._refresh_mdns()
            except Exception:  # noqa: BLE001 - never let the poll loop die
                log.exception("mDNS refresh failed for %s", self._device.id)
            try:
                await self._poll_info_once()
            except Exception:  # noqa: BLE001
                log.exception("info poll failed for %s", self._device.id)
            await asyncio.sleep(self._info_poll_seconds)

    async def _refresh_mdns(self) -> None:
        """Actively re-resolve the service instances we've already seen."""
        for service_type, name in list(self._known_services):
            await self._resolve_and_record(service_type, name)

    async def close(self) -> None:
        if self._browser is not None:
            await self._browser.async_cancel()

    # --- mDNS ---------------------------------------------------------------
    def _matches(self, name: str) -> bool:
        if self._device.mdns_name:
            return self._device.mdns_name.lower() in name.lower()
        # No mDNS name configured -> we resolve and match on IP inside the handler.
        return True

    def _on_service_state_change(
        self,
        zeroconf: Zeroconf,
        service_type: str,
        name: str,
        state_change: ServiceStateChange,
    ) -> None:
        if not self._matches(name):
            return
        if state_change is ServiceStateChange.Removed:
            # Device dropped off the network — record as inactive (no info) and
            # let the debouncer's off-delay clear it rather than sticking "on".
            asyncio.ensure_future(self._record(state.Observation(
                "airplay" if service_type == AIRPLAY_TYPE else "raop", None, "removed"
            )))
            return
        asyncio.ensure_future(self._resolve_and_record(service_type, name))

    async def _resolve_and_record(self, service_type: str, name: str) -> None:
        info = AsyncServiceInfo(service_type, name)
        assert self._azc is not None
        if not await info.async_request(self._azc.zeroconf, 3000):
            return
        # If matching by IP, confirm this resolved record is our device.
        if not self._device.mdns_name and self._device.ip:
            addrs = {addr for addr in info.parsed_addresses()}
            if self._device.ip not in addrs:
                return
        self._known_services.add((service_type, name))
        txt = info.decoded_properties if hasattr(info, "decoded_properties") else info.properties
        obs = (
            state.from_airplay_txt(txt)
            if service_type == AIRPLAY_TYPE
            else state.from_raop_txt(txt)
        )
        await self._record(obs)

    # --- /info fallback ------------------------------------------------------
    async def _poll_info_once(self) -> None:
        if not self._device.ip:
            return
        url = f"http://{self._device.ip}:7000/info"
        timeout = aiohttp.ClientTimeout(total=5)
        if self._session is not None:
            async with self._session.get(url, timeout=timeout) as resp:
                body = await resp.read()
        else:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(url) as resp:
                    body = await resp.read()
        try:
            info = plistlib.loads(body)
        except Exception:  # noqa: BLE001
            log.debug("could not parse /info plist for %s", self._device.id)
            return
        await self._record(state.from_info_plist(info))

    # --- fan-in --------------------------------------------------------------
    async def _record(self, obs: state.Observation) -> None:
        async with self._lock:
            previous = self._latest.get(obs.source)
            self._latest[obs.source] = (obs, self._now())
            reported = await self._reevaluate_locked()
            # A source can change its reading without moving the combined state
            # (/info catching up with mDNS, say). Pass that on too, or whatever
            # displays `latest` stays stale until the next on/off transition.
            # Unchanged readings, and ones on_state just covered, stay quiet.
            if (
                self._on_observation is not None
                and not reported
                and (previous is None or previous[0] != obs)
            ):
                self._on_observation()

    async def _reevaluate_locked(self) -> bool:
        """Re-derive the combined state from cached per-source observations and
        feed it to the debouncer. Must be called with self._lock held. Returns
        True if that produced a state change (and so an on_state call).

        mDNS TXT updates are edge-triggered -- a source that's still actively
        streaming won't emit a new event while its value stays unchanged. Feeding
        the debouncer a live re-derivation (rather than a bare "no information")
        on every tick means a still-true cached observation keeps refreshing the
        off-delay clock, instead of the off-delay expiring mid-stream just
        because nothing NEW happened to arrive in the last off_delay_seconds.
        """
        cutoff = self._now() - self._observation_ttl
        fresh = [obs for obs, at in self._latest.values() if at >= cutoff]
        combined = state.combine(fresh)
        changed = self._debouncer.observe(combined)
        if changed is not None:
            self._on_state(self._device, changed)
        return changed is not None

    async def tick_debouncer(self) -> None:
        """Periodically re-affirm state from cached observations. Cheap; run
        alongside poll_loop. Self-heals off-delay expiry (see _reevaluate_locked)
        and clears state once the Express genuinely goes silent (no cached
        observation refreshes as active for longer than off_delay_seconds)."""
        while True:
            await asyncio.sleep(1)
            await self._tick_once()

    async def _tick_once(self) -> None:
        async with self._lock:
            await self._reevaluate_locked()
