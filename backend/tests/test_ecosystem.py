"""The real ONYX Transfer in the ecosystem: consent, ownership, events and interruptions."""

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

from ecosystem_support import ROOT, TransferTest, eventually, missing

DESCRIPTION = ROOT / "onyx-module.json"

T = "onyx.transfer."
SEND = (
    f"call:{T}prepare_files",
    f"call:{T}start_transfer",
    f"call:{T}get_transfer",
    f"call:{T}list_transfers",
    f"call:{T}cancel_transfer",
    f"call:{T}pause_transfer",
    f"call:{T}resume_transfer",
    f"call:{T}list_devices",
)


class IntegrationTest(TransferTest):
    def refused(self, kind, function, *arguments, reason=None, **options):
        with self.assertRaises(Exception) as caught:
            function(*arguments, **options)
        self.assertEqual(getattr(caught.exception, "kind", None), kind, caught.exception)
        if reason:
            self.assertEqual(caught.exception.reason, reason)
        return caught.exception

    def prepare(self, client, *paths):
        params = {"recipients": [self.laptop], "files": [str(path) for path in paths]}
        return client.call(f"{T}prepare_files", params)

    def question(self, transfer_id):
        """What the user is asked about a transfer. Transfer looks at the files first."""

        def find():
            items = self.operator.call(f"{T}attention")["items"]
            return next((item for item in items if item["id"] == transfer_id), None)

        return eventually(find)

    def approve(self, transfer_id):
        choice = self.question(transfer_id)["choices"][0]
        return self.operator.call(T + choice["action"], **choice["params"])

    def state(self, client, transfer_id):
        return client.call(f"{T}get_transfer", {"transfer_id": transfer_id})

    def wait_for(self, client, transfer_id, *states):
        def reached():
            info = self.state(client, transfer_id)
            return info if info["state"] in states else None

        return eventually(reached)

    def sending(self, client, *paths):
        """A transfer that the user and the receiver have agreed to, and the job that follows it."""
        transfer_id = self.prepare(client, *paths)["transfer_id"]
        self.approve(transfer_id)
        job = client.start_job(f"{T}start_transfer", {"transfer_id": transfer_id})
        self.receiver.answer(self.receiver.offer())
        return transfer_id, job

    def test_a_module_sends_a_file_with_the_consent_of_both_users(self):
        self.admit()
        client = self.module("writer")
        for permission in (*SEND, f"subscribe:{T}*"):
            client.requires(permission)
        events = []
        client.on(f"{T}*")(events.append)
        self.join(client)
        path = self.file("Ważny raport.pdf", 3_000_000)

        devices = client.call(f"{T}list_devices")["devices"]
        self.assertEqual([(d["name"], d["trusted"]) for d in devices], [("Laptop", True)])

        # A module learns nothing about the file, not even that it exists.
        info = self.prepare(client, path)
        self.assertEqual((info["state"], info["title"]), ("waiting_for_approval", "Transfer"))
        self.assertEqual((info["files"], info["total_bytes"]), (None, None))
        job = client.start_job(f"{T}start_transfer", {"transfer_id": info["transfer_id"]})
        eventually(lambda: job.info["progress"].get("message") == "Waiting for the user to agree")
        self.assertEqual(self.receiver.get("requests"), [])

        # The user sees who asks for it and exactly what will be sent.
        item = self.question(info["transfer_id"])
        self.assertEqual(item["requested_by"], "onyx.test.writer")
        facts = {fact["label"]: fact["value"] for fact in item["facts"]}
        self.assertEqual(facts, {"To": "Laptop", "Files": str(path), "Size": "1 file, 3.0 MB"})
        choice = item["choices"][0]
        # An answer that does not say what was shown counts for nothing.
        for params in ({"selection": "0" * 64}, {}):
            error = self.refused(
                "action_failed", self.operator.call, T + choice["action"],
                transfer_id=info["transfer_id"], **params,
            )
            self.assertEqual(error.reason, "not_shown")
        self.operator.call(T + choice["action"], **choice["params"])
        self.assertEqual(self.operator.call(f"{T}attention")["items"], [])

        # The receiver still decides on its own.
        self.receiver.answer(self.receiver.offer(path.name))
        self.assertEqual(job.result(30), {"transfer_id": info["transfer_id"], "state": "completed"})
        self.assertEqual((self.receiver.received / path.name).read_bytes(), path.read_bytes())
        end = self.state(client, info["transfer_id"])
        self.assertEqual((end["state"], end["fraction"], end["error"]), ("completed", 1.0, None))

        eventually(lambda: any(event.event == f"{T}transfer_completed" for event in events))
        events = [event for event in events if event.event != f"{T}device_changed"]
        # The owner also gets the details, which nobody else does.
        details = [event for event in events if event.private]
        self.assertEqual({event.event for event in details}, {f"{T}own_transfer_changed"})
        self.assertEqual(details[-1].data["title"], path.name)
        before = [event.data for event in details if event.data["state"] == "waiting_for_approval"]
        self.assertTrue(before and all(data["title"] == "Transfer" for data in before))
        events = [event for event in events if not event.private]
        names = [event.event.removeprefix(T) for event in events]
        self.assertEqual(
            [
                names.count(name)
                for name in ("approval_changed", "transfer_started", "transfer_completed")
            ],
            [2, 1, 1],
            names,
        )
        self.assertTrue(all(event.data["transfer_id"] == info["transfer_id"] for event in events))

        # Neither the path nor the name of the file is in what everybody or the log can see.
        text = json.dumps([event.data for event in events], ensure_ascii=False)
        text += json.dumps(self.operator.core("activity.list", limit=500), ensure_ascii=False)
        text += json.dumps(self.operator.core("jobs.list", limit=500), ensure_ascii=False)
        self.assertNotIn("raport", text)
        self.assertNotIn(self.directory.name, text)

        history = self.operator.call(f"{T}read_history")
        self.assertEqual((history["total"], history["items"][0]["title"]), (1, path.name))
        self.assertNotIn(self.directory.name, json.dumps(history))
        self.assertEqual(self.operator.call(f"{T}get_statistics")["sent_bytes"], 3_000_000)

    def test_modules_cannot_touch_the_transfers_of_others(self):
        self.admit()
        owner = self.client("owner", *SEND)
        # Everything that a permission for the namespace can give.
        other = self.client("other", f"call:{T}*")
        path = self.file("private.txt")
        transfer_id = self.prepare(owner, path)["transfer_id"]
        params = {"transfer_id": transfer_id}
        for action in ("get_transfer", "cancel_transfer", "pause_transfer", "resume_transfer"):
            self.refused("action_failed", other.call, T + action, params, reason="unknown_transfer")
        self.assertEqual(other.call(f"{T}list_transfers"), {"transfers": []})
        self.assertEqual(len(owner.call(f"{T}list_transfers")["transfers"]), 1)
        for action in (
            "start_transfer",
            "list_all_transfers",
            "read_history",
            "manage_any_transfer",
        ):
            self.refused("permission_denied", other.call, T + action, params)

        # Nobody but the user agrees, whatever a module was allowed to do.
        for client in (owner, other):
            for action in ("approve_transfer", "decline_transfer", "attention"):
                self.operator.core(
                    "permissions.grant", module_id=client.id, permission=f"call:{T}{action}"
                )
                self.refused("permission_denied", client.call, T + action, params)

        # With the permission to start transfers, still only the own ones.
        self.operator.core(
            "permissions.grant", module_id=other.id, permission=f"call:{T}start_transfer"
        )
        self.approve(transfer_id)
        job = other.start_job(f"{T}start_transfer", params)
        self.refused("action_failed", job.result, 10, reason="unknown_transfer")
        self.assertEqual(self.state(owner, transfer_id)["state"], "approved")

        # The right to manage foreign transfers is one of its own.
        manager = self.client(
            "manager", f"call:{T}manage_any_transfer", f"call:{T}list_all_transfers"
        )
        (listed,) = manager.call(f"{T}list_all_transfers")["transfers"]
        self.assertEqual(listed["transfer_id"], transfer_id)
        ended = manager.call(f"{T}manage_any_transfer", {**params, "operation": "cancel"})
        self.assertEqual(ended["state"], "cancelled")

    def test_revoked_permissions_and_refused_requests(self):
        self.admit()
        client = self.client("writer", *SEND)
        path = self.file("note.txt")
        first = self.prepare(client, path)["transfer_id"]
        self.operator.call(f"{T}decline_transfer", transfer_id=first)
        job = client.start_job(f"{T}start_transfer", {"transfer_id": first})
        self.refused("action_failed", job.result, 10, reason="declined")

        # What the user has agreed to is not what would be sent now.
        # Not even if the size and the time of the file are the same as before.
        second = self.prepare(client, path)["transfer_id"]
        self.approve(second)
        times = path.stat()
        path.write_bytes(os.urandom(times.st_size))
        os.utime(path, ns=(times.st_atime_ns, times.st_mtime_ns))
        job = client.start_job(f"{T}start_transfer", {"transfer_id": second})
        self.refused("action_failed", job.result, 10, reason="failed")
        self.assertIn("changed", self.state(client, second)["error"])
        self.assertEqual(self.receiver.get("requests"), [])

        third = self.prepare(client, path)["transfer_id"]
        self.approve(third)
        for action in ("start_transfer", "prepare_files"):
            self.operator.core(
                "permissions.revoke", module_id=client.id, permission=f"call:{T}{action}"
            )
        self.refused(
            "permission_denied", client.start_job, f"{T}start_transfer", {"transfer_id": third}
        )
        self.refused("permission_denied", self.prepare, client, path)

    def test_only_paired_devices_and_existing_files_are_accepted(self):
        self.admit()
        client = self.client("writer", *SEND)
        path = self.file("a.txt")
        prepare = f"{T}prepare_files"
        cases = [
            ({"recipients": ["0" * 64], "files": [str(path)]}, "unknown_device"),
            ({"recipients": [self.laptop], "files": ["a.txt"]}, "invalid_files"),
        ]
        for params, reason in cases:
            error = self.refused("action_failed", client.call, prepare, params, reason=reason)
            self.assertNotIn(self.directory.name, str(error))
        for params in (
            {"recipients": ["Laptop"], "files": [str(path)]},
            {"files": [str(path)]},
            {"recipients": [self.laptop], "files": []},
        ):
            self.refused("invalid_params", client.call, prepare, params)
        # What is not there gets the same answer as everything else. Only the user learns the reason, and cannot agree.
        for missing_path in (Path(str(path) + "x"), path.parent):
            info = self.prepare(client, missing_path)
            self.assertEqual((info["state"], info["title"], info["files"]), ("waiting_for_approval", "Transfer", None))
            question = self.question(info["transfer_id"])
            self.assertIn(str(missing_path), question["detail"])
            self.assertEqual([choice["title"] for choice in question["choices"]], ["Decline"])
            self.refused(
                "action_failed", self.operator.call, f"{T}approve_transfer",
                transfer_id=info["transfer_id"], reason="cannot_send",
            )
        for _ in range(6):
            self.prepare(client, path)
        self.refused("action_failed", self.prepare, client, path, reason="too_many_requests")

    def test_the_user_can_only_agree_to_what_is_shown_completely(self):
        self.admit()
        client = self.client("writer", *SEND)
        files = [self.file(f"file-{number:03}.txt", 10 + number) for number in range(256)]
        for number in (12, 13, 24):
            transfer_id = self.prepare(client, *files[:number])["transfer_id"]
            question = self.question(transfer_id)
            facts = {fact["label"]: fact["value"] for fact in question["facts"]}
            self.assertEqual(facts["Files"].splitlines(), [str(path) for path in files[:number]])
            self.assertEqual(question["choices"][0]["title"], "Send")
            self.operator.call(f"{T}decline_transfer", transfer_id=transfer_id)

        # More than the Hub shows completely: there it can only be declined.
        transfer_id = self.prepare(client, *files)["transfer_id"]
        question = self.question(transfer_id)
        self.assertNotIn("Files", {fact["label"] for fact in question["facts"]})
        self.assertIn("256 files", question["detail"])
        self.assertNotIn("approve_transfer", json.dumps(question))

        # The window of Transfer has the complete list, and everybody who would get it.
        (request,) = self.sender.get("ecosystem/requests")
        self.assertEqual(self.sender.get("state")["ecosystem_requests"], [transfer_id])
        self.assertEqual([source["path"] for source in request["sources"]], list(map(str, files)))
        self.assertEqual((request["recipients"], request["requested_by"]), (["Laptop"], "onyx.test.writer"))
        self.assertEqual(request["file_count"], 256)
        decision = f"ecosystem/requests/{transfer_id}"
        listed = []
        while len(listed) < 256:
            part = self.sender.get(f"{decision}/files?offset={len(listed)}&limit=100")
            self.assertEqual(part["total"], 256)
            listed += part["items"]
        self.assertEqual(
            listed, [{"path": str(path), "bytes": 10 + number} for number, path in enumerate(files)]
        )
        self.assertEqual(self.sender.request(decision, {"accept": True}, "POST")[0], 409)
        self.sender.post(decision, {"accept": True, "selection": request["selection"]})
        self.assertEqual(self.state(client, transfer_id)["files"], 256)
        job = client.start_job(f"{T}start_transfer", {"transfer_id": transfer_id})
        self.receiver.answer(self.receiver.offer())
        self.assertEqual(job.result(60)["state"], "completed")
        self.assertEqual(len(list(self.receiver.received.iterdir())), 256)

    def test_a_folder_is_sent_only_with_the_contents_that_were_shown(self):
        self.admit()
        inspect = f"call:{T}inspect_transfer"
        client = self.client("writer", *SEND, f"call:{T}prepare_folder", inspect)
        self.operator.core("permissions.revoke", module_id=client.id, permission=inspect)
        folder = self.directory / "files" / "project"
        (folder / "inner").mkdir(parents=True)
        (folder / "one.txt").write_text("1")
        (folder / "inner" / "two.txt").write_text("22")

        def prepare():
            params = {"recipients": [self.laptop], "folder": str(folder)}
            return client.call(f"{T}prepare_folder", params)["transfer_id"]

        def start(transfer_id):
            return client.start_job(f"{T}start_transfer", {"transfer_id": transfer_id})

        first = prepare()
        facts = {fact["label"]: fact["value"] for fact in self.question(first)["facts"]}
        self.assertEqual(facts["Contents"].splitlines(), ["inner/two.txt", "one.txt"])
        self.assertEqual(
            self.sender.get(f"ecosystem/requests/{first}/files")["items"],
            [{"path": "inner/two.txt", "bytes": 2}, {"path": "one.txt", "bytes": 1}],
        )
        # Looking at it is a right of its own.
        self.refused("permission_denied", client.call, f"{T}inspect_transfer", {"transfer_id": first})
        self.operator.core("permissions.grant", module_id=client.id, permission=inspect)
        self.assertEqual(
            client.call(f"{T}inspect_transfer", {"transfer_id": first}),
            {"transfer_id": first, "usable": True, "files": 2, "total_bytes": 3},
        )
        self.approve(first)
        (folder / "inner" / "secret.txt").write_text("nobody has seen this")
        self.refused("action_failed", start(first).result, 10, reason="failed")
        self.assertEqual(self.receiver.get("requests"), [])

        second = prepare()
        self.approve(second)
        job = start(second)
        self.receiver.answer(self.receiver.offer())
        self.assertEqual(job.result(30)["state"], "completed")
        self.assertEqual(len(list((self.receiver.received / "project").rglob("*.txt"))), 3)

    def test_nothing_starts_that_cannot_be_recorded(self):
        self.admit()
        client = self.client("writer", *SEND)
        transfer_id = self.prepare(client, self.file("a.txt"))["transfer_id"]
        self.approve(transfer_id)
        # A folder at the place of the record: nothing can be written there.
        record = self.sender.profile / "ecosystem.json"
        record.unlink(missing_ok=True)
        (record / "in the way").mkdir(parents=True)
        job = client.start_job(f"{T}start_transfer", {"transfer_id": transfer_id})
        self.refused("action_failed", job.result, 10, reason="not_saved")
        again = client.start_job(f"{T}start_transfer", {"transfer_id": transfer_id})
        self.refused("action_failed", again.result, 10, reason="failed")
        self.assertEqual(self.sender.get("state")["jobs"], [])
        self.assertEqual(self.receiver.get("requests"), [])

        (record / "in the way").rmdir()
        record.rmdir()
        path = self.file("ordinary.txt")
        _, job = self.sending(client, path)
        self.assertEqual(job.result(30)["state"], "completed")
        # The record knows who has asked and that the user has agreed, and has no name of a file.
        def read():
            saved = record.read_text("utf-8") if record.is_file() else "{}"
            return saved if '"completed"' in saved else None

        saved = eventually(read)
        (entry,) = [t for t in json.loads(saved)["transfers"] if t["state"] == "completed"]
        self.assertEqual(entry["owner"], client.id)
        self.assertTrue(entry["consent"]["at"] and entry["consent"]["selection"])
        for private in ("ordinary", self.directory.name, "Laptop"):
            self.assertNotIn(private, saved)

    def test_a_transfer_can_be_paused_resumed_and_cancelled(self):
        self.admit()
        client = self.client("writer", *SEND)
        self.sender.change(send_limit=1)
        path = self.file("large.bin", 6 * 1024 * 1024)
        transfer_id, job = self.sending(client, path)
        params = {"transfer_id": transfer_id}
        eventually(lambda: self.state(client, transfer_id)["done_bytes"] > 0)
        client.call(f"{T}pause_transfer", params)
        paused = self.wait_for(client, transfer_id, "paused")
        self.assertTrue(paused["can_resume"] and 0 < paused["fraction"] < 1, paused)

        self.sender.change(send_limit=None)
        client.call(f"{T}resume_transfer", params)
        # The receiver is asked again, as after every pause.
        self.receiver.answer(self.receiver.offer(path.name))
        self.assertEqual(job.result(30)["state"], "completed")
        self.assertEqual((self.receiver.received / path.name).read_bytes(), path.read_bytes())
        self.assertEqual(self.state(client, transfer_id)["fraction"], 1.0)

        self.sender.change(send_limit=1)
        second, job = self.sending(client, self.file("unwanted.bin", 6 * 1024 * 1024))
        eventually(lambda: self.state(client, second)["can_pause"])
        job.cancel()
        self.wait_for(client, second, "cancelled")
        eventually(lambda: job.done)
        self.assertEqual(job.info["state"], "cancelled")
        self.assertEqual(len(client.call(f"{T}list_transfers")["transfers"]), 2)

    def test_several_files_keep_their_transfer_after_a_pause(self):
        self.admit()
        client = self.client("writer", *SEND)
        self.sender.change(send_limit=1)
        paths = [
            self.file(f"{name}.bin", size * 1024 * 1024)
            for name, size in (("a", 1), ("b", 4), ("c", 1))
        ]
        transfer_id, job = self.sending(client, *paths)
        eventually(lambda: self.state(client, transfer_id)["done_bytes"] > 2_000_000)
        client.call(f"{T}pause_transfer", {"transfer_id": transfer_id})
        self.wait_for(client, transfer_id, "paused")
        self.sender.change(send_limit=None)
        client.call(f"{T}resume_transfer", {"transfer_id": transfer_id})
        # The files that had not started are offered to the receiver again.
        end = time.monotonic() + 30
        while not job.done and time.monotonic() < end:
            for request in self.receiver.get("requests"):
                if request["status"] == "pending":
                    self.receiver.answer(request)
            time.sleep(0.1)
        self.assertEqual(job.result(1)["state"], "completed")
        for path in paths:
            self.assertEqual((self.receiver.received / path.name).read_bytes(), path.read_bytes())
        listed = self.operator.call(f"{T}list_all_transfers")["transfers"]
        self.assertEqual([entry["transfer_id"] for entry in listed], [transfer_id])

    def running(self, name="long.bin"):
        """A transfer that takes long enough to be interrupted."""
        client = self.client("writer", *SEND)
        self.sender.change(send_limit=1)
        path = self.file(name, 8 * 1024 * 1024)
        transfer_id, job = self.sending(client, path)
        eventually(lambda: self.state(client, transfer_id)["done_bytes"] > 0)
        return client, path, transfer_id, job

    def channel(self):
        """What Core knows about the network of Transfer."""
        channels = self.operator.core("security.status")["channels"]
        return next(c for c in channels if c["module_id"] == "onyx.transfer")

    def stopped(self):
        """No process of Transfer talks to another device any more."""
        state = self.sender.get("state")
        return not state["sessions"] and all(job["finished_at"] for job in state["jobs"])

    def test_without_core_the_network_is_closed_and_nothing_goes_on_by_itself(self):
        self.admit()
        client, path, transfer_id, job = self.running()
        self.stop_core()
        eventually(self.stopped)
        self.assertEqual(self.sender.get("state")["remote_access"], {"managed": True, "reason": "unknown"})
        body = {"recipients": [self.laptop], "files": [str(path)]}
        code, answer = self.sender.request("transfers/send", body, "POST")
        self.assertEqual(code, 409, answer)
        self.assertIn("ONYX Core does not answer", answer["detail"])

        self.start_core()
        client.wait_connected(20)
        eventually(self.online)
        eventually(lambda: self.sender.get("state")["remote_access"]["reason"] is None)
        # Core asks Transfer how the job went on, and nobody sends it again.
        self.refused("action_failed", job.result, 20, reason="interrupted")
        time.sleep(1)
        self.assertTrue(self.stopped())
        self.assertEqual(self.receiver.get("requests"), [])
        again = client.start_job(f"{T}start_transfer", {"transfer_id": transfer_id})
        self.refused("action_failed", again.result, 20, reason="interrupted")

        # The user has agreed to it, and there was no lock. So its owner can let it go on.
        self.sender.change(send_limit=None)
        client.call(f"{T}resume_transfer", {"transfer_id": transfer_id})
        self.receiver.answer(self.receiver.offer(path.name))
        self.wait_for(client, transfer_id, "completed")
        self.assertEqual((self.receiver.received / path.name).read_bytes(), path.read_bytes())

    def test_a_lock_in_the_hub_stops_everything_and_nothing_starts_again(self):
        self.admit()
        client, path, transfer_id, job = self.running()
        approved = self.prepare(client, self.file("approved.txt"))["transfer_id"]
        self.approve(approved)
        waiting = self.prepare(client, self.file("waiting.txt"))["transfer_id"]
        eventually(lambda: self.channel()["state"] == "open" and self.channel()["sessions"] == 1)

        self.operator.core("security.lock")
        eventually(lambda: self.channel()["state"] == "closed")
        # Core only says so after Transfer has really done it.
        self.assertTrue(self.stopped())
        self.assertTrue(self.operator.core("security.status")["lock_complete"])
        self.assertEqual(self.sender.get("state")["remote_access"]["reason"], "locked")
        self.assertFalse(list(self.receiver.received.glob("long.bin")))

        # Not from the window, not from a module, and not from the user in the Hub.
        body = {"recipients": [self.laptop], "files": [str(path)]}
        self.assertEqual(self.sender.request("transfers/send", body, "POST")[0], 409)
        code, _ = self.sender.request("connection", {"address": "127.0.0.1:7878"}, "POST")
        self.assertEqual(code, 409)
        self.refused("action_failed", self.prepare, client, path, reason="locked")
        for old in (approved, waiting):
            self.assertEqual(self.state(client, old)["state"], "cancelled")
        self.sender.change(incoming_transfers=True)
        time.sleep(1)
        self.assertEqual(self.sender.get("state")["receiver"]["status"], "locked")
        self.assertTrue(self.stopped())

        # The lock holds for a new start as well.
        self.sender.stop()
        self.sender.start(configure=False)
        eventually(self.online)
        eventually(lambda: self.sender.get("state")["remote_access"]["reason"] == "locked")
        self.sender.change(incoming_transfers=False)

        self.operator.core("security.unlock")
        eventually(lambda: self.sender.get("state")["remote_access"]["reason"] is None)
        time.sleep(1)
        self.assertTrue(self.stopped())
        self.assertEqual(self.receiver.get("requests"), [])
        # The answer of the user does not count any more. A module cannot let the transfer go on.
        self.refused(
            "action_failed", client.call, f"{T}resume_transfer", {"transfer_id": transfer_id},
            reason="not_approved",
        )
        self.sender.change(send_limit=None)
        self.operator.call(f"{T}resume_transfer", transfer_id=transfer_id)
        self.receiver.answer(self.receiver.offer(path.name))
        self.wait_for(client, transfer_id, "completed")

    def test_a_lock_waits_for_nobody_in_the_queue(self):
        """What waits for a free place is paused by a lock, also in the saved queue."""
        self.admit()
        self.sender.change(send_limit=1, max_outgoing_sessions=1)

        def queue():
            return [(task["filename"], task["state"]) for task in self.sender.get("state")["queue"]]

        for name, size in (("first.bin", 8 * 1024 * 1024), ("later.txt", 10)):
            body = {"recipients": [self.laptop], "files": [str(self.file(name, size))]}
            self.sender.post("transfers/send", body)
        self.receiver.answer(self.receiver.offer("first.bin"))
        self.assertEqual(queue(), [("later.txt", "queued")])
        self.operator.core("security.lock")
        eventually(self.stopped)
        eventually(lambda: queue() == [("later.txt", "paused")])
        self.operator.core("security.unlock")
        eventually(lambda: self.sender.get("state")["remote_access"]["reason"] is None)
        time.sleep(2)
        self.assertEqual(queue(), [("later.txt", "paused")])
        self.assertEqual(self.receiver.get("requests"), [])
        self.sender.stop()
        self.sender.start(configure=False)
        self.assertEqual(queue(), [("later.txt", "paused")])

    def test_the_hub_can_shut_out_one_device(self):
        self.admit()
        client = self.client("writer", *SEND)
        lan = "1" * 64
        # Two modules, two identities. Only the user can say that they are one device.
        quarantine = self.module("lan")
        self.operator.core(
            "security.link_devices",
            one={"module": quarantine.id, "device": lan},
            other={"module": "onyx.transfer", "device": self.laptop},
        )
        quarantine.network("Test", own_devices=True)
        self.join(quarantine)
        eventually(lambda: quarantine.security.known)
        security = quarantine.security
        quarantine.report_security(security, closed=False, shut_out=[lan])

        def shut_out():
            return [profile["shut_out"] for profile in self.sender.get("state")["device_profiles"]]

        eventually(lambda: shut_out() == [True])
        path = self.file("a.txt")
        body = {"recipients": [self.laptop], "files": [str(path)]}
        code, answer = self.sender.request("transfers/send", body, "POST")
        self.assertEqual(code, 400, answer)
        self.assertIn("shut out", answer["detail"])
        self.assertEqual(self.sender.request(f"peers/{self.laptop}/let-in", {}, "POST")[0], 409)

        quarantine.report_security(security, closed=False, shut_out=[])
        eventually(lambda: shut_out() == [False])
        # Trust was never touched, so nobody has to pair again.
        _, job = self.sending(client, path)
        self.assertEqual(job.result(30)["state"], "completed")

    def test_nothing_is_sent_again_after_transfer_has_ended(self):
        self.admit()
        client = self.client("writer", *SEND)
        self.sender.change(send_limit=1)
        done, job = self.sending(client, self.file("small.txt", 1000))
        job.result(30)
        broken, _ = self.sending(client, self.file("broken.bin", 6 * 1024 * 1024))
        eventually(lambda: self.state(client, broken)["done_bytes"] > 0)
        waiting = self.prepare(client, self.file("later.txt"))["transfer_id"]
        self.sender.kill()
        eventually(lambda: not self.online())

        self.sender.start()
        eventually(self.online)
        self.assertEqual(self.state(client, done)["state"], "completed")
        self.assertEqual(self.state(client, broken)["state"], "interrupted")
        # The user had not agreed yet, so the request is gone together with the paths.
        self.refused("action_failed", self.state, client, waiting, reason="unknown_transfer")
        self.assertEqual(self.sender.get("state")["queue"], [])
        time.sleep(1)
        self.assertFalse(
            any(
                transfer["status"] == "active" for transfer in self.sender.get("state")["transfers"]
            )
        )


