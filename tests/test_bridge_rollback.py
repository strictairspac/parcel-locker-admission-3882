"""新桥 512 格口场景：回退保留投袋单、转介排头策略、扫码幂等与并发延迟。"""
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest import TestCase

from app.domain.admission import Bag
from app.domain.contracts import BASE_QUERY, POLICY, RECORDS
from app.domain.engine import active_claims, evaluate
from app.domain.workflow import apply
from app.inventory import ingest
from app import releases
from tests.support import CatalogCase, PUBLISHER, VIEWER

PUBLISHER_CTX = {'actor': 'station-agent', 'role': 'publisher', 'generation': 1, 'revision': 1}
VIEWER_CTX = dict(PUBLISHER_CTX, actor='demo-viewer', role='viewer')


def update(rows, changes):
    indexed = {row['id']: row for row in rows}
    indexed.update((row['id'], row) for row in changes)
    return list(indexed.values())


def write(rows, command, data, actor=PUBLISHER_CTX):
    return update(rows, apply(command, data, rows, POLICY, actor)['changes'])


def hold_payload(claim, slot, query=BASE_QUERY, bank_revision=7, slot_revision=3):
    return {'claim': claim, 'slot': slot, 'query': query,
            'bank_revision': bank_revision, 'slot_revision': slot_revision}


# ---------------------------------------------------------------------------
# 纯领域规则（不经过数据库）
# ---------------------------------------------------------------------------
class RollbackDomainTests(TestCase):
    def query(self, rows, **changes):
        return evaluate(dict(BASE_QUERY, **changes), rows, POLICY, VIEWER_CTX)

    def test_unexpired_claim_keeps_small_slot_excluded_even_when_gate_revision_moves(self):
        # 8 个小格开了投袋单（这里以 BR-A02 代表），单据未到期；柜门随后逐版回退。
        rows = write(RECORDS, 'hold_slot', hold_payload('CLAIM-21', 'BR-A02'), VIEWER_CTX)
        rolled = update(rows, [dict(next(r for r in rows if r['id'] == 'BANK-BRIDGE'),
                                   gate_revision=99)])
        result = self.query(rolled)
        self.assertNotIn('BR-A02', [item['id'] for item in result['items']])
        self.assertEqual(result['excluded']['格口有未到期投袋单'], 1)
        claim = active_claims(rolled, BASE_QUERY['minute'])['BR-A02']
        self.assertEqual(claim['id'], 'CLAIM-21')

    def test_expired_claim_reports_slot_empty_again(self):
        rows = write(RECORDS, 'hold_slot', hold_payload('CLAIM-22', 'BR-A02'), VIEWER_CTX)
        # hold 在 510 开出、8 分钟后到期：518 起小格重新报空。
        self.assertNotIn('BR-A02', [item['id'] for item in self.query(rows, minute=517)['items']])
        self.assertEqual(self.query(rows, minute=518)['items'][0]['id'], 'BR-A02')

    def test_desk_first_puts_160m_desk_ahead_while_station_first_keeps_local_slot_first(self):
        # 小袋在本站只剩一个大格 BR-A11；160 米外的值班台也收小袋。
        rows = write(RECORDS, 'hold_slot', hold_payload('CLAIM-23', 'BR-A02'), VIEWER_CTX)
        station_first = self.query(rows)
        self.assertEqual([item['id'] for item in station_first['items']][:2], ['BR-A11', 'DESK-LOOP'])
        desk_first = self.query(rows, desk_first=True)
        self.assertEqual(desk_first['items'][0]['id'], 'DESK-LOOP')
        self.assertEqual(desk_first['items'][0]['distance_m'], 160)
        self.assertEqual([item['id'] for item in desk_first['items']][1], 'BR-A11')

    def test_original_claim_still_scans_at_original_slot_after_gate_revision_rollback(self):
        rows = write(RECORDS, 'hold_slot', hold_payload('CLAIM-24', 'BR-A02'), VIEWER_CTX)
        rolled = update(rows, [dict(next(r for r in rows if r['id'] == 'BANK-BRIDGE'),
                                   gate_revision=42)])
        scan = {'claim': 'CLAIM-24', 'minute': 516, 'scan': 'SC-241'}
        completed = write(rolled, 'complete_admission', scan)
        claim = next(r for r in completed if r['id'] == 'CLAIM-24')
        slot = next(r for r in completed if r['id'] == 'BR-A02')
        self.assertEqual(claim['state'], 'accepted')
        self.assertTrue(slot['occupied'])
        # 扫码重试不重复收件：同一 scan 已使用、单据也已结清。
        with self.assertRaisesRegex(ValueError, '已使用'):
            write(completed, 'complete_admission', scan)

    def test_desk_first_flag_requires_boolean(self):
        with self.assertRaisesRegex(ValueError, '值班台排头'):
            Bag.parse(dict(BASE_QUERY, desk_first='yes'))


