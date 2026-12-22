#!/usr/bin/env python3
"""Sandbox entrypoint: copy PREDICTED.json to the output directory.

Offline, stdlib only. The manifest is anchored to the program directory
(via ``__file__``), never to the current working directory, so the entry
behaves identically no matter where the runner launches it from.

Contract:
- Reads ``PREDICTED.json`` next to this file (falling back to
  ``$MAKEFUN_BOT_DIR`` and then ``/bot``) as raw bytes.
- Writes those exact bytes, unmodified, to ``PREDICTED.json`` in the
  first writable output directory (``$MAKEFUN_OUTPUT_DIR``, then
  ``/output``, then ``./output``, then ``<program dir>/output``).
- Sets the written file mode to ``0o644`` and exits ``0`` on success.
"""

import os
import sys

_PROGRAM_DIR = os.path.dirname(os.path.abspath(__file__))
if _PROGRAM_DIR not in sys.path:
    sys.path.insert(0, _PROGRAM_DIR)


def _manifest_bytes() -> bytes:
    """Return the raw PREDICTED.json bytes, anchored to __file__ first."""
    candidates: list[str] = [os.path.join(_PROGRAM_DIR, "PREDICTED.json")]
    bot_dir = os.environ.get("MAKEFUN_BOT_DIR")
    if bot_dir:
        candidates.append(os.path.join(bot_dir, "PREDICTED.json"))
    candidates.append(os.path.join("/bot", "PREDICTED.json"))
    last_err: OSError | None = None
    for path in candidates:
        try:
            with open(path, "rb") as fh:
                return fh.read()
        except OSError as exc:
            last_err = exc
    assert last_err is not None  # candidates is never empty
    raise last_err


def _output_candidates() -> list[str]:
    """Output directories in priority order; first writable one wins."""
    candidates: list[str] = []
    env_dir = os.environ.get("MAKEFUN_OUTPUT_DIR")
    if env_dir:
        candidates.append(env_dir)
    candidates.append("/output")
    # ./output relative to cwd -- but when cwd is "/" that is just /output
    # again, so the final fallback is <program dir>/output.
    cwd_output = os.path.join(os.getcwd(), "output")
    if cwd_output not in candidates:
        candidates.append(cwd_output)
    program_output = os.path.join(_PROGRAM_DIR, "output")
    if program_output not in candidates:
        candidates.append(program_output)
    return candidates


def main() -> int:
    """Copy the manifest byte-for-byte; return 0 on success."""
    data: bytes = _manifest_bytes()
    last_err: OSError | None = None
    for out_dir in _output_candidates():
        try:
            os.makedirs(out_dir, exist_ok=True)
            dest = os.path.join(out_dir, "PREDICTED.json")
            with open(dest, "wb") as fh:
                fh.write(data)
            os.chmod(dest, 0o644)
            return 0
        except OSError as exc:
            last_err = exc
            continue
    assert last_err is not None  # _output_candidates() is never empty
    raise last_err


if __name__ == "__main__":
    sys.exit(main())
