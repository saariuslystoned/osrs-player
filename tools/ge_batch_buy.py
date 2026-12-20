"""Post at most one authorized GE buy and persist its receipt across player calls."""
import argparse
import fcntl
import hashlib
import json
import os
import signal
from pathlib import Path
import subprocess
import tempfile
import time

import ge_live
import rs_pointer

ROOT = Path(__file__).resolve().parent.parent
RUNS = Path.home() / 'Developer/_machine-runs/osrs-ge-shopping'


class DraftAdvanced(Exception):
    pass


def bounded_call(signum, frame):
    raise TimeoutError("Input step timed out. Reread the recorded ticket and live client.")


def require(condition, message):
    if not condition:
        raise ValueError(message)


def command(*args):
    process = subprocess.run(list(map(str, args)), cwd=ROOT, capture_output=True, text=True, timeout=18)
    require(process.returncode == 0, (process.stderr or process.stdout or 'Tool failed')[-450:])
    return process.stdout


def is_field_prompt(prompt, field):
    title = (prompt.get('title') or '').lower()
    terms = ('price',) if field == 'price' else ('quantity', 'how many', 'amount')
    return prompt.get('open') and any(word in title for word in terms)


def wait_for(read, seconds=6):
    end = time.monotonic() + seconds
    while True:
        value = read()
        if value:
            return value
        if time.monotonic() >= end:
            raise ValueError('Expected live state has not appeared')
        time.sleep(.12)


def save(path, data):
    fd, name = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, 'w') as temp:
            json.dump(data, temp, allow_nan=False)
            temp.flush()
            os.fsync(temp.fileno())
        os.replace(name, path)
    except BaseException:
        try:
            os.unlink(name)
        except OSError:
            pass
        raise


def matches(order, ticket):
    return (order['slot'] == ticket['slot'] and order['item_id'] == ticket['id']
            and order['quantity'] == ticket['qty'] and order['unit_price_gp'] == ticket['unit_limit']
            and order['state'] in ('BUYING', 'BOUGHT', 'CANCELLED_BUY'))


