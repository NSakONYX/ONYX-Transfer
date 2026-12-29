"""Two real backends on this computer, one of them connected to a real ONYX Core.

The tests need a built engine, the SDK of the ecosystem and the program ``onyx-core``:

    pip install vendor/onyx_sdk-*.whl
    ONYX_CORE_BIN      the program onyx-core
    ONYX_ENGINE_PATH   the engine, if it is not in engine/target/debug

Nothing touches the profile of the user, and the backends do not announce themselves in the network.
Only one receiver can run on a computer, because the port is fixed.
"""

import json
import os
import queue
import secrets
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

try:
    from onyx_sdk.testing import PATIENCE, CoreTest, core_program, eventually
except ImportError:
    CoreTest, PATIENCE, core_program, eventually = unittest.TestCase, 20.0, None, None

ROOT = Path(__file__).resolve().parents[2]
RECEIVER_PORT = 7878
RECEIVER_ADDRESS = f"127.0.0.1:{RECEIVER_PORT}"


def engine() -> Path:
    name = "engine.exe" if sys.platform == "win32" else "engine"
    return Path(os.environ.get("ONYX_ENGINE_PATH") or ROOT / "engine/target/debug" / name)


def missing() -> str | None:
    """What the tests still need."""
    if core_program is None:
        return "Install the SDK of the ecosystem from vendor"
    try:
        core_program()
    except RuntimeError as error:
        return str(error)
    return None if engine().is_file() else "Build the engine"


def port_is_free() -> bool:
    with socket.socket() as probe:
        if os.name != "nt":
            # The connections of the last test may still be waiting for their end.
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind(("127.0.0.1", RECEIVER_PORT))
        except OSError:
            return False
        return True


