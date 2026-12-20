"""Read current exchange slots and verify a particular buy from its event receipt."""
import argparse
import fcntl
import json
import math
import os
import re
import subprocess
from functools import lru_cache
from pathlib import Path
import sys
import time
import tempfile

TERMINAL = Path(os.environ.get('OSRS_TERMINAL_BIN', Path.home() / 'osrs-terminal/bin/osrs-term'))
TRACES = Path.home() / 'Library/Application Support/FreeRunescape/RuneLite Development/.runelite/freerunescape-traces'
_PROBE_DIR = str(Path(__file__).resolve().parent / 'npc-target-probe')
if _PROBE_DIR not in sys.path:
    sys.path.insert(0, _PROBE_DIR)


@lru_cache(maxsize=1)
def noted_items():
    app = Path.home() / 'Applications/RuneLite Development.app/Contents/app'
    jars = list(app.glob('runelite-api-*.jar'))
    if len(jars) != 1:
        raise ValueError('Cannot identify the Development client item catalog')
    jar = jars[0]
    identity = [jar.name, jar.stat().st_size, jar.stat().st_mtime_ns]
    path = Path(__file__).resolve().with_name('ge-noted-items.json')
    if path.exists():
        cached = json.loads(path.read_text())
        if cached['source'] == identity:
            return cached['items']
    def fields(class_name):
        raw = subprocess.check_output(['javap', '-classpath', str(jar), '-constants', class_name],
                                      text=True, timeout=8)
        return dict(re.findall(r'public static final int (\w+) = (\d+);', raw))
    base = fields('net.runelite.api.gameval.ItemID')
    notes = fields('net.runelite.api.gameval.ItemID$Cert')
    items = {base[name]: int(note) for name, note in notes.items() if name in base}
    with tempfile.NamedTemporaryFile('w', dir=path.parent, delete=False) as tmp:
        json.dump({'source': identity, 'items': items}, tmp)
    os.replace(tmp.name, path)
    return items


def _nonneg_int(value, label):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f'invalid {label}')
    number = float(value)
    if not math.isfinite(number) or number < 0 or not number.is_integer():
        raise ValueError(f'invalid {label}')
    return int(number)


def offer(slot, state, item_id, quantity, filled, unit_price, spent):
    slot_n = _nonneg_int(slot, 'slot')
    item_n = _nonneg_int(item_id, 'item_id')
    qty_n = _nonneg_int(quantity, 'quantity')
    filled_n = _nonneg_int(filled, 'filled')
    price_n = _nonneg_int(unit_price, 'unit_price')
    spent_n = _nonneg_int(spent, 'spent')
    if filled_n > qty_n:
        raise ValueError('invalid filled')
    return dict(slot=slot_n, state=state, item_id=item_n, quantity=qty_n, filled=filled_n,
                unit_price_gp=price_n, fill_value_gp=spent_n,
                committed_gp=(qty_n - filled_n) * price_n if state == 'BUYING' else 0)


def status(snapshot, item_id):
    age = time.time_ns() // 1000000 - snapshot['ts_ms']
    if not snapshot.get('logged_in') or not 0 <= age <= 2000:
        return {'status': 'live_player_unavailable'}
    inventory = snapshot['inventory']
    def carried(ident):
        return sum(_nonneg_int(x['qty'], 'qty') for x in inventory if x['id'] == ident)
    slots = [offer(x['slot'], x['state'], x['item_id'], x['total_qty'], x['qty_sold'], x['price'], x['spent'])
             for x in snapshot['ge_offers'] if x['state'] != 'EMPTY']
    result = dict(status='live', tick=snapshot['tick'], ts_ms=snapshot['ts_ms'], world=snapshot['world'], carried_gp=carried(995), slots=slots,
                  total_open_buy_gp=sum(x['committed_gp'] for x in slots))
    menu = snapshot.get('menu', {})
    if menu.get('open'):
        result['ge_menu_rows'] = [
            dict(option=r['option'], target=r.get('target'), canvas_row_box=r.get('row_box'))
            for r in menu.get('entries', [])
            if isinstance(r.get('param1'), int) and r['param1'] >> 16 == 465]
    if item_id is not None:
        note = noted_items().get(str(item_id))
        result.update(item_id=item_id, carried_item_qty=carried(item_id),
                      noted_item_id=note, carried_noted_qty=carried(note) if note is not None else 0)
    return result