class Exchange:
    def __init__(self, world):
        self.world = world
        self.read = ge_live.snapshot_reader()

    def live(self):
        snap = self.read()
        state = ge_live.status(snap, None)
        require(state.get('world') == self.world and state['status'] == 'live', 'Fresh snapshot on manifest world required')
        return snap, state

    def ge(self):
        return json.loads(command(ge_live.TERMINAL, 'ge', '--mode', 'rpc', '--json'))

    def click(self, box, button):
        require(box and len(box) == 4 and min(box[2:]) > 0, 'Visible control bounds required')
        pid, wid = rs_pointer.window()
        with tempfile.TemporaryDirectory(prefix='ge-batch-point-') as tmp:
            _, receipt = rs_pointer.observe(pid, wid, Path(tmp))
            snap, _ = self.live()
            win = snap['window']
            (left, top), (width, height) = receipt['geometry']['logical_bounds']
            require(win.get('stretched') is False and win['window_bounds'] == [left, top, width, height], 'Window geometry changed')
            x, y, w, h = box
            cw, ch = win['canvas_size']
            require(0 <= x < x+w <= cw and 0 <= y < y+h <= ch, 'Target is off canvas')
            ox, oy = win['canvas_origin_in_window']
            pixels = receipt['geometry']['image_size_pixels']
            return rs_pointer.dispatch(receipt, button, round((ox+x+w/2)*pixels['width']/width),
                                       round((oy+y+h/2)*pixels['height']/height))

    def select(self, box, options, before_commit=None):
        require(not self.live()[0]['menu']['open'], 'Dismiss the existing context menu before resuming')
        self.click(box, 'right-drag')
        time.sleep(.28)
        menu = self.live()[0]['menu']
        if not menu['open']:
            require(any(e['option'].lower() in options for e in menu['entries']), 'Control hover does not offer the intended action')
            self.click(box, 'right')
            menu = wait_for(lambda: (m if (m := self.live()[0]['menu'])['open'] else None), 2)
        hits = [e for e in menu['entries'] if e['option'].lower() in options and e.get('row_box')]
        require(len(hits) == 1, 'Expected one named menu row: ' + str([e['option'] for e in menu['entries']]))
        if before_commit:
            before_commit()
        self.click(hits[0]['row_box'], 'left')

    def prepare(self, ticket, verified):
        def fresh(step):
            require(step not in verified, 'Already verified this draft step: ' + step)
        g = self.ge()
        if g['mode'] == 'overview':
            fresh('search_open')
            slot = next((s for s in g['slots'] if s['slot'] == ticket['slot'] and s['state'] == 'EMPTY'), None)
            require(slot and slot.get('buy_box'), 'Reserved slot unavailable')
            self.select(slot['buy_box'], {'create buy offer'})
            wait_for(lambda: self.ge()['mode'] == 'search')
            raise DraftAdvanced('search_open')
        if g['mode'] == 'search':
            fresh('item_selected')
            def search_result():
                return next((r for r in self.ge().get('search_results', []) if r['item_id'] == ticket['id']
                             and r['name'].casefold() == ticket['name'].casefold()), None)
            hit = search_result()
            if not hit:
                query = (g.get('input_prompt', {}).get('value') or '').strip().rstrip('*').strip()
                require(query.casefold() in ('', 'what would you like to buy?', ticket['name'].casefold()), 'Unrelated search text')
                if query.casefold() != ticket['name'].casefold():
                    command('./rs', 'type', ticket['name'])
                hit = wait_for(search_result)
            self.select(hit['box'], {'select', 'choose item', 'choose', ticket['name'].lower()})
            wait_for(lambda: self.ge()['setup'].get('selected_item_id') == ticket['id'])
            raise DraftAdvanced('item_selected')
        def setup():
            s = self.ge()['setup']
            require(s.get('active') and s['offer_type'] == 'buy' and s['selected_item_id'] == ticket['id'], 'Unexpected GE draft identity')
            return s
        for field, value, action, keyword in [('offer_qty', ticket['qty'], 'Enter quantity', 'quantity'),
                                               ('offer_price', ticket['unit_limit'], 'Enter price', 'price')]:
            s = setup()
            if s[field] == value:
                continue
            g = self.ge()
            prompt = g.get('input_prompt', {})
            if not is_field_prompt(prompt, keyword):
                fresh(keyword + '_prompt')
                controls = [c for c in s['controls'] if c.get('action') == action and c.get('box')]
                require(len(controls) == 1, 'Missing ' + action + ' control')
                self.select(controls[0]['box'], {action.lower()})
                prompt = wait_for(lambda: (p if is_field_prompt(p := self.ge()['input_prompt'], keyword) else None))
                raise DraftAdvanced(keyword + '_prompt')
            fresh(keyword + '_verified')
            if str(prompt.get('value') or '').strip().rstrip('*').strip().replace(',', '') != str(value):
                command('./rs', 'type', value)
            command('./rs', 'enter', value, '--enter-title', prompt['title'])
            wait_for(lambda: setup()[field] == value)
            raise DraftAdvanced(keyword + '_verified')
        return setup()


def trace_marker():
    directory = Path(os.environ.get('OSRS_OUTCOME_TRACE_DIR', ge_live.TRACES))
    path = max(directory.glob('npc-target-*.jsonl'), key=lambda p: p.stat().st_mtime_ns, default=None)
    return {'path': str(path), 'offset': path.stat().st_size} if path else None


def trace_receipt(ticket):
    marker = ticket.get('marker')
    if not marker or not Path(marker['path']).is_file():
        return None
    from types import SimpleNamespace
    args = SimpleNamespace(slot=ticket['slot'], item=ticket['id'], quantity=ticket['qty'], price=ticket['unit_limit'])
    last = None
    with open(marker['path'], 'rb') as stream:
        stream.seek(marker['offset'])
        for line in stream:
            if not line.endswith(b'\n'):
                break
            if b'ge_offer_changed' not in line:
                continue
            receipt = ge_live.check_receipt(json.loads(line), args)
            if receipt:
                if receipt['status'] == 'different_offer':
                    break
                last = receipt['offer']
    return last


def reconcile(tickets, slots):
    for t in tickets.values():
        if t['phase'] not in ('submitting', 'posted'):
            continue
        row = next((o for o in slots if matches(o, t)), None) or trace_receipt(t)
        if row:
            t['phase'] = {'BOUGHT': 'filled', 'CANCELLED_BUY': 'cancelled'}.get(row['state'], 'posted')
            t['filled'] = row['filled']
            t['spent'] = row['fill_value_gp']
            t['actual_unit_bid_gp'] = row['unit_price_gp']


