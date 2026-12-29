"""Synthetic integration scenarios for the observed TCCT JSON contract."""
from copy import deepcopy
import json
from pathlib import Path
import unittest
from unittest.mock import patch
from uuid import UUID

from regwatch.collector import collect_source
from regwatch.engine import apply_observations, empty_state
from regwatch.models import digest
from regwatch.publish import event_description
from regwatch.storage import validate_state
from test_tcct_api import pages

NOW = '2026-11-12T00:00:00Z'
LATER = '2026-11-13T01:00:00Z'
ENDPOINT = 'https://www.tcct.or.th/api/proxy/contents/now'
SOURCE = {
    'id': 'tcct-unfair', 'regulator_id': 'tcct', 'title': 'TCCT verdicts',
    'topics': ['competition'], 'url': 'https://www.tcct.or.th/category/verdict',
    'allowed_hosts': ['www.tcct.or.th', 'api.tcct.or.th'], 'mode': 'tcct-api',
    'tcct_category_key': 'verdict', 'tcct_migration_version': 'tcct-api-2026-11',
    'max_pages': 50, 'max_items': 1000, 'min_items': 1, 'asset_budget': 0,
    'max_asset_bytes': 40_000_000, 'validation_status': 'candidate',
}


def api_pages(total=13, *, files=False, key='verdict'):
    result = {number: deepcopy(page) for number, page in pages(total, key).items()}
    for page in result.values():
        for raw in page['data']['contents']:
            number = int(raw['id'].split('-')[-1]) + 1
            raw.update(id=str(UUID(int=number)), title='Synthetic publication ' + str(number))
            if not files:
                raw.update(file_list=[], content='<p>Public source body</p>')
            else:
                for download in raw['file_list']:
                    download['isPublic'] = True
    return result


class ApiTransport:
    def __init__(self, payloads, asset=b'%PDF-1.4 synthetic', statuses=None):
        self.payloads, self.asset = payloads, asset
        self.statuses = statuses or {}
        self.calls = []

    def fetch(self, url, **kwargs):
        self.calls.append((url, deepcopy(kwargs)))
        if url == ENDPOINT:
            number = kwargs['json_body']['page_number']
            value = self.payloads[number]
            if isinstance(value, Exception):
                raise value
            return self.statuses.get(number, 201), {'Content-Type': 'application/json'}, json.dumps(value).encode(), url
        if isinstance(self.asset, Exception):
            raise self.asset
        return 200, {'ETag': 'synthetic-v1'}, self.asset, url