class Backend:
    """A backend of ONYX Transfer with a profile of its own. ``home`` connects it to a Core."""

    def __init__(self, directory: Path, name: str, *, receives: bool, home: Path | None = None):
        self.directory = directory / name
        self.profile = self.directory / "profile"
        self.received = self.directory / "received"
        self.name, self.receives, self.home = name, receives, home
        self.process: subprocess.Popen[str] | None = None

    def start(self, *, configure: bool = True, connects: bool | None = None) -> "Backend":
        """``configure`` writes the usual settings. Without it, those of the user stay.

        ``connects`` says whether the connection with the ecosystem is switched on, as usual if there is a home.
        """
        self.profile.mkdir(parents=True, exist_ok=True)
        self.token = secrets.token_hex(32)
        environment = {
            **os.environ,
            "ONYX_DATA_DIR": str(self.profile),
            "ONYX_ENGINE_PATH": str(engine()),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        if configure:
            connects = self.home is not None if connects is None else connects
            values = (self.name, self.received, self.receives, connects)
            subprocess.run(
                [sys.executable, "-c", SETTINGS, *map(str, values)],
                cwd=ROOT,
                env=environment,
                check=True,
            )
        # Without a Core of the test, there must be none: the one of the user is no part of this.
        environment["ONYX_HOME"] = str(self.home or self.directory / "no-core")
        self.log = tempfile.TemporaryFile()  # noqa: SIM115
        self.process = subprocess.Popen(
            [sys.executable, "-m", "backend.desktop"],
            cwd=ROOT,
            env=environment,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=self.log,
            text=True,
            encoding="utf-8",
        )
        lines: queue.Queue[str] = queue.Queue()
        output = self.process.stdout

        def read() -> None:
            try:
                for line in output:
                    lines.put(line)
            except ValueError:
                pass  # The test has closed it.

        threading.Thread(target=read, daemon=True).start()
        self.process.stdin.write(self.token + "\n")
        self.process.stdin.flush()
        try:
            event = json.loads(lines.get(timeout=30))
        except queue.Empty:
            raise AssertionError(f"{self.name} did not start: {self.output()}") from None
        if event["event"] != "desktop_ready":
            raise AssertionError(f"{event} {self.output()}")
        self.port = event["port"]
        if self.receives:
            eventually(lambda: self.get("state")["receiver"]["status"] == "listening")
        return self

    def output(self) -> str:
        self.log.seek(0)
        return self.log.read().decode("utf-8", "replace")

    def stop(self) -> None:
        """Close it as the desktop application does."""
        if self.process and self.process.poll() is None:
            self.process.stdin.close()
            try:
                self.process.wait(20)
            except subprocess.TimeoutExpired:
                self.kill()
        self.close()

    def kill(self) -> None:
        self.process.kill()
        self.process.wait()
        self.close()

    def close(self) -> None:
        if self.process:
            self.process.stdin.close()
            self.process.stdout.close()
            self.log.close()
            self.process = None

    def request(self, path: str, body=None, method: str | None = None):
        headers = {"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"}
        data = None if body is None else json.dumps(body).encode()
        url = f"http://127.0.0.1:{self.port}/api/{path}"
        request = Request(url, data=data, method=method, headers=headers)
        try:
            with build_opener(ProxyHandler({})).open(request, timeout=20) as response:
                return response.status, json.load(response)
        except HTTPError as error:
            return error.code, json.load(error)

    def get(self, path: str):
        code, answer = self.request(path)
        assert code == 200, answer
        return answer

    def post(self, path: str, body=None):
        code, answer = self.request(path, body, "POST")
        assert code in (200, 202), answer
        return answer

    def change(self, **settings) -> None:
        current = self.get("settings")["settings"]
        code, answer = self.request("settings", current | settings, "PUT")
        assert code == 200, answer

    def trust(self, other: "Backend") -> str:
        """Pair with another device, as both users would do it."""
        identity = other.get("identity")
        self.post(
            "peers",
            {
                "name": other.name,
                "expected_fingerprint": identity["fingerprint"],
                "certificate_pem": identity["certificate_pem"],
                "ca_pem": identity["ca_pem"],
            },
        )
        return identity["fingerprint"]

    def offer(self, filename: str | None = None):
        """The next request that waits for the user of this device."""

        def find():
            for request in self.get("requests"):
                if request["status"] == "pending" and filename in (None, request["filename"]):
                    return request

        return eventually(find)

    def answer(self, request, accept: bool = True) -> None:
        self.post(f"requests/{request['id']}/decision", {"accept": accept})


SETTINGS = """
import sys
from pathlib import Path
from backend.config import DATABASE_PATH
from backend.database import Database
database = Database(DATABASE_PATH)
database.initialize()
name, received, receives, connects = sys.argv[1:]
Path(received).mkdir(parents=True, exist_ok=True)
database.update_settings(database.get_settings() | {
    "device_name": name, "receive_directory": received, "incoming_transfers": receives == "True",
    "automatic_discovery": False, "incoming_pairing": False, "notifications": False,
    "ecosystem": connects == "True",
})
"""


def pair(sender: Backend, receiver: Backend) -> str:
    """Pair two backends as both users would do it, and return the identity of the receiver.

    A sender with a home is connected with the ecosystem afterwards. Its network is closed until Core has answered.
    """
    identity = sender.trust(receiver)
    receiver.trust(sender)
    # "Connect by IP": without announcements in the network, the address must be known.
    sender.post("connection", {"address": RECEIVER_ADDRESS, "expected": identity})
    eventually(
        lambda: any(
            profile["fingerprint"] == identity and profile["address"]
            for profile in sender.get("state")["device_profiles"]
        )
    )
    if sender.home is not None:
        sender.change(ecosystem=True)
    return identity


@unittest.skipIf(missing(), missing())
class TransferTest(CoreTest):
    """A sender that is connected to the ecosystem and a receiver that is not."""

    def setUp(self):
        if not port_is_free():
            self.skipTest("Another ONYX Transfer uses the port of the receiver")
        super().setUp()
        directory = tempfile.TemporaryDirectory(prefix="onyx-transfer-", ignore_cleanup_errors=True)
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name).resolve()
        self.receiver = self.backend("Laptop", receives=True)
        self.sender = self.backend("Desktop", receives=False, home=self.home.path, connects=False)
        self.laptop = pair(self.sender, self.receiver)

    def backend(self, name: str, *, connects: bool | None = None, **options) -> Backend:
        backend = Backend(self.directory, name, **options).start(connects=connects)
        self.addCleanup(backend.stop)
        return backend

    def admit(self) -> None:
        """The user lets ONYX Transfer into the ecosystem."""

        def find():
            for request in self.operator.core("modules.list")["pending"]:
                if request["module_id"] == "onyx.transfer":
                    return request["request_id"]

        self.operator.core("modules.approve", request_id=eventually(find), grants=[])
        eventually(self.online)

    def online(self) -> bool:
        modules = self.operator.core("modules.list")["modules"]
        return any(m["id"] == "onyx.transfer" and m["status"] == "online" for m in modules)

    def client(self, name: str, *permissions: str):
        module = self.module(name)
        for permission in permissions:
            module.requires(permission)
        return self.join(module)

    def file(self, name: str, size: int = 200_000) -> Path:
        path = self.directory / "files" / name
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(os.urandom(size))
        return path