# ---------------------------------------------------------------------------
# 经过发布/回滚快照与 HTTP 服务的端到端规则
# ---------------------------------------------------------------------------
class RollbackSnapshotTests(CatalogCase):
    def operate(self, command, payload, key, actor=PUBLISHER):
        body = {'command': command, 'payload': payload,
                'expected_generation': self.catalog.status()['generation']}
        result = self.edit('operate', body, key, actor)
        return result

    def test_rollback_carries_live_claims_but_drops_expired_and_completed_ones(self):
        self.seed()
        # 开一张未到期投袋单（510 开出，518 到期）。
        self.operate('hold_slot', hold_payload('CLAIM-31', 'BR-A02'), 'hold-31', VIEWER)

        # 名册逐版回退到初始发布：投袋单不在初始名册里，应被带回新快照。
        self.edit('rollback', {'expected_generation': self.catalog.status()['generation'],
                               'target_generation': 1}, 'rollback-31')
        result = self.catalog.search(VIEWER, BASE_QUERY)
        self.assertNotIn('BR-A02', [item['id'] for item in result['items']])
        self.assertEqual(result['excluded'].get('格口有未到期投袋单'), 1)

        # 单据到期后，回退快照里的小格重新报空。
        later = self.catalog.search(VIEWER, dict(BASE_QUERY, minute=518))
        self.assertEqual(later['items'][0]['id'], 'BR-A02')

    def test_completed_claim_is_not_revived_by_rollback(self):
        self.seed()
        self.operate('hold_slot', hold_payload('CLAIM-32', 'BR-A02'), 'hold-32', VIEWER)
        self.operate('complete_admission',
                     {'claim': 'CLAIM-32', 'minute': 516, 'scan': 'SC-321'}, 'scan-32')
        self.edit('rollback', {'expected_generation': self.catalog.status()['generation'],
                               'target_generation': 1}, 'rollback-32')
        result = self.catalog.search(VIEWER, dict(BASE_QUERY, minute=517))
        ids = [item['id'] for item in result['items']]
        self.assertNotIn('BR-A02', ids)
        self.assertEqual(result['excluded'].get('格口已占用'), 1)
        self.assertNotIn('格口有未到期投袋单', result['excluded'])

    def test_idempotency_key_makes_retried_scan_a_single_admission(self):
        self.seed()
        self.operate('hold_slot', hold_payload('CLAIM-33', 'BR-A02'), 'hold-33', VIEWER)
        before = len([e for e in self.catalog.events(PUBLISHER) if e['action'] == 'operate'])
        payload = {'command': 'complete_admission',
                   'payload': {'claim': 'CLAIM-33', 'minute': 516, 'scan': 'SC-331'},
                   'expected_generation': self.catalog.status()['generation']}
        first = self.edit('operate', payload, 'scan-key-33')
        # 同一幂等键重放：读回同一响应，不产生第二次收件或新发布。
        second = self.edit('operate', payload, 'scan-key-33')
        self.assertEqual(first, second)
        operate_events = [e for e in self.catalog.events(PUBLISHER) if e['action'] == 'operate']
        self.assertEqual(len(operate_events), before + 1)
        self.assertEqual(first['response']['scan'], 'SC-331')


