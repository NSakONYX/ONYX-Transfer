"""The optional connection to ONYX Hub on this computer. It is off until the user turns it on.

The user can do that in the settings of Transfer, or by connecting Transfer in ONYX Hub: Core then
leaves a credential for this module, and Transfer takes it as that wish. ``module`` says what other
programs can ask for, ``transfers`` who has asked and whether the user has agreed. Both only call
what the interface of Transfer calls as well. Transfer works in the same way without them: nothing
here waits for the ecosystem, and an error only ends the connection.

The only dependency is the SDK of the ecosystem. Without it, or with one that is too old, the settings do not show the
switch. If it was on before, the network stays closed until the user turns it off.
"""

import asyncio
import logging
import os

from ..config import APP_VERSION, DATA_DIRECTORY

log = logging.getLogger(__name__)

# The first version of the SDK that knows the security contract of ONYX Hub.
NEEDED = (0, 9)

try:
    from onyx_sdk import __version__ as SDK_VERSION
except ModuleNotFoundError as error:
    if error.name != "onyx_sdk":
        # A mistake must not look like a version without the connection.
        raise
    SDK_VERSION = None

# Whether this version can connect at all.
AVAILABLE = SDK_VERSION is not None and tuple(map(int, SDK_VERSION.split(".")[:2])) >= NEEDED

if AVAILABLE:
    from onyx_sdk import Failed, credential_file

    from .module import MODULE_ID, connect
elif SDK_VERSION is not None:
    log.warning("ONYX SDK %s is too old for the connection with ONYX Hub", SDK_VERSION)

# The pages that the application can open with --view.
VIEWS = ("transfer", "devices", "history", "statistics", "settings")
# How often the state for the settings, and a credential from ONYX Hub, are looked for.
LOOK_INTERVAL = 1.0
INVITATION_INTERVAL = 5.0


class Ecosystem:
    def __init__(self, manager):
        self.manager = manager
        self.task = None
        self.watcher = None
        self.adapter = None

    @property
    def available(self):
        return AVAILABLE

    @property
    def module(self):
        return self.adapter.module if self.adapter else None

    def waiting(self):
        """The IDs of the questions that wait for the user."""
        return self.adapter.transfers.waiting() if self.adapter else []

    def requests(self):
        return self.adapter.transfers.requests() if self.adapter else []

    def files(self, transfer_id, first, count):
        if self.adapter is None:
            raise LookupError("ONYX Transfer is not connected with ONYX Hub.")
        try:
            return self.adapter.transfers.files(transfer_id, first, count)
        except Failed as error:
            raise RuntimeError(str(error)) from error

    async def decide(self, transfer_id, agree, selection):
        """The answer of the user in the window of Transfer."""
        if self.adapter is None:
            raise LookupError("ONYX Transfer is not connected with ONYX Hub.")
        try:
            await self.adapter.decide(transfer_id, agree, selection)
        except Failed as error:
            raise RuntimeError(str(error)) from error

    def revoke_consents(self):
        if self.adapter is not None:
            self.adapter.transfers.revoke_consents()

    def snapshot(self):
        """What the settings show. It names no other module."""
        if not self.available:
            return None
        module = self.module
        core = module.core if module else None
        if not self.manager.settings["ecosystem"]:
            state = "off"
        else:
            state = module.status if module else "connecting"
        return {
            "state": state,
            "core": core.version if core else None,
            "protocol": core.protocol if core else None,
            "sdk": SDK_VERSION,
        }

    async def configure(self):
        """Connect or disconnect, as the user has chosen. Without the connection, Transfer has only its own rules."""
        if not self.manager.settings["ecosystem"]:
            if self.task is not None:
                await self._end("task")
                # The user has just turned it off, so this credential does not turn it on again.
                await asyncio.to_thread(self._see, self._invitation())
                self.manager.notify()
            if self.manager.remote.managed:
                # The user has ended it here. Devices that the Hub has shut out stay so until the user lets them in.
                await self.manager.remote.open(managed=False)
            if self.watcher is None and self.available:
                self.watcher = asyncio.create_task(self._wait_for_invitation())
        elif self.available:
            await self._end("watcher")
            if not self.manager.remote.managed:
                self.manager.remote.ask()
            if self.task is None or self.task.done():
                self.task = asyncio.create_task(self._run())

    async def close(self):
        await self._end("watcher")
        await self._end("task")

    async def _end(self, name):
        task = getattr(self, name)
        setattr(self, name, None)
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def _run(self):
        # The desktop application names itself, so that ONYX Hub can show its window.
        application = os.environ.get("ONYX_TRANSFER_APPLICATION")
        try:
            async with connect(
                self.manager,
                app_version=APP_VERSION,
                profile=DATA_DIRECTORY,
                application=[application] if application else [],
                views=VIEWS if application else (),
            ) as self.adapter:
                module, known = self.adapter.module, None
                while True:
                    if module.status != known:
                        known = module.status
                        self.manager.notify()
                    await asyncio.sleep(LOOK_INTERVAL)
        except Exception:
            log.exception("The connection to ONYX Hub has ended")
        finally:
            self.adapter = None
            if self.manager.settings["ecosystem"] and not self.manager.closing:
                # Nobody would tell Transfer about a lock now.
                await self.manager.remote.close("unknown")

    # The user connects Transfer in ONYX Hub

    @staticmethod
    def _invitation():
        """The credential that Core has left, told apart by its time. Its content does not matter."""
        try:
            return str(credential_file(MODULE_ID).stat().st_mtime_ns)
        except OSError:
            return None

    @staticmethod
    def _seen():
        try:
            return (DATA_DIRECTORY / "ecosystem.seen").read_text("ascii")
        except (OSError, ValueError):
            return None

    @staticmethod
    def _see(invitation):
        """Each credential turns the switch on at most once."""
        if invitation is not None:
            (DATA_DIRECTORY / "ecosystem.seen").write_text(invitation, "ascii")

    async def _wait_for_invitation(self):
        while True:
            invitation = await asyncio.to_thread(self._invitation)
            if invitation is not None and invitation != await asyncio.to_thread(self._seen):
                break
            await asyncio.sleep(INVITATION_INTERVAL)
        try:
            await asyncio.to_thread(self._see, invitation)
            log.info("The user has connected ONYX Transfer in ONYX Hub")
            await self.manager.update_settings({"ecosystem": True})
        except Exception:
            log.exception("The connection from ONYX Hub was not taken over")
            return
        self.watcher = None
        await self.configure()