def check_funds(manifest, state, cost, snapshot):
    bank_gp = manifest['bank_gp']
    bank = snapshot.get('bank') or {}
    if bank.get('open'):
        bank_gp = sum(ge_live._nonneg_int(item['qty'], 'bank_qty') for item in bank['items'] if item['id'] == 995)
    else:
        cached = [ge_live._nonneg_int(item['qty'], 'bank_qty') for item in bank.get('items') or [] if item['id'] == 995]
        if isinstance(bank.get('last_seen_tick'), int) and not isinstance(bank.get('last_seen_tick'), bool):
            bank_gp = min(bank_gp, sum(cached))
    carried = ge_live._nonneg_int(state['carried_gp'], 'carried_gp')
    require(cost <= carried, 'Withdraw GP for this buy')
    require(bank_gp + carried - cost >= manifest['reserve_gp'], 'Buy would breach GP reserve')


def reconcile_draft(ticket, live):
    relevant = [row for row in live['slots'] if row['slot'] == ticket['slot'] or row['item_id'] == ticket['id']]
    if relevant:
        row = relevant[0]
        if len(relevant) == 1 and row['state'] == 'BOUGHT':
            bid, paid = row['unit_price_gp'], row['fill_value_gp']
            if (row['slot'] == ticket['slot'] and row['item_id'] == ticket['id']
                    and row['quantity'] == row['filled'] == ticket['qty']
                    and type(bid) is int and 0 < bid <= ticket['unit_limit']
                    and type(paid) is int and 0 < paid <= row['filled'] * bid):
                ticket.update(phase='filled', filled=row['filled'], actual_unit_bid_gp=bid, spent=paid)
                return {'status': 'filled', 'ticket': ticket, 'evidence': 'verified_complete_live_buy'}
        if len(relevant) != 1 or row['state'] == 'BOUGHT' or not matches(row, ticket):
            return {'status': 'reconcile_existing_offer', 'id': ticket['id'], 'orders': relevant}
    row = relevant[0] if relevant else trace_receipt(ticket)
    if row:
        ticket['phase'] = 'submitting'
        reconcile({str(ticket['id']): ticket}, [row])
        return {'status': ticket['phase'], 'ticket': ticket, 'evidence': 'matching_existing_offer'}
    return None


