"""Type literal text into the logged-in Development game canvas and return its receipt."""
import argparse
import fcntl
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time
import unicodedata
import uuid

_TOOLS_DIR = Path(__file__).resolve().parent
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

try:
    from . import cua_backend
except ImportError:  # pragma: no cover - direct script execution
    import cua_backend  # type: ignore[no-redef]

PROFILE = Path.home() / "Library/Application Support/FreeRunescape/RuneLite Development/.runelite"
TERMINAL = Path.home() / "osrs-terminal/bin/osrs-term"


def entry_snapshot(rpc, bank_amount, wait_prompt):
    deadline = time.monotonic() + wait_prompt
    original_world = None
    while True:
        snapshot = rpc.snapshot()
        age = time.time_ns() // 1_000_000 - snapshot.get("ts_ms", 0)
        if not snapshot.get("logged_in") or not 0 <= age < 1500:
            raise ValueError("A fresh logged-in player is required")
        if not bank_amount:
            return snapshot
        world = snapshot["world"]
        if original_world is not None and world != original_world:
            raise ValueError("World changed while waiting for the bank amount prompt")
        original_world = world
        if not snapshot.get("bank", {}).get("open"):
            raise ValueError("The bank is not open")
        prompt = snapshot.get("input_prompt", {})
        if prompt.get("open"):
            if prompt.get("input_type") == 7 and prompt.get("title") == "Enter amount:":
                return snapshot
            raise ValueError("A different input prompt is open")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ValueError("The bank amount prompt is not open")
        time.sleep(min(0.12, remaining))


def cash(snapshot):
    def coins(items):
        return sum(i['qty'] for i in items if i['id'] == 995)
    return coins(snapshot['inventory']), coins(snapshot['bank']['items'])


def verify_withdrawal(rpc, before, amount, receipt):
    start_inventory, start_bank = cash(before)
    deadline = time.monotonic() + 3
    while True:
        current = entry_snapshot(rpc, False, 0)
        if current['world'] != before['world'] or not current['bank'].get('open'):
            break
        inventory, bank = cash(current)
        if (inventory - start_inventory, start_bank - bank) == (amount, amount):
            return dict(receipt, status='withdrawal_verified', inventory_gain=amount, bank_decrease=amount,
                        outcome_tick=current['tick'])
        if time.monotonic() >= deadline:
            break
        time.sleep(.10)
    return dict(receipt, status='withdrawal_unverified')


def _validate_enter_and_amount(s, text, amount, enter, enter_title, withdraw_coins):
    prompt = s.get("input_prompt") or {}
    if enter:
        if not (enter_title and prompt.get("open") and prompt.get("input_type", 0) > 0
                and prompt.get("title") == enter_title and prompt.get("value") == text):
            raise ValueError("Expected prompt title and staged text must both match")
        if withdraw_coins:
            selection = s.get("last_selection") or {}
            if (not re.fullmatch("[1-9][0-9]{0,9}", text) or int(text) > 2147483647
                    or not s.get("bank", {}).get("open") or prompt.get("input_type") != 7
                    or selection.get("option") != "Withdraw-X" or selection.get("target") != "Coins"
                    or cash(s)[1] < int(text)):
                raise ValueError("Expected Withdraw-X Coins and sufficient bank balance")
    if amount:
        if not re.fullmatch("[1-9][0-9]{0,9}", text) or int(text) > 2147483647:
            raise ValueError("Expected a positive 32-bit decimal amount")
        existing = prompt.get("value", "").removesuffix("*").strip().replace(",", "")
        if existing == text:
            return {"status": "verified", "submitted": False}
        if existing:
            raise ValueError("A different amount is already staged")
    return None


def _execute_via_cua(text, undo, amount, wait_prompt, enter_title, withdraw_coins, *, rpc=None, cua=None):
    enter = enter_title is not None
    if undo:
        raise ValueError("Undo requires the Development game typing plugin")
    cua_mod = cua or cua_backend
    rpc_client = rpc or cua_mod.RpcHttpClient(timeout=0.8)
    s = entry_snapshot(rpc_client, amount, wait_prompt)
    short_circuit = _validate_enter_and_amount(s, text, amount, enter, enter_title, withdraw_coins)
    if short_circuit is not None:
        return dict(short_circuit, backend="cua")
    prompt = s.get("input_prompt") or {}
    if not prompt.get("open"):
        raise ValueError("Refusing to type into public chat: no input_prompt is open")
    if enter:
        steps = [{"action": "press_key", "key": "return"}]
    else:
        staged = str(prompt.get("value") or "").removesuffix("*")
        if staged.casefold() == text.casefold():
            return {"status": "verified", "submitted": False, "already_staged": True, "backend": "cua"}
        steps = [{"action": "press_key", "key": "backspace"} for _ in range(min(32, len(staged)))]
        _char_keys = {" ": "space", "-": "minus", "'": "apostrophe", ".": "period", ",": "comma", "/": "slash"}
        for ch in text:
            low = ch.lower()
            if ("a" <= low <= "z") or ("0" <= low <= "9"):
                steps.append({"action": "press_key", "key": low})
            elif ch in _char_keys:
                steps.append({"action": "press_key", "key": _char_keys[ch]})
            else:
                steps.append({"action": "type_text", "text": ch})
    res = cua_mod.run_steps(steps, delay_ms=0 if enter else 75, foreground_fallback=True, rpc=rpc_client)
    receipt = {
        "status": "verified",
        "backend": "cua",
        "submitted": enter,
        "enter_dispatched": enter,
        "typed": text,
        "tick": res.get("tick", s.get("tick")),
        "step_count": res.get("step_count", len(steps)),
    }
    if withdraw_coins:
        return verify_withdrawal(rpc_client, s, int(text), receipt)
    return receipt


