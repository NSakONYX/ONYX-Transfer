"""What protects the key of this device, the token of the local API, the consent of the user and the history.

Nothing here opens a connection to another device.
"""

import asyncio
import json
import os
import sqlite3
import subprocess
import sys
import unittest
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock, patch

from backend import selection
from backend.config import ApiToken
from backend.database import Database
from backend.device_key import KeyUnavailableError, system_store
from backend.engine_bridge import CALLS, NETWORK, EngineBridge
from backend.engine_manager import EngineManager
from backend.remote_access import RemoteAccessClosedError
from backend.security import AlreadyPairedError, DeviceSecurity, ShutOutError
from backend.tests.test_desktop import desktop, request
from backend.tests.test_pairing import identity_at, pair_request

HEADER = b"PRIVATE KEY"


class Store:
    """A key store of a system, in which every step can fail."""

    name = "test"

    def __init__(self):
        self.secrets, self.broken, self.wrong = {}, False, False

    def protect(self, name, secret):
        if self.broken:
            raise OSError("the key store is locked")
        self.secrets[name] = secret
        return b"not the key"

    def open(self, name, _content):
        if self.broken or name not in self.secrets:
            raise OSError("the key store is locked")
        return b"something else" if self.wrong else self.secrets[name]

    def forget(self, name):
        self.secrets.pop(name, None)


class TemporaryTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()


