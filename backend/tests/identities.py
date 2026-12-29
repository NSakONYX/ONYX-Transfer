"""Identities of devices for tests that speak the protocol of the engine themselves."""

import os
import tempfile
from pathlib import Path

from backend.security import DeviceSecurity


def use_identity(context, identity):
    """Let a TLS connection use the identity of a device, given by its directory or already open.

    Python takes a private key only from a file, so this one exists for a moment.
    """
    if not isinstance(identity, DeviceSecurity):
        identity = DeviceSecurity(Path(identity))
    if identity.key.pem is None:
        identity.initialize()
    descriptor, path = tempfile.mkstemp(suffix=".key")
    try:
        with os.fdopen(descriptor, "wb") as file:
            file.write(identity.key.pem)
        context.load_cert_chain(identity.cert_path, path)
    finally:
        os.unlink(path)
