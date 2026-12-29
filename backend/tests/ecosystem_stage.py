"""Two paired backends with temporary profiles, for the window tests of ONYX Hub and by hand.

``Desktop`` is connected to the Core of ``ONYX_HOME``. ``Laptop`` stands for another computer and
knows nothing about the ecosystem. The program prints a line when it is ready and for every request
on ``Laptop``, and accepts or declines the request with ``accept`` or ``decline`` on its input.
It ends with its input.
"""

import os
import sys
import tempfile
import threading
import time
from pathlib import Path

from ecosystem_support import Backend, missing, pair, port_is_free


def main() -> int:
    home = os.environ.get("ONYX_HOME")
    if problem := missing() or (None if home else "Set ONYX_HOME"):
        print(problem)
        return 2
    if not port_is_free():
        print("Close ONYX Transfer first")
        return 2
    with tempfile.TemporaryDirectory(prefix="onyx-stage-", ignore_cleanup_errors=True) as name:
        directory = Path(name).resolve()
        laptop = Backend(directory, "Laptop", receives=True)
        desktop = Backend(directory, "Desktop", receives=False, home=Path(home))
        try:
            laptop.start()
            desktop.start(connects=False)
            pair(desktop, laptop)
            print(f"ready {laptop.received}", flush=True)
            threading.Thread(target=announce, args=(laptop,), daemon=True).start()
            for line in sys.stdin:
                laptop.answer(laptop.offer(), accept=line.strip() == "accept")
        finally:
            desktop.stop()
            laptop.stop()
    return 0


def announce(laptop: Backend) -> None:
    known = set()
    while laptop.process:
        try:
            requests = laptop.get("requests")
        except OSError:
            return
        for request in requests:
            if request["status"] == "pending" and request["id"] not in known:
                known.add(request["id"])
                print(f"request {request['filename']}", flush=True)
        time.sleep(0.2)


if __name__ == "__main__":
    sys.exit(main())