def run(manifest, tickets, persist, api, soft_deadline=None):
    if soft_deadline is None:
        soft_deadline = time.monotonic() + 15
    snapshot, live = api.live()
    pending = next((t for t in tickets.values() if t['phase'] == 'submitting'), None)
    reconcile(tickets, live['slots'])
    persist()
    if pending and pending['phase'] != 'submitting':
        return {'status': pending['phase'], 'ticket': pending, 'evidence': 'matching_existing_offer'}
    unsafe = next((t for t in tickets.values() if t['phase'] in ('submitting', 'cancelled')), None)
    if unsafe:
        return {'status': 'reconcile_offer', 'ticket': unsafe}
    t = next((t for t in tickets.values() if t['phase'] == 'draft'), None)
    if t:
        existing = reconcile_draft(t, live)
        if existing:
            persist()
            return existing
    g = api.ge()
    if not g.get('open'):
        return {'status': 'open_ge'}
    if not t:
        for item in manifest['items']:
            key = str(item['id'])
            if key in tickets:
                continue
            orders = [o for o in live['slots'] if o['item_id'] == item['id']]
            if orders:
                return {'status': 'reconcile_existing_offer', 'id': item['id'], 'orders': orders}
            qty = item['qty']
            bank = snapshot.get('bank') or {}
            if isinstance(bank.get('items'), list) and (bank.get('open') or isinstance(bank.get('last_seen_tick'), int)):
                carried = ge_live.status(snapshot, item['id'])
                total = sum(v['qty'] for v in bank['items'] if v['id'] == item['id'])
                total += carried['carried_item_qty'] + carried['carried_noted_qty']
                qty -= max(0, total - item['owned_at_start'])
            if qty <= 0:
                tickets[key] = dict(item, phase='already_owned')
                persist()
                continue
            vacant = next((s for s in g.get('slots', []) if s['state'] == 'EMPTY' and s.get('buy_box')), None)
            if g['mode'] != 'overview' or not vacant:
                return {'status': 'need_ge_overview_or_collect', 'mode': g['mode'], 'slots': live['slots']}
            check_funds(manifest, live, qty * item['unit_limit'], snapshot)
            t = dict(item, qty=qty, slot=vacant['slot'], phase='draft', marker=trace_marker())
            tickets[key] = t
            persist()
            break
    if not t:
        return {'status': 'all_offers_accounted_for', 'phases': {k:v['phase'] for k,v in tickets.items()}}
    verified = t.setdefault('verified_steps', [])
    while True:
        if time.monotonic() >= soft_deadline:
            return {'status': 'draft_progress', 'step': verified[-1] if verified else 'draft_reserved',
                    'verified_steps': verified, 'item': t['name'], 'slot': t['slot'], 'next_tool': './rs ge buy-next'}
        _, current = api.live()
        existing = reconcile_draft(t, current)
        if existing:
            persist()
            return existing
        try:
            setup = api.prepare(t, verified)
            if time.monotonic() < soft_deadline:
                break
        except DraftAdvanced as advance:
            step = str(advance)
            require(step not in verified, 'Repeated draft step: ' + step)
            verified.append(step)
            persist()
    def commit_marker():
        snapshot, live = api.live()
        setup_now = api.ge()['setup']
        require(setup_now.get('active') and setup_now['offer_type'] == 'buy' and setup_now['selected_item_id'] == t['id']
                and setup_now['offer_qty'] == t['qty'] and setup_now['offer_price'] == t['unit_limit'], 'Final offer identity changed')
        require(not any(o['slot'] == t['slot'] or o['item_id'] == t['id'] for o in live['slots']), 'Slot or item is already committed')
        check_funds(manifest, live, t['qty'] * t['unit_limit'], snapshot)
        t.update(phase='submitting', marker=trace_marker())
        persist()
    api.select(setup['confirm_box'], {'confirm', 'confirm offer'}, commit_marker)
    deadline = time.monotonic() + 5
    while t['phase'] == 'submitting' and time.monotonic() < deadline:
        reconcile({str(t['id']): t}, api.live()[1]['slots'])
        if t['phase'] == 'submitting':
            time.sleep(.15)
    persist()
    return {'status': 'awaiting_receipt' if t['phase'] == 'submitting' else t['phase'], 'ticket': t}


def main():
    soft_deadline = time.monotonic() + 15
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('manifest', type=Path, nargs='?', default=ROOT / 'prayer-shopping-run.json')
    args = parser.parse_args()
    data = json.loads(args.manifest.read_text())
    require(data.get('world') == 330 and data.get('reserve_gp', -1) >= 0 and data.get('bank_gp', -1) >= 0
            and 0 < data.get('cash_verified_ts_ms', 0) <= time.time() * 1000, 'Missing verified shopping baseline')
    seen = set()
    for item in data['items']:
        require(all(type(item.get(k)) is int and item[k] > 0 for k in ('id','qty','unit_limit')) and item['id'] not in seen
                and isinstance(item.get('name'), str) and item['name'].strip() and item.get('owned_at_start', -1) >= 0,
                'Invalid or duplicate manifest item')
        seen.add(item['id'])
    RUNS.mkdir(exist_ok=True, parents=True)
    path = RUNS / f"shopping-{data['cash_verified_ts_ms']}.json"
    fingerprint = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()
    with (RUNS/'player.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        ledger = json.loads(path.read_text()) if path.exists() else {'manifest_sha': fingerprint, 'tickets': {}}
        require(ledger['manifest_sha'] == fingerprint, 'Shopping manifest changed after enrollment')
        result = run(data, ledger['tickets'], lambda: save(path, ledger), Exchange(data['world']), soft_deadline)
        print(json.dumps(result))


if __name__ == '__main__':
    try:
        signal.signal(signal.SIGALRM, bounded_call)
        signal.alarm(24)
        main()
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        print(json.dumps({'status': 'stopped', 'reason': str(error)[:400]}))
        raise SystemExit(1)
