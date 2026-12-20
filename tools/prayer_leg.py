"""Read the current W330 Prayer 43 loadout and remaining dragon bones."""
import json
import time

from ge_live import snapshot_reader


def progress(frame, now_ms):
    if not frame.get('logged_in') or not 0 <= now_ms - frame.get('ts_ms', 0) <= 2000:
        return {'status': 'live_player_unavailable'}
    prayer = (frame.get('skills') or {}).get('Prayer') or {}
    if not isinstance(prayer.get('xp'), int):
        return {'status': 'prayer_xp_unavailable', 'tick': frame.get('tick')}
    inventory = frame['inventory']
    bank = frame.get('bank') or {}

    def quantity(rows, item_id):
        return sum(row['qty'] for row in rows if row['id'] == item_id)

    remaining = max(0, (50339 - prayer['xp'] + 251) // 252)
    loose = quantity(inventory, 536)
    coins = quantity(inventory, 995)
    bank_known = bank.get('open') or (bank.get('last_seen_tick') or 0) > 0
    return {
        'status': 'goal_reached' if remaining == 0 else 'training',
        'tick': frame['tick'], 'world': frame['world'],
        'prayer_level': prayer.get('level'), 'prayer_xp': prayer['xp'],
        'goal_level': 43, 'goal_xp': 50339, 'xp_per_bone_two_lit': 252,
        'bones_remaining_two_lit': remaining, 'loose_bones': loose,
        'noted_bones': quantity(inventory, 537),
        'fee_gp_if_unnoting_remainder': 5 * max(0, remaining - loose),
        'carried_gp': coins, 'within_travel_gp_limit': coins <= 100000,
        'bank_open': bool(bank.get('open')), 'bank_last_seen_tick': bank.get('last_seen_tick'),
        'bank_dragon_bones_last_seen': quantity(bank['items'], 536) if bank_known and 'items' in bank else None,
    }


if __name__ == '__main__':
    frame = snapshot_reader()()
    print(json.dumps(progress(frame, time.time_ns() // 1000000)))
