import asyncio
import json
import os
import subprocess

from .config import ENGINE_PATH, PACKAGED
from .security import PRIVATE_KEY

# The commands of the engine that talk to other devices, and those of them that have a device at the other end.
SESSIONS = {
    "server", "client", "client-folder", "client-folder-update", "resume", "link", "file-request"
}
# The connections that this device opens itself. The receiver waits for others, and can have none.
CALLS = SESSIONS - {"server"}
NETWORK = SESSIONS | {"advertise", "discover"}
END_SECONDS = 5


class EngineBridge:
    def __init__(self, access=None):
        # Decides whether the network may be used at all, see `remote_access`.
        self.access = access
        # The running processes that use it, with their command and their environment.
        self.network = {}

    def running(self, commands=NETWORK):
        """The processes with these commands. What has ended is forgotten."""
        self.network = {
            process: command for process, command in self.network.items() if process.returncode is None
        }
        return [process for process, (name, _) in self.network.items() if name in commands]

    async def end_network(self, manager, devices=None):
        """End every process that uses the network, or those that can have a connection with these devices."""
        def concerned():
            return [
                process for process in self.running()
                # The receiver can serve several devices. Its other senders can resume their transfers.
                if devices is None or self.network[process][0] == "server"
                or self.network[process][1] in devices
            ]

        for job_id, process in list(manager.processes.items()):
            if process in concerned():
                manager.jobs[job_id]["stop_requested"] = True
        for process in concerned():
            if process.stdin is not None:
                # The engine ends as soon as nobody can give it orders any more.
                process.stdin.close()
        deadline = asyncio.get_running_loop().time() + END_SECONDS
        while (left := concerned()) and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.05)
        for process in left:
            try:
                process.kill()
            except ProcessLookupError:
                pass
        while concerned():
            await asyncio.sleep(0.05)

    async def start(self, arguments, environment=None):
        """Start the engine. Its private key goes through its input, so that no other program can read it."""
        uses_network = arguments[0] in NETWORK
        if uses_network and self.access is not None:
            self.access.require_open()
        environment = dict(environment or {})
        private_key = environment.pop(PRIVATE_KEY, None)
        process = await self._launch(arguments, environment | ({"ONYX_TLS_KEY": "-"} if private_key else {}))
        if uses_network:
            self.network[process] = arguments[0], environment.get("ONYX_EXPECTED_PEER")
        try:
            if private_key:
                process.stdin.write(json.dumps(private_key.decode("ascii")).encode("ascii") + b"\n")
                await process.stdin.drain()
            # The lock can have come while the process started.
            if uses_network and self.access is not None:
                self.access.require_open()
        except ConnectionError as error:
            await self._end(process)
            raise RuntimeError("The transfer engine has ended unexpectedly.") from error
        except BaseException:
            await self._end(process)
            raise
        return process

    @staticmethod
    async def _end(process):
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
        await process.wait()

    @staticmethod
    async def _launch(arguments, environment):
        if not ENGINE_PATH.is_file():
            raise FileNotFoundError(f"Rust engine not found: {ENGINE_PATH}")

        process_environment = os.environ.copy()

        process_environment.update(environment)
        process_environment["ONYX_MANAGED_ENGINE"] = "1"
        if PACKAGED and os.name == "posix":
            # PyInstaller prepends _internal for Python extensions. The native
            # engine uses the library search path from before Python started.
            original_library_path = process_environment.pop("LD_LIBRARY_PATH_ORIG", None)
            if original_library_path is None:
                process_environment.pop("LD_LIBRARY_PATH", None)
            else:
                process_environment["LD_LIBRARY_PATH"] = original_library_path

        return await asyncio.create_subprocess_exec(
            str(ENGINE_PATH),
            *arguments,
            cwd=str(ENGINE_PATH.parent),
            env=process_environment,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            limit=262144,
            **({"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}),
        )

    @staticmethod
    async def read_events(process):
        if process.stdout is None:
            raise RuntimeError("Engine stdout unavailable")

        async for line in process.stdout:
            if not line.strip():
                continue

            try:
                event = json.loads(line)

            except json.JSONDecodeError as error:
                raise RuntimeError("Invalid JSON received from engine") from error

            if not isinstance(event, dict):
                raise TypeError("Invalid engine event")

            yield event

    async def storage(self, arguments, directory, timeout=8):
        return await self.run(
            arguments, {"ONYX_RESUME_DIRECTORY": str(directory)}, timeout,
            "Unable to access partial transfers",
        )

    async def run(self, arguments, environment, timeout, failure):
        """Return the events of a command that ends by itself."""
        process = await self.start(arguments, environment)
        try:
            async with asyncio.timeout(timeout):
                events = [event async for event in self.read_events(process)]
                code = await process.wait()
        finally:
            if process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
                await process.wait()
        if code:
            message = next(
                (event["message"] for event in events if event["event"] == "error"),
                failure,
            )
            raise RuntimeError(message)
        return events

    @staticmethod
    async def send_decision(process, request_id, accept, base=None, files=None, busy=False):
        await EngineBridge.send_command(
            process, {"request_id": request_id, "accept": accept}
            | ({"base": base} if base is not None else {})
            | ({"files": files} if files is not None else {})
            | ({"busy": True} if busy else {})
        )

    @staticmethod
    async def relocate(process, request_id, receive_directory, by_type=False):
        await EngineBridge.send_command(
            process,
            {
                "command": "relocate",
                "request_id": request_id,
                "receive_directory": receive_directory,
                "by_type": by_type,
            },
        )

    @staticmethod
    async def send_stop(process, request_id, drain=False):
        await EngineBridge.send_command(
            process, {"command": "stop", "request_id": request_id, "drain": drain}
        )

    @staticmethod
    async def configure(
        process, device_name, receive_directory, bandwidth_limit, opposite_limit=None
    ):
        await EngineBridge.send_command(
            process,
            {
                "command": "configure",
                "device_name": device_name,
                "receive_directory": receive_directory,
                "bandwidth_limit": bandwidth_limit,
                "opposite_limit": opposite_limit,
            },
        )

    @staticmethod
    async def cancel_session(process, session_id):
        await EngineBridge.send_command(
            process, {"command": "cancel_session", "session_id": session_id}
        )

    @staticmethod
    async def pause_session(process, session_id):
        await EngineBridge.send_command(
            process, {"command": "pause_session", "session_id": session_id}
        )

    @staticmethod
    async def send_command(process, command):
        if process.stdin is None or process.stdin.is_closing():
            raise BrokenPipeError("Engine stdin unavailable")

        if process.returncode is not None:
            raise BrokenPipeError("Engine process already finished")

        data = (json.dumps(command) + "\n").encode("utf-8")

        process.stdin.write(data)

        await process.stdin.drain()