# ---------------------------------------------------------------------------
# 512 格口、4 人并发、去向查询 p95 不超过 120 毫秒
# ---------------------------------------------------------------------------
class FiveHundredTwelveSlotsTests(CatalogCase):
    SLOT_COUNT = 512
    CLAIM_COUNT = 8

    def build_catalog(self):
        from app.policies import stage
        bank = {'id': 'BANK-NEW-BRIDGE', 'kind': 'bank', 'station': 'bridge',
                'title': '新桥 512 格柜组', 'state': 'normal', 'last_tick': 510, 'faults': 0,
                'successes': 0, 'revision': 1, 'retry_after': 0, 'probe': None, 'gate_revision': 1}
        events = [{'id': bank['id'], 'sequence': 1, 'record': bank}]
        for position in range(1, self.SLOT_COUNT + 1):
            small = position <= 16
            slot = {'id': f'NB-S{position:03d}', 'kind': 'slot',
                    'title': f'新桥格 {position:03d}', 'tags': ['bridge', 'small' if small else 'large'],
                    'station': 'bridge', 'bank': bank['id'],
                    'dimensions': [400, 300, 180] if small else [760, 560, 380],
                    'max_g': 8500 if small else 24000,
                    'position': position, 'occupied': False, 'slot_revision': 1}
            events.append({'id': slot['id'], 'sequence': 1, 'record': slot})
        with self.catalog.store.transaction(write=True) as db:
            ingest(db, events)
            revision = stage(db, POLICY, 'load-test')['revision']
            generation = releases.publish(db, revision, 0, 'load-test')['generation']
        return generation

    def test_512_slots_with_8_live_claims_and_p95_under_120ms_under_4_workers(self):
        generation = self.build_catalog()
        # 8 个小格开了投袋单且未到期（510 开出、518 到期）。
        for position in range(1, self.CLAIM_COUNT + 1):
            self.edit('operate', {
                'command': 'hold_slot',
                'payload': {'claim': f'CLAIM-L{position}', 'slot': f'NB-S{position:03d}',
                            'query': dict(BASE_QUERY, minute=510),
                            'bank_revision': 1, 'slot_revision': 1},
                'expected_generation': generation}, f'load-hold-{position}', VIEWER)
            generation = self.catalog.status()['generation']

        query = dict(BASE_QUERY, minute=512, dimensions=[310, 230, 140], mass_g=7200)
        result = self.catalog.search(VIEWER, query)
        ids = [item['id'] for item in result['items']]
        self.assertEqual(len(ids), self.SLOT_COUNT - self.CLAIM_COUNT)
        claimed = {f'NB-S{i:03d}' for i in range(1, self.CLAIM_COUNT + 1)}
        self.assertTrue(claimed.isdisjoint(ids))
        self.assertEqual(result['excluded'].get('格口有未到期投袋单'), self.CLAIM_COUNT)

        workers, rounds = 4, 25
        barrier = Barrier(workers)

        def worker(_):
            durations = []
            barrier.wait(timeout=10)
            for _ in range(rounds):
                start = time.perf_counter()
                self.catalog.search(VIEWER, query)
                durations.append((time.perf_counter() - start) * 1000)
            return durations

        with ThreadPoolExecutor(max_workers=workers) as pool:
            batches = list(pool.map(worker, range(workers)))
        latencies = sorted(value for batch in batches for value in batch)
        rank = max(0, round(0.95 * len(latencies)) - 1)
        p95 = latencies[rank]
        self.assertLess(p95, 120, f'p95={p95:.1f}ms 超过 120ms')
        # 排头策略在 512 格规模下同样成立（本夹具无值班台，desk_first 不应报错）。
        self.catalog.search(VIEWER, dict(query, desk_first=True))
        self.assertEqual(generation, self.catalog.status()['generation'])
