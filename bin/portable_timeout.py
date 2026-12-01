#!/usr/bin/env python3
"""
Portable GNU-compatible `timeout` utility for macOS and Linux.

Why this exists:
  1. macOS ships without GNU coreutils `timeout`, breaking `tools/check.sh` (which expects exit code 124).
  2. Naive `perl -e 'alarm N; exec @ARGV' lake env lean ...` only kills `lake` and leaves orphaned child
     `lean` processes running at 100% CPU for 18+ minutes.
  3. Launching in a new session (`start_new_session=True`) and signaling the entire process group via
     `os.killpg` guarantees zero leaked `lean` processes and exact GNU exit codes (124 on timeout).
"""
import os
import signal
import subprocess
import sys


def parse_duration(raw: str) -> float:
    s = raw.strip()
    mult = 1.0
    if s.endswith("s"):
        s = s[:-1]
    elif s.endswith("m"):
        mult, s = 60.0, s[:-1]
    elif s.endswith("h"):
        mult, s = 3600.0, s[:-1]
    elif s.endswith("d"):
        mult, s = 86400.0, s[:-1]
    return float(s) * mult


def _parse_signal(spec: str) -> int:
    s = spec.strip().upper()
    if s.isdigit():
        return int(s)
    if not s.startswith("SIG"):
        s = "SIG" + s
    return getattr(signal, s, signal.SIGTERM)


def main(argv=None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    kill_after = 5.0
    term_sig = signal.SIGTERM
    preserve_status = False

    i = 0
    while i < len(args) and args[i].startswith("-"):
        flag = args[i]
        if flag == "--":
            i += 1
            break
        if flag in ("-k", "--kill-after") and i + 1 < len(args):
            kill_after = parse_duration(args[i + 1])
            i += 2
        elif flag.startswith("--kill-after="):
            kill_after = parse_duration(flag.split("=", 1)[1])
            i += 1
        elif flag in ("-s", "--signal") and i + 1 < len(args):
            term_sig = _parse_signal(args[i + 1])
            i += 2
        elif flag.startswith("--signal="):
            term_sig = _parse_signal(flag.split("=", 1)[1])
            i += 1
        elif flag == "--preserve-status":
            preserve_status = True
            i += 1
        elif flag in ("--foreground", "-v", "--verbose"):
            i += 1
        else:
            i += 1

    if i + 2 > len(args):
        sys.stderr.write("Usage: timeout [OPTION] DURATION COMMAND [ARG]...\n")
        return 125

    try:
        secs = parse_duration(args[i])
    except ValueError:
        sys.stderr.write(f"timeout: invalid time interval '{args[i]}'\n")
        return 125

    cmd = args[i + 1 :]
    try:
        proc = subprocess.Popen(cmd, start_new_session=True)
    except FileNotFoundError:
        sys.stderr.write(f"timeout: failed to run command '{cmd[0]}': No such file or directory\n")
        return 127
    except PermissionError:
        sys.stderr.write(f"timeout: failed to run command '{cmd[0]}': Permission denied\n")
        return 126

    try:
        return proc.wait(timeout=secs)
    except subprocess.TimeoutExpired:
        for idx, sig in enumerate((term_sig, signal.SIGKILL)):
            try:
                os.killpg(proc.pid, sig)
            except ProcessLookupError:
                break
            wait_s = kill_after if idx == 0 and kill_after > 0 else 5.0
            try:
                proc.wait(timeout=wait_s)
                break
            except subprocess.TimeoutExpired:
                continue
        if preserve_status and proc.returncode is not None:
            return proc.returncode if proc.returncode >= 0 else 128 + (-proc.returncode)
        return 124


if __name__ == "__main__":
    sys.exit(main())
