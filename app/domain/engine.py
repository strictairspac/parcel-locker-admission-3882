from collections import Counter
from math import prod

from .admission import Bag, bank_unavailable, fit, open_paths, validate_policy


def held_during(records, start, end):
    # 投袋单在其有效期内始终占住指定格口，与柜门版号无关：名册逐版回退后，
    # 未到期的单据仍然有效，推荐不能把同一格口再次报空。
    return {row['slot'] for row in records if row.get('kind') == 'reservation' and
            row['state'] == 'held' and row['opened'] < end and start < row['expires']}


def active_claims(records, minute):
    """当前仍未到期的投袋单（投袋单不到期就一直占着对应小格）。"""
    return {row['slot']: row for row in records if row.get('kind') == 'reservation' and
            row['state'] == 'held' and row['opened'] <= minute < row['expires']}


def evaluate(query, records, policy, context):
    validate_policy(policy)
    bag = Bag.parse(query)
    distances = open_paths(records, bag.station, policy['max_walk_m'] if bag.walk else 0)
    banks = {row['id']: row for row in records if row.get('kind') == 'bank'}
    held = held_during(records, bag.minute, bag.minute + 1)
    claims = active_claims(records, bag.minute)
    items, excluded = [], Counter()
    for row in records:
        kind = row.get('kind')
        if kind not in {'slot', 'desk'} or row.get('station') not in distances:
            continue
        orientation = fit(row, bag, policy['gap_mm'])
        if orientation is None:
            excluded['无法按要求入柜或交台'] += 1
            continue
        distance, path = distances[row['station']]
        if kind == 'slot':
            bank = banks.get(row['bank'])
            reason = bank_unavailable(bank, bag.minute, policy['telemetry_minutes'])
            if reason:
                excluded[reason] += 1
                continue
            if row['occupied']:
                excluded['格口已占用'] += 1
                continue
            # 回退期间仍有未到期投袋单的小格不得再次推荐（持原单仍可在原格扫码收件）。
            if row['id'] in claims:
                excluded['格口有未到期投袋单'] += 1
                continue
            if row['id'] in held:
                excluded['格口已占用'] += 1
                continue
            identity = {'bank_revision': bank['revision'], 'slot_revision': row['slot_revision'],
                        'gate_revision': bank['gate_revision'],
                        'position': row['position']}
        else:
            if not row['staffed'] or not row['accept_from'] <= bag.minute % 1440 < row['accept_until']:
                excluded['值班台已停止收件'] += 1
                continue
            identity = {'accept_until': row['accept_until']}
        result = {'id': row['id'], 'title': row['title'], 'mode': kind, 'station': row['station'],
                  'distance_m': distance, 'path': list(path), 'fit': orientation, **identity}
        items.append((ranking_key(bag, kind, distance, row), result))
    items.sort(key=lambda pair: pair[0])
    return {'items': [item[-1] for item in items], 'excluded': dict(excluded), 'station': bag.station}


def ranking_key(bag, kind, distance, row):
    # 元组各档与默认排序保持一致：距离优先，同距离柜格优先于值班台，再按体积、编号。
    # desk_first：让 160 米外的值班台排头，给可能称重合格的大袋留出本站大格。
    # 默认 station_first：本站格口排头，收件员省去步行。
    if bag.desk_first and kind == 'desk':
        return (0, distance, 0, prod(row['dimensions']), row['id'])
    return (1, distance, 1 if kind != 'slot' else 0, prod(row['dimensions']), row['id'])