class TcctCollectionTests(unittest.TestCase):
    def collect(self, state, payloads, source=None, now=NOW, **transport_kwargs):
        transport = ApiTransport(payloads, **transport_kwargs)
        status = collect_source(state, source or SOURCE, now, transport)
        return status, transport

    def test_page_numbers_and_last_partial_page_keep_distinct_body_only_ids(self):
        state = empty_state()
        status, transport = self.collect(state, api_pages())
        self.assertEqual(status['status'], 'healthy', status.get('last_error'))
        self.assertEqual(len(state['items']), 13)
        self.assertEqual(status['last_count'], 13)
        self.assertEqual(status['listing_pages_checked'], 2)
        self.assertFalse(status['pagination_truncated'])
        self.assertEqual([kw['json_body']['page_number'] for _, kw in transport.calls], [1, 2])
        self.assertEqual(len({row['canonical_url'] for row in state['items'].values()}), 1)
        self.assertEqual(len({row['item_id'] for row in state['items'].values()}), 13)
        event = state['events'][0]
        self.assertEqual(event['tcct_record_id'], str(UUID(int=1)))
        self.assertEqual(event['source_metadata']['link_role'], 'listing')
        self.assertEqual(event['source_metadata']['detail_url'], None)
        self.assertIsNone(event['published_at'])
        self.assertEqual(event['source_metadata']['source_start_date'], '2026-09-17T00:00:00.000Z')
        self.assertEqual(event['review_status'], 'unreviewed')
        self.assertEqual(event['legal_effect'], 'Not assessed')
        self.assertIn('Category listing', event_description(event))
        self.assertNotIn('Original page', event_description(event))
        validate_state(state)

    def test_second_page_failure_does_not_apply_partial_inventory_or_marker(self):
        state = empty_state()
        legacy = {'url': 'https://www.tcct.or.th/old.pdf', 'title': 'Retained legacy record'}
        apply_observations(state, SOURCE, [legacy], NOW)
        before = deepcopy(state)
        payloads = api_pages()
        payloads[2] = TimeoutError('Synthetic page timeout')
        status, _ = self.collect(state, payloads, now=LATER)
        self.assertEqual(status['status'], 'failed')
        self.assertEqual(state['items'], before['items'])
        self.assertEqual(state['events'], before['events'])
        self.assertEqual(status['observations'], before['sources'][SOURCE['id']]['observations'])
        self.assertEqual(status['last_count'], 1)
        self.assertNotIn('tcct_migration_version', status)

    def test_first_complete_migration_baselines_only_unseen_then_new_updates_normally(self):
        state = empty_state()
        legacy = {'url': 'https://www.tcct.or.th/old.pdf', 'title': 'Old publication'}
        apply_observations(state, SOURCE, [legacy], NOW)
        old_item = deepcopy(next(iter(state['items'].values())))
        old_events = deepcopy(state['events'])
        status, _ = self.collect(state, api_pages(2), now=LATER)
        self.assertEqual(status['tcct_migration_version'], SOURCE['tcct_migration_version'])
        self.assertTrue(status['baseline_complete'])
        self.assertEqual(state['events'][:1], old_events)
        self.assertEqual(state['items'][old_item['item_id']], old_item)
        self.assertEqual([e['event_type'] for e in state['events']], ['BASELINE'] * 3)
        payloads = api_pages(3)
        payloads[1]['data']['contents'][0]['title'] = 'Revised synthetic publication'
        self.collect(state, payloads, now='2026-11-14T00:00:00Z')
        self.assertEqual([e['event_type'] for e in state['events'][-2:]], ['UPDATED', 'NEW'])
        self.assertEqual(len(state['items']), 4)
        count = len(state['events'])
        self.collect(state, payloads, now='2026-11-15T00:00:00Z')
        self.assertEqual(len(state['events']), count)

    def test_missing_migration_marker_does_not_rebaseline_existing_uuid_changes(self):
        state = empty_state()
        self.collect(state, api_pages(1))
        state['sources'][SOURCE['id']].pop('tcct_migration_version')
        payloads = api_pages(2)
        payloads[1]['data']['contents'][0]['title'] = 'Changed existing record'
        self.collect(state, payloads, now=LATER)
        self.assertEqual([e['event_type'] for e in state['events'][-2:]], ['UPDATED', 'BASELINE'])

    def test_apply_failure_rolls_back_all_observations_and_migration_marker(self):
        state = empty_state()
        apply_observations(state, SOURCE, [{'url': SOURCE['url'] + '/legacy', 'title': 'Legacy'}], NOW)
        before = deepcopy(state)
        real_apply = apply_observations

        def fail_after_first(staged, source, candidates, now, **kwargs):
            real_apply(staged, source, candidates[:1], now, **kwargs)
            raise ValueError('Synthetic transition failure')

        with patch('regwatch.tcct_collector.apply_observations', side_effect=fail_after_first):
            status, _ = self.collect(state, api_pages(2), now=LATER)
        self.assertEqual(status['status'], 'failed')
        self.assertEqual(state['items'], before['items'])
        self.assertEqual(state['events'], before['events'])
        self.assertEqual(status['observations'], before['sources'][SOURCE['id']]['observations'])
        self.assertNotIn('tcct_migration_version', status)

    def test_duplicates_schema_drift_and_invalid_uuid_fail_the_whole_scope(self):
        mutations = [
            lambda p: p[2]['data']['contents'][0].update(id=p[1]['data']['contents'][0]['id']),
            lambda p: p[2]['data']['contents'][0].update(id='not-a-uuid'),
            lambda p: p[2]['data']['category'].update(name='Metadata drift'),
            lambda p: p[2]['data']['contents'][0].pop('content'),
            lambda p: p[2]['data']['contents'][0].update(is_draft=True),
        ]
        for mutate in mutations:
            with self.subTest(mutation=mutate):
                payloads = api_pages()
                mutate(payloads)
                state = empty_state()
                status, _ = self.collect(state, payloads)
                self.assertEqual(status['status'], 'failed')
                self.assertEqual(state['items'], {})
                self.assertEqual(state['events'], [])
                self.assertNotIn('tcct_migration_version', status)

    def test_page_and_item_bounds_fail_before_fetching_next_page(self):
        for limit in ({'max_pages': 1}, {'max_items': 12}):
            state = empty_state()
            status, transport = self.collect(state, api_pages(), source={**SOURCE, **limit})
            self.assertEqual(status['status'], 'failed')
            self.assertEqual(len(transport.calls), 1)
            self.assertEqual(state['events'], [])

    def test_large_scope_traverses_more_than_generic_ten_pages(self):
        state = empty_state()
        status, transport = self.collect(state, api_pages(181))
        self.assertEqual(status['status'], 'healthy', status.get('last_error'))
        self.assertEqual(status['last_count'], 181)
        self.assertEqual(len(transport.calls), 16)

    def test_complete_count_drop_retains_last_good_inventory(self):
        state = empty_state()
        self.collect(state, api_pages(13))
        before = deepcopy(state['events'])
        status, _ = self.collect(state, api_pages(2), now=LATER)
        self.assertEqual(status['status'], 'failed')
        self.assertEqual(status['last_count'], 13)
        self.assertEqual(state['events'], before)

    def test_all_downloads_retained_and_extensionless_primary_uses_source_byte_budget(self):
        payloads = api_pages(1, files=True)
        row = payloads[1]['data']['contents'][0]
        row['file_list'].append({**row['file_list'][0], 'id': str(UUID(int=100)),
                                 'fileUrl': 'https://api.tcct.or.th/upload/second'})
        state = empty_state()
        source = {**SOURCE, 'asset_budget': 1}
        status, transport = self.collect(state, payloads, source=source)
        self.assertEqual(status['status'], 'healthy', status.get('last_error'))
        event = state['events'][0]
        self.assertEqual(len(event['source_metadata']['downloads']), 2)
        self.assertTrue(event['source_metadata']['downloads'][0]['isPublic'])
        self.assertEqual(event['attachment_sha256'], digest(b'%PDF-1.4 synthetic'))
        self.assertEqual(transport.calls[-1][1]['max_bytes'], 40_000_000)
        self.assertEqual(event['source_metadata']['link_role'], 'document')

    def test_private_primary_retained_as_metadata_without_network(self):
        payloads = api_pages(1, files=True)
        payloads[1]['data']['contents'][0]['file_list'][0]['isPublic'] = False
        state = empty_state()
        status, transport = self.collect(state, payloads, source={**SOURCE, 'asset_budget': 1})
        self.assertEqual([url for url, _ in transport.calls], [ENDPOINT])
        self.assertEqual(status['status'], 'degraded')
        self.assertEqual(status['attachment_checks'], 0)
        self.assertEqual(status['attachment_backlog'], 1)
        self.assertFalse(state['events'][0]['source_metadata']['downloads'][0]['isPublic'])
        self.assertIsNone(state['events'][0]['attachment_sha256'])
        validate_state(state)

    def test_public_guard_denies_conflicts_and_retained_cms(self):
        from regwatch.tcct_collector import _check_assets
        cms_url = 'https://api.tcct.or.th/upload/00000000-0000-0000-0000-000000000001'
        row = {'url': cms_url, 'document_url': cms_url, 'title': 'CMS',
               'tcct_record_id': str(UUID(int=1)),
               'source_metadata': {'downloads': [{'fileUrl': cms_url, 'isPublic': True}]}}
        conflict = deepcopy(row)
        conflict['tcct_record_id'] = str(UUID(int=2))
        conflict['source_metadata']['downloads'][0]['isPublic'] = False
        source = {**SOURCE, 'asset_budget': 2}
        for rows, retained in (([row, conflict], False), ([], True)):
            with self.subTest(retained=retained):
                state = empty_state()
                if retained:
                    apply_observations(state, source, [row], NOW)
                transport = ApiTransport({})
                _, errors, due, checked = _check_assets(state, source, deepcopy(rows), LATER, transport)
                self.assertEqual(transport.calls, [])
                self.assertEqual(checked, 0)
                self.assertEqual(due, 1 if retained else 2)
                self.assertTrue(errors)

    def test_attachment_redirect_guard_stops_before_second_request(self):
        from regwatch.tcct_collector import _attachment_guard
        from regwatch.transport import Transport, AccessBlocked
        public = 'https://api.tcct.or.th/upload/00000000-0000-0000-0000-000000000001'
        private = 'https://api.tcct.or.th/upload/00000000-0000-0000-0000-000000000002'
        transport = Transport(SOURCE['allowed_hosts'])
        with patch.object(transport, '_policy', return_value=0) as policy, \
                patch.object(transport, '_raw', return_value=(302, {'Location': private}, b'')) as raw:
            with self.assertRaises(AccessBlocked):
                transport.fetch(public, content_url_guard=_attachment_guard(public, {public}))
            self.assertEqual(raw.call_count, 1)
            self.assertEqual(policy.call_count, 1)

    def test_attachment_robots_redirect_stops_before_content_request(self):
        from regwatch.tcct_collector import _attachment_guard
        from regwatch.transport import Transport, AccessBlocked
        public = 'https://api.tcct.or.th/upload/00000000-0000-0000-0000-000000000001'
        private = 'https://api.tcct.or.th/upload/00000000-0000-0000-0000-000000000002'
        robots = 'https://api.tcct.or.th/robots.txt'
        transport = Transport(SOURCE['allowed_hosts'])
        with patch.object(transport, '_raw', return_value=(302, {'Location': private}, b'')) as raw:
            with self.assertRaisesRegex(AccessBlocked, 'robots redirect outside policy path'):
                transport.fetch(public, content_url_guard=_attachment_guard(public, {public}))
            self.assertEqual(raw.call_count, 1)
            self.assertEqual(raw.call_args.args[0], robots)

    def test_attachment_robots_guard_uses_separate_policy_cache(self):
        from regwatch.tcct_collector import _attachment_guard
        from regwatch.transport import Transport, AccessBlocked
        public = 'https://api.tcct.or.th/upload/00000000-0000-0000-0000-000000000001'
        private = 'https://api.tcct.or.th/upload/00000000-0000-0000-0000-000000000002'
        robots = 'https://api.tcct.or.th/robots.txt'
        transport = Transport(SOURCE['allowed_hosts'])
        with patch.object(transport, '_raw', return_value=(200, {}, b'User-agent: *\nAllow: /')) as raw:
            transport._policy(public)
            self.assertEqual(raw.call_count, 1)
        with patch.object(transport, '_raw', return_value=(302, {'Location': private}, b'')) as raw:
            with self.assertRaisesRegex(AccessBlocked, 'robots redirect outside policy path'):
                transport.fetch(public, content_url_guard=_attachment_guard(public, {public}))
            self.assertEqual(raw.call_count, 1)
            self.assertEqual(raw.call_args.args[0], robots)

    def test_attachment_robots_guard_preserves_policy_checks(self):
        from regwatch.tcct_collector import _attachment_guard
        from regwatch.transport import Transport, AccessBlocked
        public = 'https://api.tcct.or.th/upload/00000000-0000-0000-0000-000000000001'
        robots = 'https://api.tcct.or.th/robots.txt'
        for status, body in ((429, b''), (200, b'User-agent: *\nDisallow: /upload/')):
            with self.subTest(status=status):
                transport = Transport(SOURCE['allowed_hosts'])
                with patch.object(transport, '_raw', return_value=(status, {}, body)) as raw:
                    with self.assertRaises(AccessBlocked):
                        transport.fetch(public, content_url_guard=_attachment_guard(public, {public}))
                    self.assertEqual(raw.call_count, 1)
                    self.assertEqual(raw.call_args.args[0], robots)
        transport = Transport(SOURCE['allowed_hosts'])
        with patch.object(transport, '_raw', side_effect=[(200, {}, b'User-agent: *\nAllow: /'), (200, {}, b'%PDF-1.4')]) as raw:
            self.assertEqual(transport.fetch(public, content_url_guard=_attachment_guard(public, {public}))[2], b'%PDF-1.4')
            self.assertEqual([c.args[0] for c in raw.call_args_list], [robots, public])

    def test_asset_failure_degrades_complete_listing_and_still_finishes_baseline(self):
        state = empty_state()
        status, _ = self.collect(state, api_pages(1, files=True), source={**SOURCE, 'asset_budget': 1}, asset=ValueError('Synthetic PDF failure'))
        self.assertEqual(status['status'], 'degraded')
        self.assertEqual(status['last_count'], 1)
        self.assertEqual(status['tcct_migration_version'], SOURCE['tcct_migration_version'])
        self.assertEqual(state['events'][0]['event_type'], 'BASELINE')

    def test_budget_reserves_current_and_retained_check_without_clearing_old_errors(self):
        state = empty_state()
        old_time = '2026-11-10T00:00:00Z'
        legacy_urls = ['https://www.tcct.or.th/legacy1.pdf',
                       'https://www.tcct.or.th/legacy2.pdf']
        apply_observations(state, SOURCE, [
            {'url': url, 'document_url': url, 'title': 'Retained legacy',
             'attachment_sha256': digest(b'%PDF-1.4 historical'),
             'asset': {'last_attempt_at': old_time, 'last_error': 'HTTP 404'}}
            for url in legacy_urls], old_time)
        source = {**SOURCE, 'asset_budget': 1}
        status, first = self.collect(state, api_pages(1, files=True), source=source)
        current_url = next(url for url, _ in first.calls if url != ENDPOINT)
        self.assertNotIn(current_url, legacy_urls)
        self.assertEqual(status['status'], 'degraded')
        self.assertIn('retained unresolved=2', status['last_error'])
        self.assertEqual(status['attachment_checks'], 1)
        status, second = self.collect(state, api_pages(1, files=True),
                                      source={**SOURCE, 'asset_budget': 2}, now=LATER)
        checked = [url for url, _ in second.calls if url != ENDPOINT]
        self.assertEqual(len(checked), 2)
        self.assertIn(current_url, checked)
        self.assertEqual(len(set(checked) & set(legacy_urls)), 1)
        self.assertEqual(status['status'], 'degraded')
        self.assertIn('retained unresolved=1', status['last_error'])
        self.assertEqual(status['attachment_checks'], 2)
        validate_state(state)

    def test_unchecked_current_attachment_error_cannot_turn_health_green(self):
        state = empty_state()
        payloads = api_pages(1, files=True)
        failed, _ = self.collect(state, payloads, source={**SOURCE, 'asset_budget': 1},
                                 asset=ValueError('HTTP 404'))
        self.assertEqual(failed['status'], 'degraded')
        self.assertIn('current unresolved=1', failed['last_error'])
        held, no_check = self.collect(state, payloads, now=LATER)
        self.assertEqual(len(no_check.calls), 1)
        self.assertEqual(held['status'], 'degraded')
        self.assertIn('current unresolved=1', held['last_error'])
        self.assertEqual(held['attachment_checks'], 0)
        repaired, checked = self.collect(state, payloads,
                                         source={**SOURCE, 'asset_budget': 1}, now=LATER)
        self.assertEqual(len(checked.calls), 2)
        self.assertEqual(repaired['status'], 'healthy')
        self.assertIsNone(repaired['last_error'])
        validate_state(state)

    def test_changed_primary_locator_does_not_inherit_old_error(self):
        state = empty_state()
        payloads = api_pages(1, files=True)
        self.collect(state, payloads, source={**SOURCE, 'asset_budget': 1},
                     asset=ValueError('HTTP 404'))
        payloads[1]['data']['contents'][0]['file_list'][0]['fileUrl'] = (
            'https://api.tcct.or.th/upload/new-locator')
        status, _ = self.collect(state, payloads, now=LATER)
        observation = next(iter(status['observations'].values()))
        self.assertEqual(observation['asset'], {})
        self.assertIsNone(observation['attachment_sha256'])
        self.assertEqual(status['attachment_backlog'], 1)
        validate_state(state)

    def test_legacy_migration_route_preserves_failure_identity_and_budget(self):
        from regwatch.tcct_collector import _check_assets
        from regwatch.engine import item_identity
        legacy_url = 'https://www.tcct.or.th/assets/portals/1/files/retired.pdf'
        cms_url = 'https://api.tcct.or.th/upload/00000000-0000-0000-0000-000000000001'
        pdf = b'%PDF-1.4 synthetic migration'
        expected = digest(pdf)
        legacy = {'url': legacy_url, 'document_url': legacy_url, 'title': 'Legacy',
                  'attachment_sha256': expected, 'asset': {'last_error': 'HTTP 404'}}
        cms = {'url': cms_url, 'document_url': cms_url, 'title': 'CMS',
               'tcct_record_id': str(UUID(int=1)), 'attachment_sha256': expected,
               'source_metadata': {'downloads': [{'fileUrl': cms_url, 'isPublic': True}]},
               'asset': {'last_check_at': LATER, 'last_error': None}}
        for response, expected_status in ((pdf, 'byte-match'), (b'%PDF-1.4 different', 'failed'),
                                          (b'<html>blocked</html>', 'failed')):
            with self.subTest(expected_status=expected_status, response=response):
                state = empty_state()
                source = {**SOURCE, 'asset_budget': 1}
                apply_observations(state, source, [legacy, cms], NOW)
                before = deepcopy(state)
                transport = ApiTransport({}, asset=response)
                extras, errors, due, checked = _check_assets(state, source, [deepcopy(cms)], LATER, transport)
                self.assertEqual((due, checked), (1, 1))
                self.assertEqual([url for url, _ in transport.calls], [cms_url])
                self.assertEqual(transport.calls[0][1]['headers'], {})
                ident, row, old = extras[0]
                self.assertEqual(ident, item_identity(source, legacy))
                self.assertEqual(row['document_url'], legacy_url)
                self.assertEqual(row['asset']['last_error'], 'HTTP 404')
                self.assertEqual(row['asset']['migration_attempt']['status'], expected_status)
                self.assertEqual(state, before)
                apply_observations(state, source, [row], LATER, mark_healthy=False)
                self.assertEqual(state['events'], before['events'])
                second = ApiTransport({})
                _, _, due, checked = _check_assets(state, source, [deepcopy(cms)], LATER, second)
                self.assertEqual((due, checked), (1, 0))
                self.assertEqual(second.calls, [])
                validate_state(state)

    def test_legacy_migration_without_unique_current_candidate_holds_backlog(self):
        from regwatch.tcct_collector import _check_assets
        legacy_url = 'https://www.tcct.or.th/assets/portals/1/files/retired.pdf'
        legacy = {'url': legacy_url, 'document_url': legacy_url, 'title': 'Legacy',
                  'asset': {'last_error': 'HTTP 404'}}
        state = empty_state()
        source = {**SOURCE, 'asset_budget': 1}
        apply_observations(state, source, [legacy], NOW)
        transport = ApiTransport({})
        extras, errors, due, checked = _check_assets(state, source, [], LATER, transport)
        self.assertEqual((due, checked), (1, 0))
        self.assertEqual(extras, [])
        self.assertEqual(transport.calls, [])

    def test_integrated_migration_and_current_lane_share_budget(self):
        from regwatch.tcct_collector import _check_assets
        from regwatch.engine import item_identity
        legacy_url = 'https://www.tcct.or.th/assets/portals/1/files/retired.pdf'
        cms_url = 'https://api.tcct.or.th/upload/00000000-0000-0000-0000-000000000001'
        fresh_url = 'https://api.tcct.or.th/upload/00000000-0000-0000-0000-000000000002'
        pdf = b'%PDF-1.4 synthetic migration'
        expected = digest(pdf)
        legacy = {'url': legacy_url, 'document_url': legacy_url, 'title': 'Legacy',
                  'attachment_sha256': expected, 'asset': {'last_error': 'HTTP 404'}}
        cms = {'url': cms_url, 'document_url': cms_url, 'title': 'CMS',
               'tcct_record_id': str(UUID(int=1)), 'attachment_sha256': expected,
               'source_metadata': {'downloads': [{'fileUrl': cms_url, 'isPublic': True}]},
               'asset': {'last_check_at': LATER, 'last_error': None}}
        fresh = {'url': fresh_url, 'document_url': fresh_url, 'title': 'Fresh',
                 'tcct_record_id': str(UUID(int=2)),
                 'source_metadata': {'downloads': [{'fileUrl': fresh_url, 'isPublic': True}]}}
        state = empty_state()
        source = {**SOURCE, 'asset_budget': 2}
        apply_observations(state, source, [legacy, cms], NOW)
        rows = [deepcopy(cms), deepcopy(fresh)]
        transport = ApiTransport({}, asset=pdf)
        extras, errors, due, checked = _check_assets(state, source, rows, LATER, transport)
        self.assertEqual((due, checked), (2, 2))
        self.assertEqual([url for url, _ in transport.calls], [fresh_url, cms_url])
        ident, row, _ = extras[0]
        self.assertEqual(ident, item_identity(source, legacy))
        self.assertEqual(row['asset']['last_error'], 'HTTP 404')
        self.assertEqual(row['asset']['migration_attempt']['status'], 'byte-match')
        apply_observations(state, source, rows + [row], LATER, mark_healthy=False)
        second = ApiTransport({}, asset=pdf)
        _, _, due, checked = _check_assets(state, source, [deepcopy(cms), deepcopy(fresh)], LATER, second)
        self.assertEqual((due, checked), (1, 0))
        self.assertEqual(second.calls, [])
        validate_state(state)

    def test_changed_primary_url_outside_budget_drops_old_asset_and_is_due_same_day(self):
        state = empty_state()
        payloads = api_pages(1, files=True)
        self.collect(state, payloads, source={**SOURCE, 'asset_budget': 1})
        original_event = deepcopy(state['events'][0])
        replacement = 'https://api.tcct.or.th/upload/replacement'
        payloads[1]['data']['contents'][0]['file_list'][0]['fileUrl'] = replacement
        status, _ = self.collect(state, payloads, now=NOW)
        observation = next(iter(status['observations'].values()))
        self.assertIsNone(observation['attachment_sha256'])
        self.assertEqual(observation['asset'], {})
        self.assertEqual(next(iter(state['items'].values()))['canonical_url'], replacement)
        self.assertEqual(state['events'][0], original_event)
        status, transport = self.collect(state, payloads, source={**SOURCE, 'asset_budget': 1}, now=NOW,
                                         asset=b'%PDF-1.4 replacement')
        self.assertEqual(transport.calls[-1][0], replacement)
        observation = next(iter(status['observations'].values()))
        self.assertEqual(observation['attachment_sha256'], digest(b'%PDF-1.4 replacement'))
        self.assertEqual(observation['asset']['final_url'], replacement)

    def test_counter_changes_do_not_create_event_but_body_changes_do(self):
        state = empty_state()
        payloads = api_pages(1)
        self.collect(state, payloads)
        payloads[1]['data']['contents'][0].update(view_count=9000, owner={'id': 'ignored'})
        self.collect(state, payloads, now=LATER)
        self.assertEqual(len(state['events']), 1)
        payloads[1]['data']['contents'][0]['content'] = '<p>Changed body</p>'
        self.collect(state, payloads, now='2026-11-14T00:00:00Z')
        self.assertEqual(state['events'][-1]['event_type'], 'UPDATED')
        self.assertNotIn('owner', json.dumps(state))

    def test_shared_uuid_merges_memberships_without_conflating_source_observations(self):
        state = empty_state()
        self.collect(state, api_pages(1))
        other = {**SOURCE, 'id': 'tcct-another'}
        self.collect(state, api_pages(1), source=other)
        self.assertEqual(len(state['items']), 1)
        self.assertEqual(next(iter(state['items'].values()))['source_ids'], ['tcct-another', 'tcct-unfair'])
        self.assertEqual(len(state['events']), 2)