class KeyTests(TemporaryTest):
    def setUp(self):
        super().setUp()
        self.store = Store()
        self.directory = self.root / "security"

    def open(self, store=None):
        store = store or self.store
        security = DeviceSecurity(self.directory, store=lambda: store)
        security.initialize()
        return security

    def on_disk(self):
        """Whether a copy of the profile has the key in a form that anybody can use."""
        return any(HEADER in path.read_bytes() for path in self.directory.rglob("*") if path.is_file())

    def older(self):
        """The identity as version 1.1 has left it, paired with another device."""
        security = DeviceSecurity(self.directory, store=None)
        security.initialize()
        _, other = identity_at(self.root / "other")
        security.add_peer(
            "Laptop", other["fingerprint"], other["certificate_pem"], other["ca_pem"]
        )
        self.assertTrue(self.on_disk())
        self.assertEqual(security.key.protection, "file")
        return security, other["fingerprint"]

    def test_a_new_key_never_touches_the_disk(self):
        security = self.open()
        self.assertFalse(self.on_disk())
        self.assertEqual(security.key.protection, "system")
        self.assertEqual(self.open().identity(), security.identity())
        self.assertEqual(self.open().key.pem, security.key.pem)

    def test_an_older_key_moves_and_the_pairings_stay(self):
        older, laptop = self.older()
        security = self.open()
        self.assertFalse(self.on_disk())
        self.assertEqual(security.identity(), older.identity())
        self.assertEqual(security.key.pem, older.key.pem)
        self.assertEqual(security.get_peer(laptop)["name"], "Laptop")

    def test_the_old_file_stays_until_the_new_place_has_proved_itself(self):
        older, laptop = self.older()
        for fault in ("broken", "wrong"):
            setattr(self.store, fault, True)
            with self.assertLogs("backend.device_key", "WARNING"):
                security = self.open()
            # It works, and says that nothing has got better.
            self.assertEqual((security.key.pem, security.key.protection), (older.key.pem, "file"))
            self.assertTrue(self.on_disk())
            self.assertFalse((self.directory / "device.key.sealed").exists())
            self.assertTrue(security.get_peer(laptop))
            setattr(self.store, fault, False)
        self.assertEqual(self.open().key.protection, "system")

    def test_a_locked_store_never_leads_to_a_new_identity(self):
        fingerprint = self.open().identity()["fingerprint"]
        self.store.broken = True
        with self.assertRaises(KeyUnavailableError):
            self.open()
        self.store.broken = False
        self.assertEqual(self.open().identity()["fingerprint"], fingerprint)
        # The same for a store that has lost it, and for a file that somebody has changed.
        with self.assertRaises(KeyUnavailableError):
            self.open(Store())
        (self.directory / "device.key.sealed").write_text("{}", "utf-8")
        with self.assertRaises(KeyUnavailableError):
            self.open()

    def test_a_new_identity_ends_all_trust_and_forgets_the_old_key(self):
        older, laptop = self.older()
        before = older.identity()["fingerprint"]
        security = self.open()
        security.set_shut_out(laptop, True)
        security.renew_identity()
        self.assertNotEqual(security.identity()["fingerprint"], before)
        self.assertNotEqual(security.key.pem, older.key.pem)
        self.assertEqual(security.list_peers(), [])
        self.assertNotIn(older.key.pem, self.store.secrets.values())
        self.assertEqual(self.open().identity(), security.identity())

    def test_an_interrupted_renewal_is_finished_at_the_next_start(self):
        security = self.open()
        before = security.identity()["fingerprint"]
        with (
            patch.object(security, "generate_identity", side_effect=OSError("disk full")),
            self.assertRaises(OSError),
        ):
            security.renew_identity()
        after = self.open()
        self.assertNotEqual(after.identity()["fingerprint"], before)
        self.assertFalse(after.renewal_path.exists())

    def test_a_device_that_is_shut_out_keeps_its_record_and_gets_no_connection(self):
        security, laptop = self.older()
        security.set_shut_out(laptop, True)
        for function in (security.get_peer, security.client_environment, security.new_peer_path):
            self.assertRaises(ShutOutError, function, laptop)
        # The engine only looks for these files when somebody connects.
        self.assertEqual(list(security.peers_directory.glob("*.json")), [])
        self.assertEqual(self.open().shut_out(), {laptop})
        self.assertEqual([peer["name"] for peer in security.list_peers()], ["Laptop"])
        security.set_shut_out(laptop, False)
        self.assertEqual(security.get_peer(laptop)["name"], "Laptop")
        self.assertRaises(AlreadyPairedError, security.new_peer_path, laptop)

    @unittest.skipUnless(sys.platform == "win32", "The key store of Windows")
    def test_windows_opens_it_only_with_the_same_purpose(self):
        store = system_store()
        sealed = store.protect("name", b"secret")
        self.assertNotIn(b"secret", sealed)
        self.assertEqual(store.open("name", sealed), b"secret")
        with patch("backend.device_key.PURPOSE", b"another program"), self.assertRaises(OSError):
            store.open("name", sealed)

    @unittest.skipUnless(os.environ.get("ONYX_TEST_KEY_STORE"), "It uses the key store of a Linux desktop")
    def test_the_key_store_of_a_linux_desktop_keeps_the_key(self):
        store = system_store()
        self.assertEqual(store.name, "secret-service")
        older, laptop = self.older()
        before = older.identity()
        for _ in range(2):
            security = self.open(store)
            self.assertFalse(self.on_disk())
            self.assertEqual((security.key.protection, security.key.pem), ("system", older.key.pem))
            self.assertEqual(security.identity(), before)
            self.assertEqual(security.get_peer(laptop)["name"], "Laptop")
        security.renew_identity()
        self.assertNotEqual(security.identity()["fingerprint"], before["fingerprint"])
        self.assertNotEqual(security.key.pem, older.key.pem)
        self.assertFalse(self.on_disk())
        security.key.forget()
        self.assertRaises(KeyUnavailableError, self.open, store)


