"""The private key of this device, kept with the key store of the system.

Whoever has the key can pretend to be this device at every device that trusts it. So a copy of the profile,
for example in a backup, must not contain it in a form that anybody can use. Until version 1.1 it did.

On Windows the file is encrypted by DPAPI for the present user. On Linux the key lies in the Secret Service of the
desktop, and the file only says so. Both protect a copy of the files and other users of the computer. They do not
protect against a program that runs as the same user.

Without a key store, the key stays in a file that only the user can read, and the settings say it.
"""

import base64
import ctypes
import json
import logging
import sys

from cryptography.hazmat.primitives import serialization

logger = logging.getLogger(__name__)
PURPOSE = b"ONYX Transfer: private key of this device"


class KeyUnavailableError(RuntimeError):
    """The key exists, but it cannot be opened. It is never replaced by a new one without the user."""


class DataProtection:
    """The key store of Windows. Only the same user can open what it has encrypted."""

    name = "dpapi"
    NO_QUESTIONS = 1

    class Blob(ctypes.Structure):
        _fields_ = [("size", ctypes.c_uint32), ("data", ctypes.POINTER(ctypes.c_char))]

        @classmethod
        def of(cls, content):
            buffer = ctypes.create_string_buffer(content, len(content))
            return cls(len(content), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_char)))

    def _call(self, function, content):
        result = self.Blob()
        source, purpose = self.Blob.of(content), self.Blob.of(PURPOSE)
        if not function(
            ctypes.byref(source), None, ctypes.byref(purpose), None, None, self.NO_QUESTIONS, ctypes.byref(result)
        ):
            raise ctypes.WinError()
        try:
            return ctypes.string_at(result.data, result.size)
        finally:
            ctypes.memset(result.data, 0, result.size)
            free = ctypes.windll.kernel32.LocalFree
            free.argtypes = [ctypes.c_void_p]
            free(result.data)

    def protect(self, _name, secret):
        return self._call(ctypes.windll.crypt32.CryptProtectData, secret)

    def open(self, _name, content):
        return self._call(ctypes.windll.crypt32.CryptUnprotectData, content)

    def forget(self, _name):
        """The file was everything."""


class SecretService:
    """The key store of a Linux desktop, such as GNOME Keyring or KWallet. The key itself lies there."""

    name = "secret-service"

    @staticmethod
    def _attributes(name):
        return {"application": "app.onyx.transfer", "device": name}

    def _run(self, work):
        import secretstorage

        try:
            connection = secretstorage.dbus_init()
            try:
                collection = secretstorage.get_default_collection(connection)
                # The desktop asks the user, if this is needed at all.
                if collection.is_locked() and collection.unlock():
                    raise OSError("The key store of the desktop is locked.")
                return work(collection)
            finally:
                connection.close()
        except secretstorage.exceptions.SecretStorageException as error:
            raise OSError(f"The key store of the desktop does not answer: {error}") from error

    def protect(self, name, secret):
        def store(collection):
            label = "ONYX Transfer: private key of this device"
            collection.create_item(label, self._attributes(name), secret, replace=True)

        self._run(store)
        return b""

    def open(self, name, _content):
        def find(collection):
            item = next(collection.search_items(self._attributes(name)), None)
            if item is None:
                raise OSError("The key store of the desktop does not have the key of this device.")
            return item.get_secret()

        return self._run(find)

    def forget(self, name):
        def delete(collection):
            for item in collection.search_items(self._attributes(name)):
                item.delete()

        self._run(delete)


def system_store():
    if sys.platform == "win32":
        return DataProtection()
    if sys.platform == "linux":
        try:
            import secretstorage  # noqa: F401
        except ImportError:
            return None
        return SecretService()
    return None


def belongs_to(pem, certificate):
    """Whether this is the private key of a certificate."""
    try:
        key = serialization.load_pem_private_key(pem, password=None)
    except (ValueError, TypeError):
        return False
    return key.public_key().public_numbers() == certificate.public_key().public_numbers()


class DeviceKey:
    """The file of the key and the way back to it."""

    def __init__(self, directory, write, store):
        self.plain_path = directory / "device.key"
        self.sealed_path = directory / "device.key.sealed"
        self.write = write
        self.store = store
        self.pem = None

    def exists(self):
        return self.plain_path.is_file() or self.sealed_path.is_file()

    @property
    def protection(self):
        """How the key lies on the disk: `system` or `file`."""
        return "file" if self.plain_path.is_file() else "system"

    def _read_plain(self, certificate):
        pem = self.plain_path.read_bytes()
        return pem if belongs_to(pem, certificate) else None

    def _read_sealed(self, certificate):
        """The key as it can be read again now, or an error that says why it cannot."""
        try:
            saved = json.loads(self.sealed_path.read_text("utf-8"))
            if saved["version"] != 1:
                raise ValueError("a newer version has written it")
            if self.store is None or saved["store"] != self.store.name:
                raise OSError("the key store that has protected it is missing")
            pem = self.store.open(saved["name"], base64.b64decode(saved["content"], validate=True))
        except (OSError, ValueError, KeyError, TypeError) as error:
            raise KeyUnavailableError(f"The key of this device cannot be opened: {error}") from error
        if not belongs_to(pem, certificate):
            raise KeyUnavailableError("The key of this device does not belong to its certificate.")
        return pem

    def load(self, certificate, name):
        """Read the key. One without protection moves into the key store, and its file goes only after that has worked."""
        plain = self._read_plain(certificate) if self.plain_path.is_file() else None
        if plain is None:
            if not self.sealed_path.is_file():
                raise KeyUnavailableError("The key of this device does not belong to its certificate.")
            self.pem = self._read_sealed(certificate)
            return
        self.pem = plain
        self._protect(certificate, name)

    def create(self, pem, certificate, name):
        """Keep a new key. It only touches the disk without protection if there is no key store."""
        self.pem = pem
        if not self._protect(certificate, name):
            self.write(self.plain_path, pem)

    def _protect(self, certificate, name):
        if self.store is None:
            return False
        try:
            content = base64.b64encode(self.store.protect(name, self.pem)).decode("ascii")
            saved = {"version": 1, "store": self.store.name, "name": name, "content": content}
            self.write(self.sealed_path, json.dumps(saved).encode())
            if self._read_sealed(certificate) != self.pem:
                raise OSError("the key store has returned something else")
        except (OSError, KeyUnavailableError):
            # The old file is still there, and the settings tell the user about it.
            logger.warning("The key of this device could not be moved into the key store", exc_info=True)
            self.sealed_path.unlink(missing_ok=True)
            return False
        self.plain_path.unlink(missing_ok=True)
        return True

    def forget(self):
        """Delete the key everywhere on this computer."""
        name = None
        try:
            name = json.loads(self.sealed_path.read_text("utf-8"))["name"]
        except (OSError, ValueError, KeyError, TypeError):
            pass
        if name is not None and self.store is not None:
            try:
                self.store.forget(name)
            except OSError:
                logger.warning("The old key could not be deleted in the key store", exc_info=True)
        self.plain_path.unlink(missing_ok=True)
        self.sealed_path.unlink(missing_ok=True)
        self.pem = None
