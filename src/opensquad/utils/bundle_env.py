"""Keep PyInstaller bundle directories out of child-process library paths.

On Linux the bootloader prepends the bundle directory to ``LD_LIBRARY_PATH``
and never restores it.  Every child then resolves ``libssl.so.3`` /
``libcrypto.so.3`` to the (old) copies under ``_internal/``: a system Python
fails every TLS handshake with CERTIFICATE_VERIFY_FAILED, and system tools such
as ``curl`` or ``pacman`` die with ``version `OPENSSL_3.2.0' not found``.

A frozen child re-injects its own path when it boots, so stripping the bundle
entries before spawning is safe.
"""

from __future__ import annotations

import os
import sys
from collections.abc import MutableMapping

_INTERNAL_DIR = "_internal"


def is_bundle_path(entry: str) -> bool:
    """True when ``entry`` lives inside the PyInstaller bundle."""
    if not entry:
        return False
    if _INTERNAL_DIR in os.path.normpath(entry).split(os.sep):
        return True
    if not getattr(sys, "frozen", False):
        return False
    bundle_root = os.path.normcase(os.path.dirname(os.path.abspath(sys.executable)))
    candidate = os.path.normcase(os.path.abspath(entry))
    return candidate == bundle_root or candidate.startswith(bundle_root + os.sep)


def sanitize_library_path(env: MutableMapping[str, str], name: str = "LD_LIBRARY_PATH") -> None:
    """Drop bundle directories from ``env[name]`` in place."""
    raw = env.get(name, "")
    if not raw:
        return
    kept = [p for p in raw.split(os.pathsep) if p and not is_bundle_path(p)]
    if kept:
        env[name] = os.pathsep.join(kept)
    else:
        env.pop(name, None)
