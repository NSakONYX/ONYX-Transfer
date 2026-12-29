"""The module ``onyx.transfer``: what ONYX Transfer offers to the ecosystem.

Its actions run on the threads of the SDK and pass their work to the event loop of Transfer.
"""

from __future__ import annotations

import asyncio
import logging
import queue
import sqlite3
import subprocess
import threading
import time
from collections.abc import AsyncIterator, Callable, Coroutine, Sequence
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any, Literal, TypeVar

from onyx_sdk import Cancelled, Context, Failed, Module, OnyxError, Security

from .. import transfer_statistics
from .transfers import (
    APPROVED,
    DRAFT,
    ENDS,
    MAX_FILES,
    MAX_RECIPIENTS,
    OPERATOR,
    STATES,
    UNFINISHED,
    WAITING,
    Record,
    Transfers,
    milliseconds,
)

log = logging.getLogger(__name__)
Result = TypeVar("Result")

MODULE_ID = "onyx.transfer"
# The desktop application. ONYX Hub knows its path from the installation.
PROGRAM = "onyx-transfer-desktop"
# Below the time limit of a call, so that the caller gets this answer and not a general one.
ANSWER_TIME = 25
# The state of Transfer is read at most this often, however fast it changes.
LOOK_INTERVAL = 0.2
PROGRESS_INTERVAL = 1.0
# Requests of modules expire even if nothing else happens.
IDLE_INTERVAL = 15.0
# How often the number of connections is compared with what ONYX Core knows.
REPORT_INTERVAL = 1.0
# How long a running transfer goes on after the user has connected Transfer, until Core has given its first answer.
FIRST_ANSWER = 10.0

DEVICE_CHOICES = {
    "action": "list_devices",
    "list": "devices",
    "value": "device_id",
    "label": "name",
}
DeviceId = Annotated[str, {"pattern": "^[0-9a-f]{64}$", "x-onyx-choices": DEVICE_CHOICES}]
Recipients = Annotated[
    list[DeviceId],
    {
        "title": "Devices",
        "description": "Paired devices",
        "minItems": 1,
        "maxItems": MAX_RECIPIENTS,
    },
]
FilePath = Annotated[str, {"format": "file-path", "minLength": 1, "maxLength": 4096}]
FolderPath = Annotated[
    str, {"title": "Folder", "format": "directory-path", "minLength": 1, "maxLength": 4096}
]
# Only the Hub shows this list. A module knows the IDs of its own transfers.
TRANSFER_CHOICES = {
    "action": "list_all_transfers",
    "list": "transfers",
    "value": "transfer_id",
    "label": "title",
}
TransferId = Annotated[
    str,
    {
        "title": "Transfer",
        "pattern": "^trf_[0-9a-f_]{1,64}$",
        "x-onyx-choices": TRANSFER_CHOICES,
    },
]

nullable = {kind: {"type": [kind, "null"]} for kind in ("string", "integer", "number")}
TRANSFER = {
    "type": "object",
    "required": ["transfer_id", "state", "direction", "title", "devices", "created_at"],
    "properties": {
        "transfer_id": {"type": "string"},
        "state": {"enum": list(STATES)},
        "direction": {"enum": ["send", "receive"]},
        "title": {"type": "string"},
        "files": nullable["integer"],
        "devices": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["device_id", "name", "state"],
                "properties": {
                    "device_id": {"type": "string"},
                    "name": {"type": "string"},
                    "state": {"enum": list(STATES)},
                },
            },
        },
        "total_bytes": nullable["integer"],
        "done_bytes": {"type": "integer"},
        "fraction": nullable["number"],
        "speed_bps": {"type": "number"},
        "eta_seconds": nullable["number"],
        "waiting_for_receiver": {"type": "boolean"},
        "can_pause": {"type": "boolean"},
        "can_resume": {"type": "boolean"},
        "created_at": {"type": "integer"},
        "finished_at": nullable["integer"],
        "error": nullable["string"],
    },
}
TRANSFER_LIST = {
    "type": "object",
    "required": ["transfers"],
    "properties": {"transfers": {"type": "array", "items": TRANSFER}},
}
DEVICE_LIST = {
    "type": "object",
    "required": ["devices"],
    "properties": {
        "devices": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["device_id", "name", "trusted", "available"],
                "properties": {
                    "device_id": {"type": "string"},
                    "name": {"type": "string"},
                    "trusted": {"type": "boolean"},
                    "available": {"type": "boolean"},
                    "last_seen": nullable["integer"],
                },
            },
        }
    },
}
# These events reach everybody who has the permission. They name no file, no device and no owner.
CHANGE = {
    "type": "object",
    "required": ["transfer_id", "state", "direction"],
    "properties": {
        "transfer_id": {"type": "string"},
        "state": {"enum": list(STATES)},
        "direction": {"enum": ["send", "receive"]},
        "fraction": nullable["number"],
        "speed_bps": {"type": "number"},
    },
}
EVENTS = {
    "transfer_queued": "A transfer waits for its device or for a free place",
    "transfer_started": "A transfer has started",
    "transfer_paused": "A transfer was paused",
    "transfer_resumed": "A paused or interrupted transfer goes on",
    "transfer_completed": "A transfer has arrived completely",
    "transfer_cancelled": "A transfer was cancelled",
    "transfer_failed": "A transfer has failed or was interrupted",
}


