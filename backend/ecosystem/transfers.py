"""What the ecosystem knows about transfers, on top of an unchanged ``EngineManager``.

Transfer stays the only source of truth: this file reads the state of its manager and calls the
same methods as its own interface. It adds what Transfer does not have: who has asked for a
transfer, whether the user has agreed, and one ID that survives a pause.

Everything here runs on the event loop of Transfer. Nothing here needs a lock.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import sqlite3
import time
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from onyx_sdk import Attention, Choice, Failed

from ..remote_access import RemoteAccessClosedError
from ..security import DeviceSecurity
from ..selection import CHANGED, Source, Unusable, is_unchanged, look, visible

log = logging.getLogger(__name__)

# The states before Transfer knows anything about a transfer.
WAITING, APPROVED = "waiting_for_approval", "approved"
DRAFT = (WAITING, APPROVED)
UNFINISHED = ("active", "queued", "paused")
# If several devices end differently, the first of these counts.
ENDS = ("failed", "interrupted", "cancelled", "completed")
STATES = (*DRAFT, *UNFINISHED, *ENDS, "declined", "expired")

MAX_FILES, MAX_RECIPIENTS = 256, 32
MAX_DRAFTS, MAX_DRAFTS_PER_OWNER = 64, 8
# Finished transfers that their owner can still ask about, and for how long.
MAX_RECORDS = 200
RECORD_TIME = 30 * 24 * 60 * 60
APPROVAL_TIME = 30 * 60
START_TIME = 60 * 60
# What ONYX Hub shows completely. For anything longer, the user has to look at it in the window of Transfer.
SHOWN_FILES, SHOWN_TEXT = 24, 4000
# What stays on the disk of a transfer and of its parts: who has asked, for which device, that the user has agreed, and how
# it has ended. No name of a file, no path and no message.
SAVED = ("id", "owner", "state", "recipients", "created_at", "launched", "finished_at", "replaced", "keys", "consent")
SAVED_PART = ("id", "device_id", "direction", "state", "resume_key", "continues", "was_paused", "since")
LOOKING = "looking"
OPERATOR = "operator"


def now() -> int:
    return int(time.time() * 1000)


@dataclass
class Part:
    """One task of Transfer: files to one device, or one session from a device."""

    id: str
    device_id: str | None
    direction: str = "send"
    state: str = "queued"
    title: str = ""
    files: int | None = None
    total: int = 0
    done: int = 0
    # The bytes of files that are complete. They stay when the rest continues as another task.
    settled: int = 0
    speed: float = 0.0
    eta: float | None = None
    waiting_for_receiver: bool = False
    can_pause: bool = False
    resume_key: str | None = None
    # Whether the task continues an earlier one. Otherwise it sends the rest of a paused session.
    continues: bool = True
    # Whether the session was paused, and the names of the files that it had sent.
    was_paused: bool = False
    sent: tuple[str, ...] = ()
    error: str | None = None
    since: int = 0
    paths: tuple[str, ...] = ()
    sessions: tuple[str, ...] = ()


@dataclass
class Record:
    """A transfer of the ecosystem, which can go to several devices."""

    id: str
    owner: str
    state: str
    recipients: list[str]
    title: str
    files: int | None
    total: int | None
    created_at: int
    direction: str = "send"
    launched: bool = False
    expires_at: int | None = None
    finished_at: int | None = None
    error: str | None = None
    settled: int = 0
    parts: dict[str, Part] = field(default_factory=dict)
    # Tasks whose rest continues as another one, and the keys that connect them.
    replaced: list[str] = field(default_factory=list)
    keys: list[str] = field(default_factory=list)
    sources: list[Source] = field(default_factory=list)
    update: bool = False
    # Why the selection cannot be sent, or `looking` as long as nobody has looked at it. Only the user learns this.
    problem: str | None = None
    # When the user has agreed, and to which selection.
    consent: dict[str, Any] | None = None

    @property
    def done(self) -> int:
        return self.settled + sum(part.done for part in self.parts.values())

    @property
    def fraction(self) -> float | None:
        if self.state == "completed":
            return 1.0
        total = self.total or sum(part.total for part in self.parts.values())
        return min(self.done / total, 1.0) if total else None

    def settle(self) -> None:
        """Take the state from the parts."""
        states = {part.state for part in self.parts.values()}
        if not states:
            return
        self.state = next(state for state in (*UNFINISHED, *ENDS) if state in states)
        self.error = next((part.error for part in self.parts.values() if part.error), None)
        if self.state in ENDS:
            self.finished_at = self.finished_at or now()
        else:
            self.finished_at = None


def observe(manager: Any) -> dict[str, Part]:
    """All transfers that Transfer lists at the moment, by task or incoming session."""
    parts: dict[str, Part] = {}
    for task in [*manager.queue.returned, *manager.queue.tasks]:
        parts[task["id"]] = Part(
            task["id"],
            task["peer_id"],
            state="paused" if task["state"] == "paused" else "queued",
            title=task["filename"],
            files=task["file_count"],
            resume_key=task["resume_key"],
            continues=task["kind"] == "resume",
            since=milliseconds(task["created_at"]),
            paths=tuple(task["paths"]),
        )
    for job in manager.jobs.values():
        if job["kind"] != "send" or job["id"] in parts:
            continue
        running = manager.queue.running.get(job["id"])
        parts[job["id"]] = Part(
            job["id"],
            job.get("peer_id"),
            state=job_state(job, job["id"] in manager.processes),
            title=(running or {}).get("filename") or job.get("filename") or "",
            resume_key=job.get("resume_key"),
            continues=running is None or running["kind"] == "resume",
            error=job["error"],
            since=milliseconds(job["started_at"]),
            was_paused=job["status"] == "paused",
        )
    transfers: dict[str, list[dict[str, Any]]] = {}
    for transfer in manager.transfer_manager.transfers.values():
        outgoing = transfer["direction"] == "send"
        # The entries of the history have no field for their task, but are named after it.
        key = transfer["id"].partition(":")[0] if outgoing else transfer.get("session_id")
        transfers.setdefault(key or transfer["id"], []).append(transfer)
    for key, entries in transfers.items():
        first = entries[0]
        part = parts.get(key)
        if part is None:
            part = parts[key] = Part(
                key,
                first.get("peer_id"),
                direction=first["direction"],
                state="completed",
                since=milliseconds(first["started_at"]),
            )
        elif part.state == "queued" and not part.sessions:
            # The task waits for its device again. What an earlier attempt has shown is over.
            continue
        add_transfers(part, entries)
    for key, session in manager.sessions.items():
        part = parts.get(session["job_id"] if session["direction"] == "send" else key)
        if part is not None:
            part.sessions += (key,)
            part.can_pause |= session["can_pause"]
            part.waiting_for_receiver |= session["awaiting_receiver"]
    for key in [key for key, part in parts.items() if part.state == "continued"]:
        del parts[key]
    return parts


def job_state(job: dict[str, Any], runs: bool) -> str:
    if runs or job["finished_at"] is None:
        return "active"
    if job["status"] == "stopped":
        return "cancelled" if job.get("cancel_requested") else "interrupted"
    # A paused job without a paused file has been continued or its files have their own task.
    return "continued" if job["status"] == "paused" else str(job["status"])


def add_transfers(part: Part, entries: list[dict[str, Any]]) -> None:
    states = {entry["status"] for entry in entries}
    if part.state != "active" or "active" in states:
        order = ("active", "paused", "failed", "interrupted", "cancelled")
        if state := next((state for state in order if state in states), None):
            part.state = state
        elif part.state == "continued":
            part.state = "completed"
    names = [entry["filename"] for entry in entries]
    part.title = part.title or (names[0] if len(names) == 1 else f"{len(names)} files")
    part.files = sum(entry["file_count"] or 1 for entry in entries)
    part.total = sum(entry["total_bytes"] for entry in entries)
    part.done = sum(entry["transferred_bytes"] or 0 for entry in entries)
    complete = [entry for entry in entries if entry["status"] == "completed"]
    part.settled = sum(entry["total_bytes"] for entry in complete)
    part.sent = tuple(entry["filename"] for entry in complete)
    for entry in entries:
        if entry["status"] == "active":
            part.speed += entry["speed_bps"] or 0.0
            part.eta = entry["eta_seconds"]
            part.waiting_for_receiver |= bool(entry["awaiting_receiver"])
        elif entry["status"] in ("paused", "interrupted"):
            part.resume_key = entry["resume_key"] or part.resume_key
        part.error = part.error or entry["error"]


def milliseconds(text: str | None) -> int:
    return int(datetime.fromisoformat(text).timestamp() * 1000) if text else 0


class Transfers:
    """The transfers of the ecosystem and the way from a request to a transfer."""

    def __init__(self, manager: Any, path: Path):
        self.manager = manager
        self.path = path
        self.records: dict[str, Record] = {}
        # Transfers that nobody of the ecosystem has started.
        self.others: dict[str, Record] = {}
        # While a transfer is handed over, its new tasks do not have their owner yet.
        self.handing_over = 0
        self._saved = ""
        # The looks at new requests that are still going on, and what happens after each.
        self.looking: set[asyncio.Task[None]] = set()
        self.looked: Callable[[Record], None] = lambda record: None

    # State

    async def restore(self) -> None:
        """Read what the last run has left and compare it with what Transfer says."""
        for saved in await asyncio.to_thread(self._load):
            parts = {
                part["id"]: Part(**{name: part[name] for name in SAVED_PART if name in part})
                for part in saved["parts"]
            }
            known = {name: saved[name] for name in SAVED if name in saved}
            record = Record(**known, title="", files=None, total=None, parts=parts)
            self.records[record.id] = record
        self.refresh()
        listed = observe(self.manager)
        for record in self.records.values():
            for part in record.parts.values():
                if part.state in UNFINISHED and part.id not in listed:
                    await self._recall(part)
            if record.launched and not record.parts:
                # Transfer ended between the decision and the first task.
                record.state = "interrupted"
                record.error = "ONYX Transfer was closed before the transfer was confirmed."
                record.finished_at = now()
            record.settle()
        await self.save_soon()

    async def _recall(self, part: Part) -> None:
        """Nothing is sent again here: a transfer with an unknown end counts as interrupted."""
        try:
            attempts = await asyncio.to_thread(self.manager.database.attempts, part.id)
        except (sqlite3.Error, OSError):
            attempts = []
        states = {attempt["status"] for attempt in attempts}
        part.state = "completed" if states == {"completed"} else "interrupted"
        part.speed, part.eta, part.sessions, part.can_pause = 0.0, None, (), False
        if part.state == "interrupted":
            part.error = "ONYX Transfer was closed before the end."

    def refresh(self) -> None:
        """Take over the present state of Transfer."""
        live = observe(self.manager)
        taken: set[str] = set()
        for record in self.records.values():
            if record.launched:
                self._update(record, live, taken)
                taken.update(record.parts, record.replaced)
            elif record.state in DRAFT and record.expires_at and record.expires_at < now():
                self._end(record, "expired")
        others = {}
        for key, part in live.items():
            if key not in taken:
                record = Record(
                    f"trf_{key.replace(':', '_')}",
                    OPERATOR,
                    part.state,
                    [part.device_id] if part.device_id else [],
                    part.title,
                    part.files,
                    part.total or None,
                    part.since,
                    direction=part.direction,
                    launched=True,
                    parts={key: part},
                )
                known = self.others.get(record.id)
                record.finished_at = known.finished_at if known else None
                record.settle()
                others[record.id] = record
        self.others = others

    def _update(self, record: Record, live: dict[str, Part], taken: set[str]) -> None:
        for key, known in list(record.parts.items()):
            if part := live.get(key):
                part.resume_key = part.resume_key or known.resume_key
                part.title = part.title or known.title
                record.parts[key] = part
                if part.resume_key and part.resume_key not in record.keys:
                    record.keys.append(part.resume_key)
        for key, part in live.items():
            if key in record.parts or key in record.replaced or key in taken:
                continue
            if part.direction == "send" and self._belongs(record, part):
                record.parts[key] = part
                if part.continues:
                    self._replace(record, part)
        record.settle()

    @staticmethod
    def _belongs(record: Record, part: Part) -> bool:
        """Whether a task is what a pause or an interruption has left of this transfer."""
        if part.resume_key:
            return part.resume_key in record.keys
        # A session that was paused between two files leaves no key. Its rest is recognised by the
        # files: exactly those that this session has not sent. When in doubt, it is not ours.
        return part.state == "paused" and any(
            old.was_paused
            and old.device_id == part.device_id
            and set(part.paths)
            == {s.path for s in record.sources if Path(s.path).name not in old.sent}
            for old in record.parts.values()
        )

    @staticmethod
    def _replace(record: Record, part: Part) -> None:
        for key, old in list(record.parts.items()):
            if key != part.id and old.resume_key == part.resume_key and old.state != "active":
                if old.paths:
                    continue  # Its files have not been started and stay a task of their own.
                record.settled += old.settled
                record.replaced.append(key)
                del record.parts[key]

    def everything(self) -> Iterator[Record]:
        yield from self.records.values()
        yield from self.others.values()

    def find(self, transfer_id: str, owner: str | None) -> Record:
        """A transfer of this owner, or any transfer if there is no owner to respect."""
        record = self.records.get(transfer_id)
        if record is None and owner is None:
            record = self.others.get(transfer_id)
        if record is None or (owner is not None and record.owner != owner):
            # Whether the transfer of somebody else exists is no business of the caller.
            raise Failed("unknown_transfer", "The transfer does not exist.")
        return record

    # From a request to a transfer

    async def prepare(
        self, owner: str, recipients: list[str], paths: list[str], folder: bool, update: bool
    ) -> Record:
        """Note a request. What is at the paths is looked up for the user, and never told to a module."""
        recipients = list(dict.fromkeys(recipients))
        if not recipients or len(recipients) > MAX_RECIPIENTS:
            raise Failed("invalid_recipients", f"Name 1 to {MAX_RECIPIENTS} devices.")
        for device_id in recipients:
            if device_id not in self.manager.profiles.names:
                raise Failed("unknown_device", "A device is not paired with this one.")
        if not paths or len(paths) > MAX_FILES:
            raise Failed("invalid_files", f"Name 1 to {MAX_FILES} files.")
        if not all(Path(path).is_absolute() for path in paths):
            raise Failed("invalid_files", "Every path must be absolute.")
        self._require_open()
        self.refresh()
        drafts = [record for record in self.records.values() if record.state in DRAFT]
        own = sum(record.owner == owner for record in drafts)
        if len(drafts) >= MAX_DRAFTS or own >= MAX_DRAFTS_PER_OWNER:
            raise Failed("too_many_requests", "Too many transfers wait for the user.")
        record = Record(
            f"trf_{uuid.uuid4().hex}",
            owner,
            WAITING,
            recipients,
            "",
            None,
            None,
            now(),
            expires_at=now() + APPROVAL_TIME * 1000,
            update=update,
            problem=LOOKING,
        )
        self.records[record.id] = record
        self._forget()
        looking = asyncio.create_task(self._look(record, paths, folder))
        self.looking.add(looking)
        looking.add_done_callback(self.looking.discard)
        if owner == OPERATOR:
            # The user may know what is on the own computer.
            await looking
            if record.problem:
                del self.records[record.id]
                raise Failed("invalid_files", record.problem)
        return record

    async def _look(self, record: Record, paths: list[str], folder: bool) -> None:
        try:
            sources = await asyncio.to_thread(look, paths, folder)
        except Unusable as error:
            record.problem = str(error)
        except Exception:
            log.exception("A prepared transfer could not be looked at")
            record.problem = "ONYX Transfer could not look at this selection."
        else:
            if record.state in DRAFT:
                names = [Path(source.path).name for source in sources]
                record.sources, record.problem = sources, None
                record.title = names[0] if len(names) == 1 else f"{names[0]} and {len(names) - 1} more"
                record.files = sum(len(source.items) for source in sources)
                record.total = sum(source.size for source in sources) * len(record.recipients)
        self.looked(record)

    def selection(self, record: Record) -> str:
        """A name for exactly what the user is shown: the files, and the devices with their names."""
        shown = [
            record.id,
            [(device_id, self.name(device_id)) for device_id in record.recipients],
            [(source.path, source.seal) for source in record.sources],
            record.update,
        ]
        return hashlib.sha256(json.dumps(shown).encode()).hexdigest()

    async def approve(self, transfer_id: str, selection: str | None) -> Record:
        """The user agrees to what was shown. Only the module that has asked can then start the transfer."""
        self._require_open()
        record = self._waiting(transfer_id)
        if record.problem or not record.sources:
            raise Failed("cannot_send", "This selection cannot be sent.")
        if selection != self.selection(record):
            raise Failed("not_shown", "The request has changed since it was shown. Look at it again.")
        record.state = APPROVED
        record.consent = {"at": now(), "selection": selection}
        record.expires_at = now() + START_TIME * 1000
        if record.owner == OPERATOR:
            await self.launch(record)
        return record

    def decline(self, transfer_id: str) -> Record:
        """The user can say no at any time, also while nobody knows yet what the request is about."""
        record = self._waiting(transfer_id, looked=False)
        self._end(record, "declined")
        return record

    def revoke_consents(self) -> None:
        """A lock ends every question and every answer. What had already started goes on only if the user wants it."""
        for record in self.records.values():
            if record.state in DRAFT:
                self._end(record, "cancelled", "All remote access was locked.")
            elif record.state not in (*ENDS, "declined", "expired") or record.state == "interrupted":
                record.consent = None

    def _waiting(self, transfer_id: str, looked: bool = True) -> Record:
        self.refresh()
        record = self.records.get(transfer_id)
        if record is None or record.state != WAITING or (looked and record.problem == LOOKING):
            raise Failed("not_waiting", "The transfer does not wait for an answer any more.")
        return record

    def _require_open(self) -> None:
        try:
            self.manager.remote.require_open()
        except RemoteAccessClosedError as error:
            raise Failed("locked", str(error)) from error

    async def launch(self, record: Record) -> None:
        """Give an approved transfer to Transfer. A transfer is never started a second time."""
        if record.launched or record.state != APPROVED:
            return
        self._require_open()
        # Saved before anything is sent: after a crash, nobody can tell whether it was.
        record.launched, record.state, record.expires_at = True, "queued", None
        try:
            await self.save()
        except OSError as error:
            log.exception("A transfer was not started, because it could not be recorded")
            record.launched = False
            message = "ONYX Transfer could not record the transfer, so nothing was sent."
            self._end(record, "failed", message)
            raise Failed("not_saved", message) from error
        same = await asyncio.to_thread(
            lambda: all(is_unchanged(source.path, source.seal) for source in record.sources)
        )
        if not same:
            self._end(record, "failed", CHANGED)
            await self.save_soon()
            return
        paths = [[s.path for s in record.sources if s.is_folder is kind] for kind in (False, True)]
        self.handing_over += 1
        try:
            tasks, _ = await self.manager.send(
                record.recipients, paths[0], paths[1], update=record.update,
                agreed={source.path: source.seal for source in record.sources},
            )
        except (OSError, RuntimeError, ValueError, sqlite3.Error) as error:
            self._end(record, "failed", str(error))
        else:
            for number, task_id in enumerate(tasks):
                device = record.recipients[number * len(record.recipients) // len(tasks)]
                record.parts[task_id] = Part(task_id, device, title=record.title)
            self.refresh()
        finally:
            self.handing_over -= 1
        await self.save_soon()

    def _end(self, record: Record, state: str, error: str | None = None) -> None:
        record.state, record.error, record.finished_at = state, error, now()
        if not record.launched:
            record.expires_at, record.sources = None, []

    # Control

    async def cancel(self, record: Record) -> None:
        if record.state in DRAFT:
            self._end(record, "cancelled")
            return
        self._must_be(record, *UNFINISHED)
        for part in list(record.parts.values()):
            try:
                await self._cancel(part)
            except LookupError:
                continue  # It has just ended or changed its place. `refresh` finds out.
        self.refresh()

    async def _cancel(self, part: Part) -> None:
        manager = self.manager
        if any(task["id"] == part.id for task in [*manager.queue.returned, *manager.queue.tasks]):
            await manager.remove_queued(part.id)
        elif part.state == "active":
            if part.direction == "send" and (job := manager.jobs.get(part.id)):
                # From now on, the transfer does not return to the queue.
                job["cancel_requested"] = True
                if not part.sessions:
                    # The engine is still connecting.
                    await manager.stop_job(part.id)
            for session in part.sessions:
                try:
                    await manager.cancel_session(session)
                except ValueError:
                    continue
        elif part.state == "paused" and part.resume_key:
            await manager.discard_transfer(part.resume_key)

    async def pause(self, record: Record) -> None:
        self._must_be(record, "active")
        sessions = [
            session
            for part in record.parts.values()
            if part.state == "active" and part.can_pause
            for session in part.sessions
        ]
        if not sessions:
            raise Failed("cannot_pause", "Only a transfer that sends data can be paused.")
        for session in sessions:
            await self.manager.pause_session(session)

    async def resume(self, record: Record, by_user: bool) -> None:
        self._must_be(record, "paused", "interrupted")
        if record.owner != OPERATOR and record.consent is None:
            if not by_user:
                message = "All remote access was locked in the meantime, so only the user can resume this transfer."
                raise Failed("not_approved", message)
            record.consent = {"at": now(), "selection": None}
        keys, rest = [], []
        for part in record.parts.values():
            if part.state not in ("paused", "interrupted"):
                continue
            if part.resume_key and part.resume_key in self.manager.resume_entries:
                if part.resume_key not in keys:
                    keys.append(part.resume_key)
            elif part.state == "paused":
                rest.append(part.id)
        if not keys and not rest:
            raise Failed("cannot_resume", "Nothing is left that could be resumed.")
        for key in keys:
            await self.manager.resume_transfer(key)
        for task_id in rest:
            try:
                await self.manager.resume_queued(task_id)
            except (LookupError, RuntimeError):
                continue  # Resuming the paused file has already released it.
        self.refresh()

    @staticmethod
    def _must_be(record: Record, *states: str) -> None:
        if record.state not in states:
            message = f"The transfer is {record.state.replace('_', ' ')}."
            raise Failed("wrong_state", message)

    # Description

    def info(self, record: Record, viewer: str = OPERATOR) -> dict[str, Any]:
        """What the viewer may know. A module learns nothing about the files before the user has agreed.

        Otherwise a module without any access to files could ask Transfer what is on the computer.
        """
        parts = list(record.parts.values())
        is_veiled = viewer != OPERATOR and not record.launched and record.state != APPROVED
        titles = [part.title for part in parts if part.title]
        title = record.title or (titles[0] if titles else "")
        states = {part.device_id: part.state for part in parts}
        etas = [part.eta for part in parts if part.state == "active" and part.eta is not None]
        resumable = [
            part
            for part in parts
            if part.state == "paused"
            or (part.state == "interrupted" and part.resume_key in self.manager.resume_entries)
        ]
        return {
            "transfer_id": record.id,
            "state": record.state,
            "direction": record.direction,
            "title": "Transfer" if is_veiled or not title else title,
            "files": None if is_veiled else record.files,
            "devices": [
                {
                    "device_id": device_id,
                    "name": self.name(device_id),
                    "state": states.get(device_id, record.state),
                }
                for device_id in record.recipients
            ],
            "total_bytes": None if is_veiled else record.total,
            "done_bytes": record.done,
            "fraction": record.fraction,
            "speed_bps": sum(part.speed for part in parts if part.state == "active"),
            "eta_seconds": max(etas) if etas else None,
            "waiting_for_receiver": any(part.waiting_for_receiver for part in parts),
            "can_pause": any(part.can_pause for part in parts if part.state == "active"),
            "can_resume": bool(resumable),
            "created_at": record.created_at,
            "finished_at": record.finished_at,
            "error": None if is_veiled else record.error,
        }

    def details(self, record: Record) -> dict[str, Any]:
        """How much an own request covers, for a module that the user lets look at this."""
        return {
            "transfer_id": record.id,
            "usable": record.problem is None,
            "files": record.files,
            "total_bytes": record.total,
        }

    def name(self, device_id: str) -> str:
        return self.manager.profiles.label(device_id) or "Unknown device"

    def recipients(self, record: Record) -> list[str]:
        """The names of the devices. If two have the same one, the beginning of their identity tells them apart."""
        every = [self.name(device_id) for device_id in self.manager.profiles.names]
        return [
            visible(name) if every.count(name) < 2 else f"{visible(name)} ({device_id[:12]})"
            for device_id in record.recipients
            for name in (self.name(device_id),)
        ]

    def waiting(self) -> list[str]:
        """The questions that wait for the user. The window asks for the rest when this changes."""
        return [
            record.id
            for record in self.records.values()
            if record.state == WAITING and record.problem != LOOKING and (record.expires_at or 0) > now()
        ]

    def files(self, transfer_id: str, first: int, count: int) -> dict[str, Any]:
        """A part of the complete list of a question, for the window of Transfer. A folder can have 20,000 files."""
        listed = self._listed(self._waiting(transfer_id))
        return {
            "total": len(listed),
            "items": [{"path": path, "bytes": size} for path, size in listed[first : first + count]],
        }

    @staticmethod
    def _listed(record: Record) -> list[tuple[str, int]]:
        """Everything that a transfer sends: files with their whole path, and the contents of a folder below it."""
        return [
            (visible(item.name if source.is_folder else source.path), item.size)
            for source in record.sources
            for item in source.items
        ]

    def requests(self) -> list[dict[str, Any]]:
        """The questions that wait for the user, for the window of Transfer. `files` has everything that they are about."""
        self.refresh()
        return [
            {
                "id": record.id,
                "requested_by": None if record.owner == OPERATOR else record.owner,
                "recipients": self.recipients(record),
                "selection": None if record.problem else self.selection(record),
                "problem": record.problem,
                "update": record.update,
                "sources": [
                    {"path": visible(source.path), "is_folder": source.is_folder} for source in record.sources
                ],
                "file_count": len(self._listed(record)),
                "total_bytes": (record.total or 0) // len(record.recipients),
                "created_at": record.created_at,
                "expires_at": record.expires_at,
            }
            for record in self.records.values()
            if record.state == WAITING and record.problem != LOOKING
        ]

    def attention(self, can_open: bool) -> list[Attention]:
        """What the user has to decide, with everything that will leave this computer.

        If that is too much for ONYX Hub, the user cannot agree there. A list with the end cut off would hide what is sent.
        """
        items = []
        for request in self.requests():
            names = ", ".join(request["recipients"])
            sources, choice = request["sources"], {"transfer_id": request["id"]}
            facts, choices = {"To": names}, []
            detail = ""
            if request["problem"]:
                title = f"A request to send something to {names} cannot be carried out"
                detail = request["problem"]
            else:
                is_folder = sources[0]["is_folder"]
                files = [path for path, _ in self._listed(self.records[request["id"]])]
                paths = [source["path"] for source in sources]
                everything = [*paths, *files] if is_folder else paths
                fits = len(everything) <= SHOWN_FILES and sum(map(len, everything)) <= SHOWN_TEXT
                title = f"Send {visible(self.records[request['id']].title)} to {names}?"
                facts["Folder" if is_folder else "Files"] = "\n".join(paths) if fits or is_folder else ""
                if is_folder:
                    facts["Contents"] = "\n".join(files) if fits else ""
                facts["Size"] = f"{count_text(len(files))}, {size_text(request['total_bytes'])}"
                facts = {label: value for label, value in facts.items() if value}
                if fits:
                    agree = choice | {"selection": request["selection"]}
                    choices.append(Choice("Send", "approve_transfer", agree, "primary"))
                else:
                    detail = (
                        f"This is too much to show here: {count_text(len(files))}. Look at the complete list in ONYX Transfer. "
                        "You can only agree there."
                    )
                    if can_open:
                        choices.append(Choice("Look at it", "open", {"view": "transfer"}, "primary"))
            choices.append(Choice("Decline", "decline_transfer", choice, "plain"))
            items.append(
                Attention(
                    id=request["id"],
                    title=title,
                    detail=detail,
                    since=request["created_at"],
                    until=request["expires_at"],
                    requested_by=request["requested_by"],
                    facts=facts,
                    choices=choices,
                )
            )
        return items

    # Storage

    def _load(self) -> list[dict[str, Any]]:
        try:
            content = json.loads(self.path.read_text("utf-8"))
            if content["version"] == 1:
                # It also had names of files. They are left out here, and are gone with the next `save`. Without the
                # answer of the user, nothing was started.
                for transfer in content["transfers"]:
                    transfer["consent"] = {"at": transfer["created_at"], "selection": None}
            return list(content["transfers"]) if content["version"] in (1, 2) else []
        except FileNotFoundError:
            return []
        except (OSError, ValueError, KeyError, TypeError):
            log.warning("The list of transfers of the ecosystem could not be read", exc_info=True)
            return []

    def _forget(self) -> None:
        ended = [record for record in self.records.values() if record.finished_at]
        ended.sort(key=lambda record: record.finished_at or 0)
        oldest = now() - RECORD_TIME * 1000
        surplus = max(len(ended) - MAX_RECORDS, 0)
        for number, record in enumerate(ended):
            if number < surplus or (record.finished_at or 0) < oldest:
                del self.records[record.id]

    async def save(self) -> None:
        """Remember who owns which transfer. An error reaches the caller: what is not on the disk is not recorded."""
        self._forget()
        transfers = [
            {name: getattr(record, name) for name in SAVED}
            | {"parts": [{name: getattr(part, name) for name in SAVED_PART} for part in record.parts.values()]}
            for record in self.records.values()
            if record.launched
        ]
        text = json.dumps({"version": 2, "transfers": transfers})
        if text != self._saved:
            await asyncio.to_thread(DeviceSecurity.write_file, self.path, text.encode())
            self._saved = text

    async def save_soon(self) -> None:
        """Save what has already happened. If this fails, the next change tries it again."""
        try:
            await self.save()
        except OSError:
            log.exception("The list of transfers of the ecosystem could not be saved")


def count_text(number: int) -> str:
    return "1 file" if number == 1 else f"{number:,} files"


def size_text(size: int) -> str:
    value, unit = float(size), "bytes"
    for unit in ("bytes", "KB", "MB", "GB", "TB"):
        if value < 1000 or unit == "TB":
            break
        value /= 1000
    return f"{size} bytes" if unit == "bytes" else f"{value:.1f} {unit}"
