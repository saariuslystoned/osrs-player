"""Stage a positive amount in the open RuneLite Development bank prompt."""
import argparse
import fcntl
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time

PROFILE = Path.home() / "Library/Application Support/FreeRunescape/RuneLite Development/.runelite"
TERMINAL = Path.home() / "osrs-terminal/bin/osrs-term"


def prompt_value(state):
    prompt = state.get("input_prompt", {})
    age = time.time_ns() // 1_000_000 - state.get("ts_ms", 0)
    if not (0 <= age <= 1500 and state.get("logged_in") and state.get("bank", {}).get("open")
            and prompt.get("open") and prompt.get("input_type") == 7 and prompt.get("title") == "Enter amount:"):
        raise ValueError("A fresh, open bank amount prompt is required")
    value = prompt["value"].strip().removesuffix("*").strip().replace(",", "")
    if not re.fullmatch("[0-9]*", value):
        raise ValueError("The bank prompt contains unexpected text")
    return value


def stage(amount, snapshot, directory):
    if not re.fullmatch("[1-9][0-9]{0,9}", amount) or int(amount) > 2147483647:
        raise ValueError("Expected a positive 32-bit decimal amount")
    # Check context before even attempting the mailbox.
    initial = prompt_value(snapshot())
    if initial == amount:
        return {"status": "verified", "value": amount, "submitted": False}
    if initial:
        raise ValueError("A different amount is already staged")
    ready = directory / "ready"
    if not ready.is_file():
        raise ValueError("No active Bank Amount helper for this prompt")
    with (directory / "writer.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        generation = ready.read_text().strip()
        for i in range(len(amount)):
            before, after = amount[:i], amount[:i + 1]
            if ready.read_text().strip() != generation or prompt_value(snapshot()) != before:
                raise ValueError("The bank prompt changed before dispatch")
            with tempfile.NamedTemporaryFile("w", dir=directory, delete=False) as out:
                out.write(f"{generation}\n{time.time_ns() // 1_000_000}\n{after}\n")
                temp = out.name
            os.replace(temp, directory / "request")
            deadline = time.monotonic() + 2.5
            while time.monotonic() < deadline:
                if ready.read_text().strip() != generation:
                    raise ValueError("The original prompt closed")
                observed = prompt_value(snapshot())
                if observed == after:
                    break
                if observed != before:
                    raise ValueError("Prompt contents diverged; inspect the amount before continuing")
                time.sleep(0.06)
            else:
                raise ValueError(f"Digit {i+1} was not acknowledged; {i} digits verified")
        return {"status": "verified", "value": amount, "submitted": False}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("amount")
    args = parser.parse_args()
    sys.path.insert(0, str(Path(os.environ.get("OSRS_TERMINAL_BIN", TERMINAL)).resolve().parent.parent / "src"))
    from osrs_terminal.rpc_client import RuneLiteRpcClient
    try:
        result = stage(args.amount, RuneLiteRpcClient(timeout=0.5).snapshot, PROFILE / "freerunescape-bank-input")
    except (OSError, ValueError, KeyError) as error:
        print(json.dumps({"status": "unverified", "reason": str(error), "submitted": False}))
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