def check_receipt(event, args):
    if event.get('event') != 'ge_offer_changed' or event.get('slot') != args.slot:
        return
    if event['state'] == 'EMPTY':
        return
    row = offer(event['slot'], event['state'], event['item_id'], event['total_quantity'],
                event['quantity_sold'], event['price'], event['spent'])
    matches = (row['state'] in ('BUYING', 'BOUGHT', 'CANCELLED_BUY') and row['item_id'] == args.item
               and row['quantity'] == args.quantity and row['unit_price_gp'] == args.price)
    if not matches:
        state = 'different_offer'
    elif row['state'] == 'CANCELLED_BUY':
        state = 'cancelled'
    elif row['state'] == 'BOUGHT' and row['filled'] == row['quantity']:
        state = 'filled'
    elif row['filled'] == row['quantity']:
        state = 'fully_matched'
    elif row['filled']:
        state = 'partially_filled'
    else:
        state = 'posted'
    return dict(status=state, tick=event['tick'], offer=row)


def wait(args):
    cursor = json.loads(args.cursor)
    trace_dir = Path(os.environ.get('OSRS_OUTCOME_TRACE_DIR', TRACES))
    path = max(trace_dir.glob('npc-target-*.jsonl'), key=lambda p: p.stat().st_mtime_ns, default=None)
    if (not path or path.name != cursor['trace'] or not 0 <= cursor['offset'] <= path.stat().st_size
            or not 0 <= time.time() * 1000 - cursor['start']['ts_ms'] <= 120000):
        return {'status': 'cursor_expired'}
    deadline = time.monotonic() + args.timeout
    with path.open('rb') as stream:
        stream.seek(cursor['offset'])
        while True:
            last_match = None
            while True:
                pos = stream.tell()
                line = stream.readline()
                if not line.endswith(b'\n'):
                    stream.seek(pos)
                    break
                event = json.loads(line)
                if event.get('logged_in') is False:
                    return {'status': 'client_logged_out'}
                found = check_receipt(event, args)
                if found:
                    if found['status'] in ('different_offer','cancelled'):
                        return found
                    last_match = found
            if last_match:
                return last_match
            if time.monotonic() >= deadline:
                return {'status': 'no_matching_receipt'}
            time.sleep(.08)


def snapshot_reader():
    binary = Path(os.environ.get('OSRS_TERMINAL_BIN', TERMINAL))
    sys.path.insert(0, str(binary.resolve().parent.parent / 'src'))
    from osrs_terminal.rpc_client import RuneLiteRpcClient
    return RuneLiteRpcClient(timeout=.6).snapshot


def collection(before, slot, current):
    purchased = next((r for r in before['slots'] if r['slot'] == slot), None)
    if (before['status'] != 'live' or not purchased or purchased['state'] != 'BOUGHT'
            or purchased['item_id'] != before.get('item_id') or purchased['filled'] <= 0):
        return {'status': 'need_filled_slot_and_item_baseline'}
    if (current['status'] != 'live' or current['world'] != before['world']
            or current['tick'] < before['tick'] or current['item_id'] != before['item_id']):
        return {'status': 'client_context_changed'}
    remaining = next((r for r in current['slots'] if r['slot'] == slot), None)
    if 'carried_noted_qty' not in before or before['noted_item_id'] != current['noted_item_id']:
        return {'status': 'need_current_item_forms_baseline'}
    loose = current['carried_item_qty'] - before['carried_item_qty']
    notes = current['carried_noted_qty'] - before['carried_noted_qty']
    delta = loose + notes
    if remaining and remaining != purchased:
        return {'status': 'slot_changed', 'slot': slot}
    if not remaining and min(loose, notes) >= 0 and delta == purchased['filled']:
        return dict(status='collected_to_inventory', slot=slot, item_id=purchased['item_id'],
                    inventory_gain=delta, unnoted_gain=loose, noted_gain=notes, tick=current['tick'])
    return dict(status='collection_unverified', slot_clear=remaining is None, inventory_gain=delta)


def wait_collection(before, slot, timeout, read):
    if not 0 <= time.time() * 1000 - before['ts_ms'] <= 120000:
        return {'status': 'baseline_expired'}
    deadline = time.monotonic() + timeout
    while True:
        current = status(read(), before['item_id'])
        outcome = collection(before, slot, current)
        if outcome['status'] != 'collection_unverified' or time.monotonic() >= deadline:
            return outcome
        time.sleep(.12)


def named_row(snapshot, name):
    if status(snapshot, None)['status'] != 'live':
        raise ValueError('Fresh logged-in client required')
    menu, win = snapshot['menu'], snapshot['window']
    if not menu.get('open') or win.get('stretched') is not False:
        raise ValueError('Need an open menu on the unscaled Development canvas')
    rows = [r for r in menu['entries'] if r.get('option') == name and isinstance(r.get('param1'), int)
            and r['param1'] >> 16 == 465 and r.get('row_box')]
    if len(rows) != 1:
        raise ValueError('Expected exactly one matching GE menu row')
    row = rows[0]
    return (snapshot['world'], row, menu['box'], win['canvas_origin_in_window'],
            win['canvas_size'], win['window_bounds'])


