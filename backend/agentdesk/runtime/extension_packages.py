"""Read-only bridge to the application's existing Tools-owned format-1 verifier.

No validation algorithm is duplicated. Source layouts carry scripts/ and schemas/;
packaged layouts that omit those assets fail closed. Only application-owned Python
modules are loaded, never a module or path from an uploaded archive.
"""
from __future__ import annotations

import builtins
import importlib.util
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

_ASSETS = Path(__file__).resolve().parents[3]
_LOCK = threading.RLock()
_VALIDATOR = None


def _validator():
    global _VALIDATOR
    with _LOCK:
        if _VALIDATOR is not None:
            return _VALIDATOR
        loaded = {}
        def controlled_import(name, globals=None, locals=None, fromlist=(), level=0):
            if level == 0 and name in loaded:
                return loaded[name]
            return builtins.__import__(name, globals, locals, fromlist, level)
        for name in ('tool_lint', 'package_contract', 'adpkg'):
            path = _ASSETS / 'scripts' / (name + '.py')
            if not path.is_file() or path.is_symlink():
                raise ModuleNotFoundError('Application package-validation assets unavailable')
            qualified = 'agentdesk._extension_validation_' + name
            spec = importlib.util.spec_from_file_location(qualified, path)
            module = importlib.util.module_from_spec(spec)
            module.__dict__['__builtins__'] = {**vars(builtins), '__import__': controlled_import}
            # dataclasses inspects its defining module; private names avoid polluting
            # the normal adpkg/tool_lint/package_contract import namespaces.
            sys.modules[qualified] = module
            try:
                exec(compile(path.read_bytes(), str(path), 'exec'), module.__dict__)
            except Exception:
                sys.modules.pop(qualified, None)
                raise
            loaded[name] = module
        for name in ('skill-package.schema.json', 'tool-manifest.schema.json', 'package-preview.schema.json'):
            path = _ASSETS / 'schemas' / name
            if not path.is_file() or path.is_symlink():
                raise ModuleNotFoundError('Application package-validation schemas unavailable')
        if not callable(getattr(loaded['adpkg'], '_preview', None)):
            raise ModuleNotFoundError('Finalized package-preview contract unavailable')
        _VALIDATOR = loaded['adpkg']
        return _VALIDATOR


def verify_bytes(raw: bytes, *, trust_paths):
    class MemoryArchive:
        # Existing verify(path, trust_paths) only needs these read-only methods.
        # Preserve that shared validation implementation without a temporary file.
        def resolve(self, strict=False):
            return self

        def stat(self):
            return SimpleNamespace(st_size=len(raw))

        def read_bytes(self):
            return raw

    return _validator().verify(MemoryArchive(), trust_paths)


def preview_result(verified):
    """Use Tools' lossless offline result; verification never grants activation."""
    return _validator()._preview(verified.manifest, 'verified',
                                 verified.package_sha256, verified.signer)
