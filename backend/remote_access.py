"""Whether this computer may talk to other devices now, and the one place that enforces it.

Alone, Transfer has only its own rules: its pairings, its settings and the questions to the user. If the user has
connected it with ONYX Hub, the Hub can also lock all remote access. Then Transfer

* closes everything that reaches the network, and stops what is on its way,
* does the same when it loses the connection to ONYX Core, because nobody could tell it about a lock any more,
* starts nothing again by itself: what waited in the queue at a lock is paused until the user resumes it.

Every part asks `require_open` before it starts, and `EngineBridge` refuses each engine command that uses the network. So
a part that forgets to ask still cannot get out.
"""

import asyncio
import logging
from contextlib import asynccontextmanager

from .engine_bridge import CALLS

logger = logging.getLogger(__name__)

LOCKED = "All remote access is locked in ONYX Hub. Unlock it there first."
RENEWING = "This device is getting a new identity. Try again in a moment."
SHUT_OUT = "ONYX Hub has shut out this device. Let it in there first."
UNKNOWN = (
    "ONYX Transfer is connected with ONYX Hub, but ONYX Core does not answer. Until then it does not use the network. "
    "Start ONYX Hub, or end the connection in the settings."
)


class RemoteAccessClosedError(RuntimeError):
    """Nothing may reach another device now. The text is for the user."""


class RemoteAccess:
    def __init__(self, manager, managed):
        self.manager = manager
        # Whether ONYX Hub decides as well. It does not know that yet at the start, so everything is closed.
        self.managed = managed
        # `locked`, `unknown` or nothing.
        self.reason = "unknown" if managed else None
        # What could not be stopped or saved. Core learns that the network is not closed yet.
        self.settled = True
        # The user has just connected Transfer with the Hub, which has not answered yet.
        self.asking = False
        # The key of this device is being replaced.
        self.renewing = False
        self.changes = asyncio.Lock()

    @property
    def closed(self):
        return self.reason is not None or self.renewing

    def require_open(self):
        if self.reason is not None:
            raise RemoteAccessClosedError(LOCKED if self.reason == "locked" else UNKNOWN)
        if self.renewing:
            raise RemoteAccessClosedError(RENEWING)

    def sessions(self):
        """How many connections with other devices are open, or about to be. The receiver alone is none."""
        manager = self.manager
        incoming = sum(session["direction"] == "receive" for session in manager.sessions.values())
        return incoming + len(manager.bridge.running(CALLS)) + len(manager.pairing.active)

    def ask(self):
        """The user has just connected Transfer with the Hub. Nothing new starts until Core has said whether it may.

        What already runs goes on for this moment. `open` or `close` ends it, see `Adapter._follow_security`.
        """
        self.managed, self.reason, self.settled, self.asking = True, "unknown", False, True
        self.manager.notify()

    async def close(self, reason):
        """From the first line on, nothing new gets out. Afterwards, what was already there is ended."""
        self.managed, self.reason, self.settled, self.asking = True, reason, False, False
        self.manager.notify()
        async with self.changes:
            if self.reason == reason:
                self.settled = await self._end_everything()
        self.manager.notify()
        return self.settled

    async def open(self, managed):
        """Let the usual services start again. No transfer that was stopped goes on by itself."""
        async with self.changes:
            self.managed, self.reason, self.settled, self.asking = managed, None, True, False
        await self._start_services()

    async def _start_services(self):
        await self.manager.pairing.configure()
        self.manager.receiver.reset()
        self.manager.queue.wake()
        self.manager.notify()

    @asynccontextmanager
    async def suspended(self):
        """Nothing reaches the network while this device gets a new identity."""
        if self.renewing:
            raise RuntimeError(RENEWING)
        self.renewing = True
        try:
            async with self.changes:
                if not await self._end_everything():
                    raise RuntimeError("Not every connection could be ended. Restart ONYX Transfer and try again.")
            yield
        finally:
            self.renewing = False
            if not self.closed:
                await self._start_services()

    async def _end_everything(self):
        manager = self.manager
        manager.pairing.stop_all()
        manager.direct.disconnect()
        manager.receiver.wake()
        steps = [manager.link.cancel(), manager.bridge.end_network(manager)]
        if self.reason == "locked":
            steps.append(manager.queue.hold_everything())
            manager.ecosystem.revoke_consents()
        results = await asyncio.gather(*steps, return_exceptions=True)
        for result in results:
            if isinstance(result, BaseException):
                logger.error("Something could not be ended for the lock", exc_info=result)
        failed = any(isinstance(result, BaseException) for result in results)
        return not failed and not manager.bridge.running() and not manager.pairing.active

    async def set_shut_out(self, devices):
        """Shut out exactly these paired devices, which ONYX Hub has named, and let the others in again.

        Trust stays as it is on both sides. It just does not count in the meantime.
        """
        manager = self.manager
        async with self.changes:
            wanted = {device for device in devices if device in manager.profiles.names}
            present = await asyncio.to_thread(manager.security.shut_out)
            for device in wanted - present:
                await asyncio.to_thread(manager.security.set_shut_out, device, True)
            if wanted - present:
                manager.direct.forget(wanted)
                await manager.bridge.end_network(manager, wanted)
                await manager.queue.hold_everything(wanted)
            for device in present - wanted:
                await asyncio.to_thread(manager.security.set_shut_out, device, False)
            manager.profiles.shut_out = wanted
        if wanted != present:
            manager.trust_revision += 1
            manager.notify()

    async def let_in(self, device):
        """The user lets a device in again that the Hub had shut out before the connection with it was ended."""
        if self.managed:
            raise RuntimeError(SHUT_OUT)
        async with self.changes:
            await asyncio.to_thread(self.manager.security.set_shut_out, device, False)
            self.manager.profiles.shut_out.discard(device)
        self.manager.trust_revision += 1
        self.manager.notify()

    def snapshot(self):
        return {"managed": self.managed, "reason": self.reason}