def locate_row(name, read=None):
    # Reuse the player's exact Development window and snapshot receipt.
    from rs_pointer import observe, window
    read = read or snapshot_reader()
    first = named_row(read(), name)
    pid, wid = window()
    path, receipt = observe(pid, wid, Path(tempfile.mkdtemp(prefix='rs-ge-row-')))
    second = named_row(read(), name)
    if first != second:
        raise ValueError('GE menu changed during window capture')
    _, row, _, (ox, oy), (cw, ch), bounds = second
    x, y, rw, rh = row['row_box']
    geom = receipt['geometry']
    (left, top), (width, height) = geom['logical_bounds']
    if ([left, top, width, height] != bounds or rw <= 0 or rh <= 0 or
            not (0 <= x and x+rw <= cw and 0 <= y and y+rh <= ch)):
        raise ValueError('GE row or window geometry could not be verified')
    px = geom['image_size_pixels']
    point = [round((ox+x+rw/2)*px['width']/width), round((oy+y+rh/2)*px['height']/height)]
    if not (0 <= point[0] < px['width'] and 0 <= point[1] < px['height']):
        raise ValueError('GE menu point outside captured window')
    return dict(status='named_row', option=name, receipt=str(path), image_point=point)


def single_fill(snapshot, slot, item):
    current = status(snapshot, item)
    if current['status'] != 'live':
        raise ValueError('Fresh logged-in client required')
    if len(current['slots']) != 1:
        raise ValueError('Global collect requires exactly one occupied GE slot')
    target = current['slots'][0]
    if not (target['slot'] == slot and target['item_id'] == item and target['state'] == 'BOUGHT'
            and 0 < target['filled'] == target['quantity']):
        raise ValueError('Expected the requested slot to hold the whole filled buy')
    return current