class SelectionTests(TemporaryTest):
    def file(self, name, content=b"content"):
        path = self.root / "files" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return path

    def sealed(self, *paths, folder=False):
        return [(source.path, source.seal) for source in selection.look(list(map(str, paths)), folder)]

    def test_the_seal_covers_the_contents_and_not_only_size_and_time(self):
        path = self.file("a.txt", b"one")
        (_, seal), = self.sealed(path)
        self.assertTrue(selection.is_unchanged(str(path), seal))
        times = path.stat()
        path.write_bytes(b"two")
        os.utime(path, ns=(times.st_atime_ns, times.st_mtime_ns))
        self.assertFalse(selection.is_unchanged(str(path), seal))
        path.unlink()
        self.assertFalse(selection.is_unchanged(str(path), seal))

    def test_a_folder_is_the_same_only_with_the_same_files(self):
        folder = self.root / "files"
        self.file("a.txt")
        self.file("inner/b.txt")
        (path, seal), = self.sealed(folder, folder=True)
        for name in ("c.txt", "inner/c.txt"):
            extra = self.file(name)
            self.assertFalse(selection.is_unchanged(path, seal))
            extra.unlink()
            self.assertTrue(selection.is_unchanged(path, seal))
        (folder / "a.txt").rename(folder / "z.txt")
        self.assertFalse(selection.is_unchanged(path, seal))

    def test_large_selections_are_told_apart_without_reading_them(self):
        path = self.file("large.bin", b"x" * 100)
        with patch.object(selection, "MAX_CONTENTS", 50):
            (_, seal), = self.sealed(path)
        self.assertTrue(seal.startswith("state:"))
        self.assertTrue(selection.is_unchanged(str(path), seal))
        replacement = self.file("other.bin", b"y" * 100)
        os.replace(replacement, path)
        self.assertFalse(selection.is_unchanged(str(path), seal))

    def test_what_nobody_could_check_is_refused(self):
        self.file("a.txt")
        folder = self.root / "files"
        for paths, is_folder in (([folder / "none"], False), ([folder], False), ([folder / "a.txt"], True)):
            with self.assertRaises(selection.Unusable):
                self.sealed(*paths, folder=is_folder)
        for name in range(5):
            self.file(f"{name}.txt")
        with patch.object(selection, "MAX_ENTRIES", 4), self.assertRaises(selection.Unusable):
            self.sealed(folder, folder=True)

    def test_a_name_cannot_pretend_to_be_another_one(self):
        self.assertEqual(selection.visible("a\u202egnp.exe"), "a\\u202egnp.exe")
        self.assertEqual(selection.visible("a\nb"), "a\\u000ab")
        self.assertEqual(selection.visible("Ważny raport.pdf"), "Ważny raport.pdf")


class GateTests(unittest.IsolatedAsyncioTestCase):
    """The one place that decides whether anything gets out."""

    async def asyncSetUp(self):
        directory = TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(directory.cleanup)
        self.database = Database(Path(directory.name) / "onyx.db")
        self.database.initialize()

    def manager(self, **settings):
        security = Mock()
        security.list_peers.return_value = []
        security.shut_out.return_value = set()
        return EngineManager(self.database, self.database.get_settings() | settings, security)

    async def test_every_command_that_uses_the_network_is_refused(self):
        manager = self.manager(ecosystem=True)
        # Even before anybody has asked Core, and also without the module of the ecosystem.
        with patch.object(EngineBridge, "_launch", AsyncMock()) as launch:
            for command in NETWORK:
                with self.assertRaises(RemoteAccessClosedError):
                    await manager.bridge.start([command], {})
            launch.assert_not_awaited()
        self.assertLess(CALLS, NETWORK)
        self.assertRaises(RemoteAccessClosedError, manager.remote.require_open)

    async def test_a_lock_that_comes_while_the_engine_starts_ends_it(self):
        manager = self.manager()
        process = Mock(returncode=None)
        process.wait = AsyncMock()
        process.stdin.drain = AsyncMock()

        async def launch(_arguments, _environment):
            manager.remote.reason = "locked"
            return process

        with patch.object(EngineBridge, "_launch", side_effect=launch), self.assertRaises(RemoteAccessClosedError):
            await manager.bridge.start(["client"], {})
        process.kill.assert_called_once()

    async def test_what_cannot_be_ended_is_not_reported_as_closed(self):
        manager = self.manager()
        with (
            patch.object(manager.bridge, "end_network", AsyncMock(side_effect=OSError)),
            self.assertLogs("backend.remote_access"),
        ):
            self.assertFalse(await manager.remote.close("locked"))
        self.assertTrue(manager.remote.closed)
        self.assertFalse(manager.remote.settled)
        self.assertTrue(await manager.remote.close("locked"))

    async def test_a_lock_counts_even_if_the_queue_cannot_be_saved(self):
        manager = self.manager()
        task = manager.queue.new_task(
            "files", None, {"fingerprint": "a" * 64, "name": "Laptop"}, ["C:/a.txt"], priority="normal"
        )
        manager.queue.tasks = [task]
        with (
            patch.object(self.database, "save_queue", side_effect=sqlite3.OperationalError("disk full")),
            self.assertLogs("backend.remote_access"),
        ):
            self.assertFalse(await manager.remote.close("locked"))
        self.assertEqual([task["state"] for task in manager.queue.tasks], ["paused"])
        self.assertTrue(manager.queue.unsaved)
        await manager.remote.open(managed=True)
        async with manager.lock:
            await manager.queue.advance()
        self.assertFalse(manager.queue.unsaved)
        self.assertEqual([task["state"] for task in self.database.load_queue()], ["paused"])
        manager.pairing.stop_listening()