class SwitchTest(TransferTest):
    def status(self):
        modules = self.operator.core("modules.list")["modules"]
        return next(m["status"] for m in modules if m["id"] == "onyx.transfer")

    def test_the_user_connects_and_disconnects_transfer_in_its_settings(self):
        self.assertTrue(self.sender.get("state")["ecosystem_available"])
        self.sender.change(ecosystem=False)
        eventually(lambda: not self.operator.core("modules.list")["pending"])
        self.sender.change(ecosystem=True)
        self.admit()
        self.sender.change(ecosystem=False)
        self.assertNotEqual(self.status(), "online")

        # The decision of the user stays, also after a restart.
        self.sender.change(ecosystem=True)
        eventually(self.online)
        self.sender.stop()
        eventually(lambda: not self.online())
        self.sender.start()
        eventually(self.online)

    def test_it_is_off_until_the_user_turns_it_on(self):
        self.assertFalse(self.receiver.get("settings")["settings"]["ecosystem"])

    def shown(self):
        return self.sender.get("state")["ecosystem"]

    def test_the_settings_say_how_the_connection_goes(self):
        eventually(lambda: self.shown()["state"] == "waiting_for_approval")
        self.assertIsNone(self.shown()["core"])
        self.admit()
        eventually(lambda: self.shown()["state"] == "connected")
        self.assertEqual(self.shown()["protocol"], "1.2")
        self.assertTrue(self.shown()["core"] and self.shown()["sdk"])
        self.sender.change(ecosystem=False)
        self.assertEqual(self.shown()["state"], "off")

    def test_the_user_can_also_begin_in_the_hub(self):
        self.sender.change(ecosystem=False)
        manifest = json.loads(DESCRIPTION.read_text("utf-8"))
        # On Windows, the program of a virtual environment only starts the real one.
        path = sys._base_executable if sys.platform == "win32" else sys.executable
        program = {"path": path, "args": [], "directory": str(self.directory)}

        def connect():
            params = {"manifest": manifest, "program": program, "grants": [], "credential": True}
            self.operator.core("modules.install", **params)

        # The Hub connects it. Nobody has to look for a switch.
        connect()
        eventually(self.online)
        self.assertTrue(self.sender.get("settings")["settings"]["ecosystem"])

        # That was one wish. Whoever turns it off here afterwards does not find it turned on again.
        self.sender.change(ecosystem=False)
        eventually(lambda: not self.online())
        self.sender.stop()
        self.sender.start(configure=False)
        time.sleep(2)
        self.assertEqual((self.shown()["state"], self.online()), ("off", False))
        self.operator.core("modules.remove", module_id="onyx.transfer")
        connect()
        eventually(self.online)