def collect_inventory(slot, item, timeout):
    from rs_pointer import dispatch
    read = snapshot_reader()
    name = 'Collect to inventory'
    with Path(__file__).resolve().with_name('.ge-collection.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        first = read()
        before = single_fill(first, slot, item)
        signature = named_row(first, name)
        # This is the overview collection control used in the recorded run.
        if signature[1].get('param1') != (465 << 16 | 6):
            raise ValueError('Open the GE overview collection menu')
        row = locate_row(name, read)
        receipt = json.loads(Path(row['receipt']).read_text())
        final = read()
        baseline = single_fill(final, slot, item)
        if (signature != named_row(final, name) or before['slots'] != baseline['slots']
                or baseline['tick'] < before['tick']):
            raise ValueError('Offer or menu changed during targeting')
        try:
            dispatched = dispatch(receipt, 'left', *row['image_point'])
        except (OSError, ValueError, subprocess.SubprocessError):
            # Even an interrupted pointer delivery can have acted. Read the result once.
            dispatched = 'delivery_uncertain'
        try:
            result = wait_collection(baseline, slot, timeout, read)
        except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
            result = dict(status='collection_unverified', reason=str(exc))
        return dict(result, dispatch=dispatched, selection_attempts=1)


def collect_bank(allowed):
    """Select the global bank destination once for the requested filled buys."""
    from rs_pointer import observe, window, dispatch
    read = snapshot_reader()
    def eligible(snapshot):
        current = status(snapshot, None)
        if current['status'] != 'live':
            raise ValueError('Fresh logged-in client required')
        fills = {}
        for order in current['slots']:
            if order['state'] == 'BUYING' and order['filled'] == 0:
                continue
            if order['state'] != 'BOUGHT' or order['item_id'] not in allowed:
                raise ValueError('Global collection would affect another or partially filled offer')
            fills[order['slot']] = order
        return fills
    initial = read()
    fills = eligible(initial)
    if not fills:
        return {'status':'no_ready_fills'}
    pid, wid = window()
    def button_click(button):
        ge = json.loads(subprocess.check_output([str(TERMINAL),'ge','--mode','rpc','--json'],text=True))
        box = ge.get('collect_box')
        if ge.get('mode') != 'overview' or not box:
            raise ValueError('GE overview collection control required')
        _, receipt = observe(pid,wid,Path(tempfile.mkdtemp(prefix='rs-ge-bank-')))
        snap = read(); win = snap['window']; (left,top),(width,height) = receipt['geometry']['logical_bounds']
        if win['stretched'] or win['window_bounds'] != [left,top,width,height] or snap['world'] != initial['world']:
            raise ValueError('Window or world changed')
        x,y,w,h = box; ox,oy=win['canvas_origin_in_window']; pixels=receipt['geometry']['image_size_pixels']
        dispatch(receipt,button,round((ox+x+w/2)*pixels['width']/width),round((oy+y+h/2)*pixels['height']/height))
    if not initial['menu']['open']:
        button_click('right-drag')
        time.sleep(.25)
        if not read()['menu']['open']:
            button_click('right')
            time.sleep(.25)
    row = locate_row('Collect to bank',read)
    receipt = json.loads(Path(row['receipt']).read_text())
    snap = read()
    if snap['world'] != initial['world'] or eligible(snap) != fills:
        raise ValueError('Offer state changed; refresh the intended batch')
    dispatch(receipt,'left',*row['image_point'])
    deadline=time.monotonic()+5
    while time.monotonic()<deadline:
        snap=read(); current=status(snap,None)
        if current.get('world') == initial['world'] and all(slot not in {r['slot'] for r in current['slots']} for slot in fills):
            return {'status':'slots_collected_to_bank','tick':current['tick'],'fills':list(fills.values()),'verify':'Read the bank to prove item ownership'}
        time.sleep(.12)
    return {'status':'collection_unverified','fills':list(fills.values())}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    cmd = parser.add_subparsers(dest='cmd', required=True)
    row = cmd.add_parser('row', help='Locate an open GE menu row in the Development window')
    row.add_argument('name')
    current = cmd.add_parser('status', help='Read live slots, outstanding GP and carried items')
    current.add_argument('--item', type=int)
    verify = cmd.add_parser('wait-buy', help='Check this slot after a pre-confirmation ./rs mark')
    verify.add_argument('cursor')
    for key in ('slot','item','quantity','price'):
        verify.add_argument(key, type=int)
    verify.add_argument('--timeout', type=float, default=4.0)
    collect = cmd.add_parser('wait-collect', help='Verify a whole filled buy collected to inventory')
    collect.add_argument('baseline', help='JSON from ge status --item ID before collection')
    collect.add_argument('slot', type=int)
    collect.add_argument('--timeout', type=float, default=4.0)
    one = cmd.add_parser('collect-inventory', help='Select the open named GE collection row once and verify the inventory gain')
    one.add_argument('slot', type=int)
    one.add_argument('item', type=int)
    one.add_argument('--timeout', type=float, default=4.0)
    holdings = cmd.add_parser('bank-holdings', help='Verify item quantities in the full open bank container, including offscreen slots')
    holdings.add_argument('items',type=int,nargs='+')
    bank = cmd.add_parser('collect-bank', help='Collect filled buys of these authorized item IDs to the bank and verify slots clear')
    bank.add_argument('items',type=int,nargs='+')
    args = parser.parse_args()
    if args.cmd in ('wait-collect', 'collect-inventory') and (not 0 <= args.slot < 8 or not 0 <= args.timeout <= 30):
        parser.error('Expected slot 0–7 and timeout 0–30 seconds')
    if args.cmd == 'collect-inventory' and args.item <= 0:
        parser.error('Expected a positive item ID')
    if args.cmd == 'wait-buy' and (not 0 <= args.slot < 8 or min(args.item,args.quantity,args.price) < 1
                                   or not 0 <= args.timeout <= 30):
        parser.error('Expected slot 0–7, positive item, quantity and price, and timeout 0–30 seconds')
    try:
        if args.cmd == 'bank-holdings':
            snap = snapshot_reader()()
            bank = snap.get('bank') or {}
            if status(snap,None)['status'] != 'live' or not bank.get('open') or not isinstance(bank.get('items'),list):
                raise ValueError('Fresh open bank required')
            qty = {item:sum(r['qty'] for r in bank['items'] if r['id']==item) for item in args.items}
            result = dict(status='bank_holdings', world=snap['world'], tick=snap['tick'], ts_ms=snap['ts_ms'], quantities=qty)
        elif args.cmd == 'collect-bank':
            result = collect_bank(set(args.items))
        elif args.cmd == 'row':
            result = locate_row(args.name)
        elif args.cmd == 'wait-buy':
            result = wait(args)
        elif args.cmd == 'wait-collect':
            result = wait_collection(json.loads(args.baseline), args.slot, args.timeout, snapshot_reader())
        elif args.cmd == 'collect-inventory':
            result = collect_inventory(args.slot, args.item, args.timeout)
        else:
            result = status(snapshot_reader()(), args.item)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        result = dict(status='unavailable', reason=str(exc))
    print(json.dumps(result))
    return 0 if result['status'] in ('live','named_row','filled','posted','fully_matched','partially_filled','collected_to_inventory','slots_collected_to_bank','no_ready_fills','bank_holdings') else 1


if __name__ == '__main__':
    sys.exit(main())