def execute(
    text,
    undo=False,
    amount=False,
    wait_prompt=0,
    enter_title=None,
    withdraw_coins=False,
    *,
    profile_dir=None,
    rpc=None,
    cua=None,
):
    enter = enter_title is not None
    if not 0 <= wait_prompt <= 10 or wait_prompt and not amount:
        raise ValueError("--wait-prompt expects 0–10 seconds with type-amount")
    if not undo and (not text or any(unicodedata.category(c) in {"Cc", "Cs", "Zl", "Zp"} for c in text)):
        raise ValueError("Supply printable text on one line; submission is a separate player action")
    backend_pref = (os.environ.get("OSRS_GAME_TYPE_BACKEND") or "auto").strip().lower()
    folder = (Path(profile_dir) if profile_dir is not None else PROFILE) / "freerunescape-game-typing"
    if backend_pref == "cua" or not (folder / "session").is_file():
        if backend_pref == "plugin":
            raise ValueError("Development game typing plugin is not loaded")
        return _execute_via_cua(
            text, undo, amount, wait_prompt, enter_title, withdraw_coins, rpc=rpc, cua=cua
        )
    if rpc is None:
        sys.path.insert(0, str(Path(os.environ.get("OSRS_TERMINAL_BIN", TERMINAL)).resolve().parent.parent / "src"))
        from osrs_terminal.rpc_client import RuneLiteRpcClient
        rpc = RuneLiteRpcClient(timeout=0.8)
    with (folder / "writer.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        session = (folder / "session").read_text()
        s = entry_snapshot(rpc, amount, wait_prompt)
        prompt = s.get("input_prompt", {})
        if enter:
            capability = folder / 'enter-session'
            if not capability.is_file() or capability.read_text() != session:
                raise ValueError("Enter plugin is staged for the next Development launch")
        short_circuit = _validate_enter_and_amount(s, text, amount, enter, enter_title, withdraw_coins)
        if short_circuit is not None:
            return short_circuit
        rid = str(uuid.uuid4())
        request = json.dumps(dict(id=rid, session=session, world=s["world"], input_type=prompt["input_type"],
                                  issued=time.time_ns() // 1_000_000, text=text, undo=undo, enter=enter, title=enter_title), ensure_ascii=False)
        if len(request.encode()) > 1_000_000:
            raise ValueError("Text exceeds the local transport packet size")
        with tempfile.NamedTemporaryFile("w", dir=folder, delete=False, encoding="utf-8") as stream:
            stream.write(request)
            tmp = stream.name
        os.replace(tmp, folder / "request")
        deadline = time.monotonic() + 9 + 0.2 * (len(text.encode("utf-16-le")) // 2)
        while time.monotonic() < deadline:
            if (folder / "session").read_text() != session:
                raise ValueError("Client restarted during entry; check the field")
            result = folder / "result"
            if result.exists():
                receipt = json.loads(result.read_text())
                if receipt.get("id") == rid:
                    if withdraw_coins and receipt.get("enter_dispatched"):
                        return verify_withdrawal(rpc, s, int(text), receipt)
                    return receipt
            time.sleep(0.06)
        raise ValueError("Receipt timed out; inspect the current field before any retry")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("text", nargs="?")
    group.add_argument("--stdin", action="store_true", help="Read literal text from stdin")
    group.add_argument("--undo", action="store_true", help="Erase the last verified addition if its field still matches")
    parser.add_argument("--bank-amount", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--wait-prompt", type=float, default=0, metavar="SECONDS",
                        help="With type-amount, wait up to 10 seconds for the bank amount field")
    submits = parser.add_mutually_exclusive_group()
    submits.add_argument('--enter-title', metavar='TITLE', help='Press Enter once on this exact prompt and staged value')
    submits.add_argument('--withdraw-coins', action='store_true', help='Submit staged Withdraw-X coins and verify both balances')
    args = parser.parse_args()
    if (args.enter_title is not None or args.withdraw_coins) and (args.undo or args.bank_amount or args.wait_prompt):
        parser.error('Submit a previously staged value using a separate invocation')
    text = sys.stdin.read().removesuffix("\n") if args.stdin else args.text or ""
    try:
        result = execute(text, args.undo, args.bank_amount, args.wait_prompt,
                         'Enter amount:' if args.withdraw_coins else args.enter_title, args.withdraw_coins)
    except (OSError, ValueError, KeyError) as error:
        result = {"status": "unverified", "reason": str(error), "submitted": False}
    print(json.dumps(result))
    return 0 if result["status"] in {"verified", "erased", "prompt_closed", "withdrawal_verified"} else 1


if __name__ == "__main__":
    sys.exit(main())
