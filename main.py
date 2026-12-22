#!/usr/bin/env python3
"""Sandbox entrypoint: copy PREDICTED.json to the output directory.

Offline, stdlib only. The manifest is anchored to the program directory
(via __file__), never to the current working directory.
"""

import os
import sys

_PROGRAM_DIR = os.path.dirname(os.path.abspath(__file__))
if _PROGRAM_DIR not in sys.path:
    sys.path.insert(0, _PROGRAM_DIR)


def _manifest_bytes():
    candidates = [os.path.join(_PROGRAM_DIR, "PREDICTED.json")]
    bot_dir = os.environ.get("MAKEFUN_BOT_DIR")
    if bot_dir:
        candidates.append(os.path.join(bot_dir, "PREDICTED.json"))
    candidates.append(os.path.join("/bot", "PREDICTED.json"))
    last_err = None
    for path in candidates:
        try:
            with open(path, "rb") as fh:
                return fh.read()
        except OSError as exc:
            last_err = exc
    raise last_err


def _output_candidates():
    candidates = []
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


def main():
    data = _manifest_bytes()
    last_err = None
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
    raise last_err


if __name__ == "__main__":
    sys.exit(main())