class TcctEngineTests(unittest.TestCase):
    def test_non_tcct_identity_and_hash_remain_exactly_legacy_formula(self):
        state = empty_state()
        source = {**SOURCE, 'id': 'ordinary-source', 'regulator_id': 'example', 'mode': 'html'}
        record = {'url': 'https://www.tcct.or.th/ordinary', 'title': 'Ordinary record'}
        apply_observations(state, source, [record], NOW)
        metadata = {k: record.get(k) for k in ('title', 'summary', 'published_at', 'publication_date_raw', 'modified_at', 'selected_text_sha256', 'document_url', 'document_id')}
        event = state['events'][0]
        self.assertEqual(event['item_id'], 'item-' + digest(record['url'])[:32])
        self.assertEqual(event['content_sha256'], digest(metadata))
        self.assertNotIn('source_metadata', event)
        self.assertNotIn('tcct_record_id', event)

    def test_uuid_identity_is_scoped_and_validated_before_any_transition(self):
        for record_id in ('not-a-uuid', True, str(UUID(int=1)).upper() + 'x'):
            with self.subTest(record_id=record_id):
                state = empty_state()
                with self.assertRaises(ValueError):
                    apply_observations(state, SOURCE, [{'url': SOURCE['url'], 'title': 'Bad', 'tcct_record_id': record_id}], NOW)
                self.assertEqual(state['items'], {})
        state = empty_state()
        with self.assertRaises(ValueError):
            apply_observations(state, {**SOURCE, 'regulator_id': 'other'}, [{'url': SOURCE['url'], 'title': 'Bad', 'tcct_record_id': str(UUID(int=1))}], NOW)


if __name__ == '__main__':
    unittest.main()
