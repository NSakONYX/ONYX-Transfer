# Vendored packages

| File | What it is | SHA-256 |
| --- | --- | --- |
| `onyx_sdk-0.9.0-py3-none-any.whl` | The Python SDK of ONYX Ecosystem. It connects ONYX Transfer to ONYX Hub, has no dependencies and is not on PyPI yet. | `10a26f199d41af4bbc4783d8da85233a23cc8f9b131ed94ba0ac7da22ff16617` |

The wheel is built from `sdk/python` in the repository of ONYX Ecosystem, with a fixed date, so that the same source
always gives the same file:

```sh
SOURCE_DATE_EPOCH=1798329600 python -m pip wheel --no-deps --wheel-dir vendor <ONYX Ecosystem>/sdk/python
```

After an update, change the name of the file and the hash in `scripts/requirements-windows.lock` and
`scripts/requirements-linux.lock`, and `NEEDED` in `backend/ecosystem/__init__.py` if Transfer uses something new. When the SDK is on PyPI, this directory can go away.