@asynccontextmanager
async def connect(
    manager: Any,
    *,
    app_version: str,
    profile: Path,
    application: Sequence[str] = (),
    views: Sequence[str] = (),
    home: str | None = None,
) -> AsyncIterator[Adapter]:
    """Offer Transfer to the ecosystem as long as the context lasts.

    ``application`` is the command that shows the window of Transfer. The names of ``views`` follow
    it after ``--view``, if the application knows that option.
    """
    adapter = Adapter(manager, app_version, profile, list(application), list(views), home)
    await adapter.transfers.restore()
    adapter.start()
    try:
        yield adapter
    finally:
        await adapter.stop()


class Adapter:
    def __init__(
        self,
        manager: Any,
        app_version: str,
        profile: Path,
        application: list[str],
        views: list[str],
        home: str | None,
    ):
        self.manager = manager
        self.app_version = app_version
        self.application = application
        self.transfers = Transfers(manager, profile / "ecosystem.json")
        self.loop = asyncio.get_running_loop()
        self.module = Module(
            MODULE_ID,
            name="ONYX Transfer",
            version=app_version,
            description="Sends files and folders to paired devices in the local network",
            home=home,
        )
        self._events: queue.Queue[tuple[str, Any, list[str] | None] | None] = queue.Queue(256)
        self._seen: dict[str, tuple[str, float | None, float]] = {}
        self._available: set[str] = set()
        self._watcher: asyncio.Task[None] | None = None
        self._guard: asyncio.Task[None] | None = None
        self.transfers.looked = self._looked
        # Without a Core there is nobody who could lock it, and whoever has a Core learns it from there.
        self.module.network(
            "Sends and receives files directly between paired devices in the local network",
            own_devices=True,
            devices=DEVICE_CHOICES,
        )
        self._describe(views)

    def start(self) -> None:
        # What was already there when the adapter started is no news.
        self._look(first=True)
        self._watcher = asyncio.create_task(self._watch())
        self._guard = asyncio.create_task(self._follow_security())
        threading.Thread(target=self._publish, name="onyx-transfer-events", daemon=True).start()
        self.module.start()

    async def stop(self) -> None:
        tasks = [task for task in (self._watcher, self._guard) if task]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._events.put(None)
        # Its actions still need this loop while they end.
        await asyncio.to_thread(self.module.stop)
        self.transfers.refresh()
        await self.transfers.save_soon()

    # The lock of ONYX Hub

    async def _follow_security(self) -> None:
        """Enforce what the user has decided in ONYX Hub, and tell Core what is true.

        This runs as long as the connection with the Hub is switched on, also while there is no Core: then the network
        stays closed.
        """
        remote, enforced, told = self.manager.remote, None, None
        first = FIRST_ANSWER if remote.asking else 0
        security = await asyncio.to_thread(self.module.wait_security, Security(), first)
        while True:
            try:
                if security != enforced:
                    if security.allows_network:
                        await remote.set_shut_out(security.blocked)
                        if remote.closed or not remote.managed:
                            await remote.open(managed=True)
                    else:
                        await remote.close("locked" if security.known else "unknown")
                    enforced, told = security, None
                    # What the lock has ended does not wait for an answer any more, also after a restart.
                    await self.transfers.save_soon()
                elif remote.closed and not remote.settled:
                    await remote.close(remote.reason)
                report = (remote.closed and remote.settled, remote.sessions())
                if security.known and report != told:
                    await asyncio.to_thread(self._report, security, *report)
                    told = report
            except OnyxError as error:
                log.info("ONYX Core did not take the report about the network: %s", error)
            except Exception:
                # Whatever could not be enforced is tried again. Until then, Core does not hear that it is done.
                log.exception("The lock of ONYX Hub could not be enforced completely")
                if not remote.closed and not security.allows_network:
                    remote.reason = "unknown"
            security = await asyncio.to_thread(
                self.module.wait_security, enforced or security, REPORT_INTERVAL
            )

    def _report(self, security: Security, closed: bool, sessions: int) -> None:
        self.module.report_security(security, closed=closed, sessions=sessions)

    # Between the threads

    def _run(self, work: Coroutine[Any, Any, Result]) -> Result:
        """Do something on the event loop of Transfer and translate its errors."""
        try:
            future = asyncio.run_coroutine_threadsafe(work, self.loop)
        except RuntimeError:
            work.close()
            raise Failed("closing", "ONYX Transfer is closing.") from None
        try:
            # What has been started is not cancelled. A transfer must not end up half accepted.
            return future.result(ANSWER_TIME)
        except TimeoutError:
            raise Failed("busy", "ONYX Transfer did not answer in time.") from None
        except LookupError as error:
            raise Failed("unknown_transfer", str(error)) from error
        except (OSError, RuntimeError, ValueError, sqlite3.Error) as error:
            raise Failed("refused", str(error)) from error

    def _ask(self, function: Callable[..., Result], *arguments: Any) -> Result:
        async def work() -> Result:
            return function(*arguments)

        return self._run(work())

    def _owner(self, context: Context) -> str:
        """Who is responsible, as verified by Core. No parameter can claim something else."""
        return context.caller.module_id or OPERATOR

    async def _own(self, context: Context, transfer_id: str) -> Record:
        """A transfer of the caller. The user is responsible for all of them."""
        self.transfers.refresh()
        owner = self._owner(context)
        return self.transfers.find(transfer_id, None if owner == OPERATOR else owner)

    def _info(self, transfer_id: str, viewer: str = OPERATOR) -> dict[str, Any]:
        def info() -> dict[str, Any]:
            self.transfers.refresh()
            return self.transfers.info(self.transfers.find(transfer_id, None), viewer)

        return self._ask(info)

    # Events

    async def _watch(self) -> None:
        signal = self.manager.subscribe()
        try:
            while True:
                try:
                    async with asyncio.timeout(IDLE_INTERVAL):
                        await signal.wait()
                except TimeoutError:
                    pass
                signal.clear()
                while self.transfers.handing_over:
                    await asyncio.sleep(LOOK_INTERVAL)
                try:
                    self._look()
                    await self.transfers.save_soon()
                except Exception:
                    # A mistake here must neither stop Transfer nor the following events.
                    log.exception("The state of the transfers could not be read")
                await asyncio.sleep(LOOK_INTERVAL)
        finally:
            self.manager.unsubscribe(signal)

    def _look(self, first: bool = False) -> None:
        """Compare the present state with the last one and announce the difference."""
        self.transfers.refresh()
        seen, moment = {}, time.monotonic()
        for record in self.transfers.everything():
            old, fraction, reported = self._seen.get(record.id, (None, None, 0.0))
            event = None if record.state == old else event_for(old, record.state)
            if event == "transfer_progress" or (
                record.state == old == "active" and record.fraction != fraction
            ):
                event = "transfer_progress" if moment - reported >= PROGRESS_INTERVAL else None
            if event or record.state != old:
                fraction, reported = record.fraction, moment
            seen[record.id] = (record.state, fraction, reported)
            if event and not first:
                self._announce(event, self._change(record, event))
                if event != "transfer_progress":
                    self._tell_owner(record)
        self._seen = seen
        available = self._available_devices()
        for device_id in available ^ self._available if not first else ():
            data = {"device_id": device_id, "available": device_id in available}
            self._announce("device_changed", data)
        self._available = available

    @staticmethod
    def _change(record: Record, event: str) -> dict[str, Any]:
        data: dict[str, Any] = {
            "transfer_id": record.id,
            "state": record.state,
            "direction": record.direction,
        }
        if event == "transfer_progress":
            speed = sum(part.speed for part in record.parts.values())
            data |= {"fraction": record.fraction, "speed_bps": speed}
        return data

    def _tell_owner(self, record: Record) -> None:
        """The details, only for whoever has asked for the transfer and for the user."""
        for viewer in sorted({record.owner, OPERATOR}):
            self._announce("own_transfer_changed", self.transfers.info(record, viewer), [viewer])

    def _looked(self, record: Record) -> None:
        """Now the user can decide. Nobody else hears of it, because the moment alone would tell something."""
        self._announce("own_transfer_changed", self.transfers.info(record), [OPERATOR])
        self.manager.notify()

    def _announce(self, event: str, data: dict[str, Any], to: list[str] | None = None) -> None:
        try:
            self._events.put_nowait((event, data, to))
        except queue.Full:
            log.warning("An event of the ecosystem was left out")

    def _publish(self) -> None:
        while (item := self._events.get()) is not None:
            if self.module.status != "connected":
                continue  # Whoever connects again asks for the present state.
            event, data, to = item
            try:
                self.module.publish(event, data, to=to)
            except OnyxError as error:
                log.debug("an event was not published: %s", error)

    def _available_devices(self) -> set[str]:
        found = {
            device["peer_id"]
            for device in self.manager.get_devices()
            if device["receiver_available"]
        }
        return found | set(self.manager.direct.verified)

    # What the ecosystem sees

    def _describe(self, views: list[str]) -> None:
        module, transfers = self.module, self.transfers

        for name, description in EVENTS.items():
            title = name.replace("_", " ").capitalize()
            module.event(name, CHANGE, title=title, description=description)
        module.event(
            "own_transfer_changed",
            TRANSFER,
            title="Own transfer changed",
            description="A transfer of the receiver has changed, with all details",
            private=True,
        )
        module.event(
            "transfer_progress",
            CHANGE,
            description="How far a transfer is, at most once per second",
            transient=True,
        )
        module.event(
            "approval_changed",
            CHANGE,
            description="A transfer waits for the user, or the user has answered",
        )
        device = {
            "type": "object",
            "required": ["device_id", "available"],
            "properties": {"device_id": {"type": "string"}, "available": {"type": "boolean"}},
        }
        module.event(
            "device_changed",
            device,
            title="Device changed",
            description="A device can or cannot be reached",
        )

        @module.query(title="Status", result={"type": "object"})
        def status() -> Any:
            """Version, receiver, queue and what this version can do"""
            return self._ask(self._status)

        @module.query(title="List devices", result=DEVICE_LIST)
        def list_devices() -> Any:
            """Paired and visible devices, and whether they can be reached"""
            return {"devices": self._ask(self._devices)}

        @module.query(title="Statistics", result={"type": "object"})
        def get_statistics(
            range: Annotated[
                Literal["today", "week", "month", "all"], {"title": "Period"}
            ] = "week",
        ) -> Any:
            """How much was sent and received"""
            return self._run(self._statistics(range))

        @module.query(title="Own transfers", result=TRANSFER_LIST)
        def list_transfers(context: Context) -> Any:
            """The transfers that the caller has prepared"""
            return {"transfers": self._ask(self._list, self._owner(context))}

        @module.query(title="State of a transfer", result=TRANSFER)
        def get_transfer(context: Context, transfer_id: TransferId) -> Any:
            """The state of a transfer that the caller has prepared"""
            self._run(self._own(context, transfer_id))
            return self._info(transfer_id, self._owner(context))

        details = {
            "type": "object",
            "required": ["transfer_id", "usable"],
            "properties": {
                "transfer_id": {"type": "string"},
                "usable": {"type": "boolean"},
                "files": nullable["integer"],
                "total_bytes": nullable["integer"],
            },
        }

        # Whoever may prepare a transfer does not learn what is at the paths. This is a right of its own.
        @module.query(
            title="Look at a selection", authorization="explicit", access="read_private", result=details
        )
        def inspect_transfer(context: Context, transfer_id: TransferId) -> Any:
            """Whether an own prepared transfer can be sent, and how many files and bytes it has"""
            record = self._run(self._own(context, transfer_id))
            return self._ask(transfers.details, record)

        @module.query(title="All transfers", authorization="explicit", result=TRANSFER_LIST)
        def list_all_transfers() -> Any:
            """The present transfers of everybody, with file and device names"""
            return {"transfers": self._ask(self._list, None)}

        @module.query(title="History", authorization="explicit", result={"type": "object"})
        def read_history(
            limit: Annotated[int, {"minimum": 1, "maximum": 200}] = 50,
            offset: Annotated[int, {"minimum": 0, "maximum": 10_000_000}] = 0,
            direction: Literal["any", "send", "receive"] = "any",
        ) -> Any:
            """The complete history of transfers, with file and device names"""
            return self._run(self._history(limit, offset, direction))

        # Preparing shows the user a question and changes nothing else.
        @module.command(title="Prepare files", risk="low", result=TRANSFER)
        def prepare_files(
            context: Context,
            recipients: Recipients,
            files: Annotated[
                list[FilePath], {"title": "Files", "minItems": 1, "maxItems": MAX_FILES}
            ],
        ) -> Any:
            """Prepare sending files. Nothing is sent until the user agrees"""
            return self._prepare(context, recipients, files, False, False)

        @module.command(title="Prepare a folder", risk="low", result=TRANSFER)
        def prepare_folder(
            context: Context,
            recipients: Recipients,
            folder: FolderPath,
            update: Annotated[
                bool, {"title": "Smart Folder Update", "description": "Send only what has changed"}
            ] = False,
        ) -> Any:
            """Prepare sending a folder. Nothing is sent until the user agrees"""
            return self._prepare(context, recipients, [folder], True, update)

        @module.attention
        def attention() -> Any:
            return self._ask(transfers.attention, bool(self.application and views))

        @module.command(title="Agree to a transfer", authorization="operator", result=TRANSFER)
        def approve_transfer(
            transfer_id: TransferId,
            selection: Annotated[
                str,
                {
                    "title": "Selection",
                    "description": "What the user was shown, from the question. Without it, nothing is approved",
                    "maxLength": 64,
                },
            ] = "",
        ) -> Any:
            """Agree to a prepared transfer"""
            return self._decide(transfer_id, True, selection)

        @module.command(title="Decline a transfer", authorization="operator", result=TRANSFER)
        def decline_transfer(transfer_id: TransferId) -> Any:
            """Decline a prepared transfer"""
            return self._decide(transfer_id, False)

        result = {
            "type": "object",
            "required": ["transfer_id", "state"],
            "properties": {"transfer_id": {"type": "string"}, "state": {"enum": list(STATES)}},
        }

        # The user agrees to the prepared files, so Core does not have to ask a second time. A
        # transfer is only started once, however often this is called.
        @module.job(
            title="Start a transfer",
            authorization="explicit",
            risk="medium",
            idempotent=True,
            recoverable=True,
            result=result,
        )
        def start_transfer(context: Context, transfer_id: TransferId) -> Any:
            """Start a prepared transfer once the user has agreed, and follow it to its end"""
            return self._follow(context, transfer_id)

        @module.command(title="Cancel a transfer", risk="medium", result=TRANSFER)
        def cancel_transfer(context: Context, transfer_id: TransferId) -> Any:
            """Cancel a transfer that the caller has prepared"""
            return self._control(context, transfer_id, transfers.cancel)

        @module.command(title="Pause a transfer", risk="low", result=TRANSFER)
        def pause_transfer(context: Context, transfer_id: TransferId) -> Any:
            """Pause a transfer that the caller has prepared"""
            return self._control(context, transfer_id, transfers.pause)

        @module.command(title="Resume a transfer", risk="low", result=TRANSFER)
        def resume_transfer(context: Context, transfer_id: TransferId) -> Any:
            """Resume a transfer that the caller has prepared"""
            return self._control(context, transfer_id, transfers.resume)

        @module.command(
            title="Control any transfer", authorization="explicit", risk="medium", result=TRANSFER
        )
        def manage_any_transfer(
            context: Context,
            transfer_id: TransferId,
            operation: Literal["cancel", "pause", "resume"],
        ) -> Any:
            """Cancel, pause or resume a transfer of anybody"""
            return self._control(context, transfer_id, getattr(transfers, operation), anybody=True)

        open_action = None
        if self.application:
            open_action = "open"
            if views:
                View = Annotated[Literal[tuple(views)], {"title": "View"}]  # type: ignore[valid-type]

                def open_view(view: View = views[0]) -> None:  # type: ignore[valid-type]
                    self._open(["--view", str(view)])

                # The names of the views are only known here, not to the module as a whole.
                open_view.__annotations__ = {"view": View, "return": None}
                module.command(
                    name="open", title="Open", description="Show a view of ONYX Transfer"
                )(open_view)
            else:
                module.command(
                    name="open", title="Open", description="Show the window of ONYX Transfer"
                )(lambda: self._open([]))
            # Nobody but the user starts it. ONYX Hub does this when the user connects or opens it.
            module.launch("manual", PROGRAM, independent=True)
        module.interface("desktop", open_action, icon="transfer")

    # Queries

    def _status(self) -> dict[str, Any]:
        self.transfers.refresh()
        records = list(self.transfers.everything())
        count = {
            state: sum(record.state == state for record in records)
            for state in (*UNFINISHED, WAITING)
        }
        waiting = sum(
            request["status"] == "pending" for request in self.manager.pending_requests.values()
        )
        return {
            "version": self.app_version,
            "device_name": self.manager.settings["device_name"],
            "receiver": self.manager.receiver.snapshot()["status"],
            "queue": {
                **count,
                # Somebody wants to send something here. Only Transfer itself can accept it.
                "incoming_requests": waiting,
                "parallel_transfers": self.manager.settings["max_outgoing_sessions"],
            },
            "capabilities": [
                "send_files",
                "send_folder",
                "folder_update",
                "several_devices",
                "pause",
                "resume",
                "history",
                "statistics",
                *(["open"] if self.application else []),
            ],
        }

    def _devices(self) -> list[dict[str, Any]]:
        manager, available = self.manager, self._available_devices()
        devices = {}
        for device_id in manager.profiles.names:
            devices[device_id] = {
                "device_id": device_id,
                "name": self.transfers.name(device_id),
                "trusted": True,
                "available": device_id in available,
                "last_seen": milliseconds(manager.profiles.get(device_id)["last_seen"]) or None,
            }
        for device in manager.get_devices():
            seen = milliseconds(device["last_seen"])
            entry = devices.setdefault(
                device["peer_id"],
                {
                    "device_id": device["peer_id"],
                    # The name of an unknown device is what it says about itself.
                    "name": device["name"],
                    "trusted": False,
                    "available": device["receiver_available"],
                },
            )
            entry["last_seen"] = max(entry.get("last_seen") or 0, seen)
        order = lambda device: (not device["trusted"], not device["available"], device["name"])
        return sorted(devices.values(), key=order)

    async def _statistics(self, period: str) -> dict[str, Any]:
        result = await asyncio.to_thread(
            transfer_statistics.get_statistics, self.manager.database, period
        )
        totals = result["totals"]
        return {
            "period": period,
            "sent_bytes": totals["sent"],
            "received_bytes": totals["received"],
            "files_sent": totals["files_sent"],
            "completed": totals["completed"],
            "failed": totals["failed"],
            "cancelled": totals["cancelled"],
            "average_bps": totals["average_bps"],
        }

    def _list(self, owner: str | None) -> list[dict[str, Any]]:
        self.transfers.refresh()
        records = [
            record
            for record in self.transfers.everything()
            if owner is None or (record.owner == owner and record.id in self.transfers.records)
        ]
        records.sort(key=lambda record: record.created_at, reverse=True)
        return [self.transfers.info(record, owner or OPERATOR) for record in records]

    async def _history(self, limit: int, offset: int, direction: str) -> dict[str, Any]:
        filters = {} if direction == "any" else {"direction": direction}
        page = await self.manager.get_history(limit, offset, **filters)
        # Neither the path of a file nor the address of a device belongs in an overview.
        items = [
            {
                "title": item["filename"],
                "direction": item["direction"],
                "state": item["status"],
                "device_id": item["peer_id"],
                "device_name": item["peer_name"] or "Unknown device",
                "total_bytes": item["total_bytes"],
                "files": item["file_count"],
                "started_at": milliseconds(item["started_at"]),
                "finished_at": milliseconds(item["finished_at"]) or None,
            }
            for item in page["items"]
        ]
        return {"items": items, "total": page["total"], "limit": limit, "offset": offset}

    # Commands

    def _prepare(
        self, context: Context, recipients: list[str], paths: list[str], folder: bool, update: bool
    ) -> dict[str, Any]:
        owner = self._owner(context)
        record = self._run(self.transfers.prepare(owner, recipients, paths, folder, update))
        self._announce("approval_changed", self._change(record, "approval_changed"))
        self._ask(self._tell_owner, record)
        return self._info(record.id, owner)

    async def decide(self, transfer_id: str, agree: bool, selection: str | None = None) -> None:
        """The answer of the user, from ONYX Hub or from the window of Transfer."""
        if agree:
            record = await self.transfers.approve(transfer_id, selection)
        else:
            record = self.transfers.decline(transfer_id)
        self._announce("approval_changed", self._change(record, "approval_changed"))
        self._tell_owner(record)

    def _decide(
        self, transfer_id: str, agree: bool, selection: str | None = None
    ) -> dict[str, Any]:
        self._run(self.decide(transfer_id, agree, selection))
        return self._info(transfer_id)

    def _control(
        self,
        context: Context,
        transfer_id: str,
        operation: Callable[..., Coroutine[Any, Any, None]],
        anybody: bool = False,
    ) -> dict[str, Any]:
        owner = self._owner(context)

        async def control() -> bool:
            if anybody:
                self.transfers.refresh()
                record = self.transfers.find(transfer_id, None)
            else:
                record = await self._own(context, transfer_id)
            waited = record.state in DRAFT
            if operation == self.transfers.resume:
                await operation(record, owner == OPERATOR)
            else:
                await operation(record)
            return waited and record.state not in DRAFT

        if self._run(control()):
            data = {"transfer_id": transfer_id, "state": "cancelled", "direction": "send"}
            self._announce("approval_changed", data)
        return self._info(transfer_id, OPERATOR if anybody else owner)

    def _follow(self, context: Context, transfer_id: str) -> dict[str, Any]:
        """Wait for the user, start the transfer once and report how it goes.

        The job only watches: the transfer goes on if the connection to Core ends, and so does this
        function. Core asks for its end when it is back. The caller can also call this action again
        and gets a new job for the same transfer.
        """
        self._run(self._own(context, transfer_id))
        try:
            while True:
                info = self._info(transfer_id)
                state = info["state"]
                if state == APPROVED:
                    self._run(self._launch(transfer_id))
                    continue
                if state not in (*UNFINISHED, WAITING):
                    break
                context.progress(info["fraction"] if state != WAITING else None, describe(info))
                context.sleep(LOOK_INTERVAL)
        except Cancelled:
            if not context.disconnected:
                # The caller or the user has cancelled the job, which stands for the transfer.
                self._cancel_quietly(context, transfer_id)
            raise
        if state == "completed":
            return {"transfer_id": transfer_id, "state": state}
        if state == "cancelled":
            raise Cancelled("The transfer was cancelled.")
        # Core keeps the result of a job. The reason can contain names, so only the owner gets it.
        message = f"The transfer was {state}." if state in ENDS else f"The request was {state}."
        raise Failed(state, message + " get_transfer tells more.")

    async def _launch(self, transfer_id: str) -> None:
        await self.transfers.launch(self.transfers.find(transfer_id, None))

    def _cancel_quietly(self, context: Context, transfer_id: str) -> None:
        try:
            self._control(context, transfer_id, self.transfers.cancel)
        except Failed as error:
            log.info("a transfer could not be cancelled: %s", error)

    def _open(self, options: list[str]) -> None:
        """Start the application again. The running one notices this and shows its window."""
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            subprocess.Popen(
                [*self.application, *options],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=flags,
            )
        except OSError as error:
            raise Failed("not_started", "ONYX Transfer could not be opened.") from error


def event_for(old: str | None, new: str) -> str | None:
    if new == "active":
        return "transfer_resumed" if old in ("paused", "interrupted") else "transfer_started"
    if new == "queued":
        return "transfer_resumed" if old in ("paused", "interrupted") else "transfer_queued"
    if new == "interrupted":
        return "transfer_failed"
    event = f"transfer_{new}"
    if new == "cancelled" and old in (None, *DRAFT):
        return None
    return event if event in EVENTS else None


def describe(info: dict[str, Any]) -> str:
    """The progress of a job is visible to the user and kept by Core, so it names no file."""
    if info["state"] == WAITING:
        return "Waiting for the user to agree"
    if info["state"] == "active":
        return "Waiting for the receiver" if info["waiting_for_receiver"] else "Sending"
    return "Paused" if info["state"] == "paused" else "Waiting for the device"