class TokenTests(TemporaryTest):
    def test_only_a_real_token_is_taken(self):
        token = ApiToken()
        first = token.value
        for line in (b"", b"short\n", "ż".encode() * 40 + b"\n", b"x" * 300 + b"\n"):
            self.assertFalse(token.take(line))
        self.assertEqual((token.value, token.given), (first, False))
        self.assertTrue(token.take(b"a" * 64 + b"\r\n"))
        self.assertTrue(token.matches("a" * 64))
        self.assertFalse(token.matches(first))

    def test_the_token_is_in_no_environment_argument_or_output(self):
        # `desktop` also checks the output of the program when it ends.
        with desktop(self.root / "profile") as (process, token, events):
            port = events.get(timeout=15)["port"]
            self.assertEqual(request(port, token, "state")[0], 200)
            self.assertEqual(request(port, "b" * 64, "state")[0], 401)
            for private in outside_view(process.pid):
                self.assertNotIn(token, private)
            for path in (self.root / "profile").rglob("*"):
                if path.is_file() and path.suffix not in (".lock",):
                    self.assertNotIn(token.encode(), path.read_bytes(), path)


def outside_view(pid):
    """What another program of the same user sees without debugging this one."""
    if sys.platform == "linux":
        return [Path(f"/proc/{pid}/{name}").read_text("utf-8", "replace") for name in ("environ", "cmdline")]
    if sys.platform == "win32":
        command = f"(Get-CimInstance Win32_Process -Filter 'ProcessId={pid}').CommandLine"
        shell = ["powershell", "-NoProfile", "-NonInteractive", "-Command", command]
        return [subprocess.run(shell, capture_output=True, text=True, check=True).stdout]
    return []