@unittest.skipIf(missing(), missing())
class DescriptionTest(unittest.IsolatedAsyncioTestCase):
    async def test_the_program_describes_itself_as_the_adapter_does(self):
        """``UPDATE_MANIFEST=1`` writes the file, which the desktop application contains."""
        from backend.config import APP_VERSION
        from backend.ecosystem import VIEWS
        from backend.ecosystem.module import PROGRAM, Adapter

        with tempfile.TemporaryDirectory() as directory:
            adapter = Adapter(None, APP_VERSION, Path(directory), [PROGRAM], list(VIEWS), None)
        present = json.dumps(adapter.module.manifest, indent=2, ensure_ascii=False) + "\n"
        if os.environ.get("UPDATE_MANIFEST"):
            DESCRIPTION.write_text(present, "utf-8", newline="\n")
        self.assertEqual(DESCRIPTION.read_text("utf-8"), present)


class WithoutEcosystemTest(TransferTest):
    def test_transfer_works_alone_and_has_only_its_own_rules_then(self):
        # Switched on, but Core is gone. Nobody could tell Transfer about a lock, so it uses no network.
        self.stop_core()
        eventually(lambda: self.sender.get("state")["remote_access"]["reason"] == "unknown")
        path = self.file("never.bin")
        body = {"recipients": [self.laptop], "files": [str(path)]}
        self.assertEqual(self.sender.request("transfers/send", body, "POST")[0], 409)

        # The user can always end the connection, and needs no Hub for that.
        self.sender.change(ecosystem=False)
        self.assertEqual(self.sender.get("state")["remote_access"], {"managed": False, "reason": None})
        self.send("first.bin", 1)
        self.send("second.bin", 2)
        self.assertEqual(self.sender.get("history?status=completed")["total"], 2)

    def test_connecting_does_not_interrupt_what_is_running(self):
        self.sender.change(ecosystem=False, send_limit=2)
        path = self.file("long.bin", 6 * 1024 * 1024)
        self.sender.post("transfers/send", {"recipients": [self.laptop], "files": [str(path)]})
        self.receiver.answer(self.receiver.offer(path.name))
        eventually(lambda: any(t["transferred_bytes"] for t in self.sender.get("state")["transfers"]))
        self.sender.change(ecosystem=True)
        self.assertEqual(self.sender.get("state")["remote_access"]["reason"], "unknown")
        self.admit()
        eventually(lambda: self.sender.get("history?status=completed")["total"] == 1)

    def send(self, name: str, completed: int) -> None:
        path = self.file(name)
        self.sender.post("transfers/send", {"recipients": [self.laptop], "files": [str(path)]})
        self.receiver.answer(self.receiver.offer(path.name))
        eventually(lambda: self.receiver.get("history?status=completed")["total"] == completed)
        self.assertEqual((self.receiver.received / name).read_bytes(), path.read_bytes())


if __name__ == "__main__":
    unittest.main()