class HistoryTests(TemporaryTest):
    def setUp(self):
        super().setUp()
        self.database = Database(self.root / "onyx.db")
        self.database.initialize()

    def add(self, name, days, status="completed", key=None):
        moment = (datetime.now(UTC) - timedelta(days=days)).isoformat()
        self.database.save_transfer({
            "id": f"{name}:1", "job_id": name, "engine_id": 1, "filename": f"{name}.txt",
            "direction": "send", "peer": "Laptop", "total_bytes": 1, "transferred_bytes": 1,
            "percentage": 100, "speed_bps": 0, "eta_seconds": None, "status": status,
            "sha256": None, "error": None, "started_at": moment, "finished_at": moment,
            "resume_key": key,
        })

    def names(self):
        return {item["filename"] for item in self.database.get_history()["items"]}

    def test_everything_stays_until_the_user_chooses_something_else(self):
        self.assertIsNone(self.database.get_settings()["history_days"])
        for name, days, status, key in (
            ("old-secret", 40, "completed", None), ("new", 2, "completed", None),
            ("resumable", 40, "interrupted", "s-1"), ("paused", 40, "paused", "s-2"),
        ):
            self.add(name, days, status, key)
        manager = EngineManager(self.database, self.database.get_settings(), Mock())
        asyncio.run(manager.forget_history())
        self.assertEqual(len(self.names()), 4)

        manager = EngineManager(self.database, self.database.get_settings() | {"history_days": 30}, Mock())
        manager.resume_entries = {"s-1": {}}
        asyncio.run(manager.forget_history())
        self.assertEqual(self.names(), {"new.txt", "resumable.txt", "paused.txt"})
        # It is not only marked as deleted.
        for path in self.root.glob("onyx.db*"):
            self.assertNotIn(b"old-secret", path.read_bytes(), path)

    def test_the_limits_of_the_setting(self):
        settings = self.database.get_settings()
        for days in (0, 4000):
            with self.assertRaises(sqlite3.IntegrityError), closing(sqlite3.connect(self.database.path)):
                self.database.update_settings(settings | {"history_days": days})


class RenewalTests(TemporaryTest):
    def test_the_user_can_renew_the_identity_in_the_application(self):
        profile = self.root / "profile"
        _, other = identity_at(self.root / "other")
        with desktop(profile) as (_, token, events):
            port = events.get(timeout=15)["port"]

            def api(path, body=None, method=None):
                return request(port, token, path, body, method=method)

            before = api("identity")[1]["fingerprint"]
            self.assertEqual(api("peers", pair_request(other, "Laptop"))[0], 200)
            state = api("state")[1]
            self.assertEqual(state["key_protection"], "file" if system_store() is None else "system")
            self.assertEqual(api("identity/renew", method="POST"), (200, {"status": "renewed"}))
            after = api("identity")[1]["fingerprint"]
            self.assertNotEqual(before, after)
            self.assertEqual(api("peers")[1], [])
            self.assertEqual(api("state")[1]["device_profiles"], [])
        with desktop(profile) as (_, token, events):
            port = events.get(timeout=15)["port"]
            self.assertEqual(request(port, token, "identity")[1]["fingerprint"], after)


class RecordTests(TemporaryTest):
    def test_older_records_lose_the_names_and_keep_owner_and_result(self):
        try:
            from backend.ecosystem.transfers import Transfers
        except ImportError:
            self.skipTest("Install the SDK of the ecosystem from vendor")
        path = self.root / "ecosystem.json"
        path.write_text(json.dumps({"version": 1, "transfers": [{
            "id": "trf_" + "1" * 32, "owner": "onyx.test.writer", "state": "completed",
            "recipients": ["a" * 64], "title": "secret.txt", "files": 1, "total": 5,
            "created_at": int(datetime.now(UTC).timestamp() * 1000), "direction": "send",
            "launched": True, "finished_at": int(datetime.now(UTC).timestamp() * 1000),
            "error": "about secret.txt", "settled": 0, "replaced": [], "keys": [],
            "parts": [{"id": "1", "device_id": "a" * 64, "direction": "send", "state": "completed",
                       "title": "secret.txt", "resume_key": None, "continues": True}],
        }]}), "utf-8")
        manager = Mock(jobs={}, sessions={})
        manager.queue = Mock(tasks=[], returned=[], running={})
        manager.transfer_manager.transfers = {}
        manager.database.attempts.return_value = [{"status": "completed"}]
        transfers = Transfers(manager, path)
        asyncio.run(transfers.restore())
        record, = transfers.records.values()
        self.assertEqual((record.owner, record.state), ("onyx.test.writer", "completed"))
        self.assertNotIn("secret", path.read_text("utf-8"))


if __name__ == "__main__":
    unittest.main()
