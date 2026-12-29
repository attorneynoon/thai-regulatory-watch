"""Review-only exact public-relations source; not a legacy DIP recovery."""
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
import unittest
from unittest.mock import Mock
from regwatch.adapters import parse_document
from regwatch.collector import collect_source
from regwatch.engine import apply_observations, empty_state
from regwatch.registry import load_registry
from regwatch.publicform import validate_public_form

ROOT = Path(__file__).resolve().parents[1]
EXPECTED = [('/news/ndq3ndy-2026-12-28-125559/',
  '2026-12-28T12:55:59+07:00',
  'aa0e7a26c1b43831f341db76cf791266b1bcd5958637b86d275976b358a4dd68'),
 ('/news/ndq3mdg-2026-12-26-080500/',
  '2026-12-26T08:05:00+07:00',
  '8b78d32aa5a6018c7eec97addd63d8e82caee7513d4b176b5d04d96ba1cf3b3c'),
 ('/news/ndq2ote-2026-12-25-151817/',
  '2026-12-25T15:18:17+07:00',
  '4237b9a769f1a0248b3b4502f4fd32fea7c9995495a50a51fb37a58c185fce6c'),
 ('/news/ndq2odi-2026-12-24-145736/',
  '2026-12-24T14:57:36+07:00',
  'b2b80e8d8cf2bdc42475c01c22d2e06e3a846d492c4a01850e42eb4be2f0ab6f'),
 ('/news/ndqxotk-2026-12-22-141924/',
  '2026-12-22T14:19:24+07:00',
  '69140737c6587f4b9d45594804bbe47c9db61d4dd564aa22401947c488c05c3f'),
 ('/news/ndq3nda-2026-12-22-103320/',
  '2026-12-22T10:33:20+07:00',
  '57ae396b62d91cfd36cd40bb44126942509a101f91471812899ad9345e596f44'),
 ('/news/ndqxmzg-2026-12-21-142335/',
  '2026-12-21T14:23:35+07:00',
  '08d245392753230654b17f91044326761ba1722fc4944d4dbaa05f730eb7f2f4'),
 ('/news/ndqxmdk-2026-12-19-191018/',
  '2026-12-19T19:10:18+07:00',
  '0c153687f03346afc4091a444f295df9a71aeee7a590f04fed46e0b925e614eb'),
 ('/news/ndqwmzc-2026-12-18-095008/',
  '2026-12-18T09:50:08+07:00',
  'f8b6dc2a1f8e56d9066bc9b3cbf75cead3db36f638a8f73cfcfeced3efedd46e'),
 ('/news/ndm5nzm-2026-12-15-165535/',
  '2026-12-15T16:55:35+07:00',
  '55646c8a7767230d80361aa90bcd27f4ae6d9dcbafbe3d45bab570afce1407e4'),
 ('/news/ndm3nzg-2026-12-14-151846/',
  '2026-12-14T15:18:46+07:00',
  '05071553665c8a3f9c53e583d70bf73e89a1bfe351c73b4d4ebc55d0d84a34ff'),
 ('/news/ndi1mtm-2026-12-09-132738/',
  '2026-12-09T13:27:38+07:00',
  '39294901778d1bb1a46a3cb64b76835cc50fc5421b24f191b6e0f640c8eeee47')]

class DipPrCategoryReview(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sources = {s['id']: s for s in load_registry(ROOT/'config/sources.yml')}
        cls.source = cls.sources['dip-pr-category-review-01']
        cls.body = (ROOT/cls.source['fixture']).read_bytes()

    def test_exact_extracted_publication_metadata(self):
        rows, more = parse_document(self.source, self.body, self.source['url'])
        self.assertEqual([], more)
        self.assertEqual(12, len(rows))
        actual = [(row['url'].removeprefix('https://www.ipthailand.go.th'),
                   row['published_at'], sha256(row['title'].encode()).hexdigest()) for row in rows]
        self.assertEqual(EXPECTED, actual)
        self.assertEqual(12, len({row['url'] for row in rows}))
        for row in rows:
            self.assertEqual(row['published_at'], row['publication_date_raw'])
            self.assertIsNone(row.get('document_id'))
            self.assertIsNone(row.get('modified_at'))
            self.assertIsNone(row.get('document_url'))

    def test_filter_duplicate_wrong_host_procurement_and_navigation(self):
        def item(url, title):
            return (f'<div class="post-item"><h3 class="post-title"><a href="{url}">{title}</a></h3>'
                    '<time class="entry-date published" datetime="2026-12-31T12:00:00+07:00">31 ธ.ค.</time></div>')
        insert = ''.join([
            item(EXPECTED[0][0], 'Duplicate'),
            item('https://example.com/news/foreign/', 'Foreign host'),
            item('/news/office/', 'ประกาศจัดซื้อ'),
            item('/not-news/path/', 'Wrong route'),
            '<nav>'+item('/news/menu/', 'Navigation item')+'</nav>',
        ])
        changed=self.body.replace(b'</div></body>',insert.encode()+b'</div></body>')
        self.assertNotEqual(self.body,changed)
        self.assertEqual(parse_document(self.source,self.body,self.source['url']),
                         parse_document(self.source,changed,self.source['url']))

    def test_distinct_pending_source_no_legacy_freshness_or_identity_credit(self):
        self.assertFalse(self.source['enabled'])
        self.assertEqual('pending',self.source['validation_status'])
        old=self.sources['dip-listing-01']
        self.assertTrue(old['enabled'])
        self.assertEqual('verified', old['validation_status'])
        self.assertEqual('json', old['mode'])
        self.assertEqual(['webnew.ipthailand.go.th'], old['allowed_hosts'])
        state=empty_state()
        apply_observations(state,old,[{'url':old['url'],'title':'Synthetic legacy item'}],'2026-11-30T01:58:03Z')
        saved=deepcopy(state['sources'][old['id']])
        # Explicit offline invocation tests collector mechanics only, not CLI enablement.
        transport=Mock()
        transport.fetch.return_value=(200,{},self.body,self.source['url'])
        result=collect_source(state,self.source,'2026-12-29T08:31:11Z',transport=transport,root=ROOT)
        self.assertEqual(12,result['last_count'])
        self.assertEqual(saved,state['sources'][old['id']])
        self.assertEqual(12,len(result['observations']))
        self.assertFalse(set(saved['observations']) & set(result['observations']))
        self.assertEqual(1,transport.fetch.call_count)
        self.assertTrue(all(event['event_type']=='BASELINE' for event in state['events'] if event['source_id']==self.source['id']))

    def test_amlo_observed_csrf_control_contract_fails_closed(self):
        source=self.sources['amlo-listing-01']
        body=(ROOT/'tests/fixtures/repairs/amlo-entry-csrf-redacted-20261229.html').read_bytes()
        with self.assertRaisesRegex(ValueError,'Public navigation form fields changed'):
            validate_public_form(source,body,source['url'])
        state=empty_state()
        transport=Mock()
        transport.fetch.return_value=(200,{},body,source['url'])
        outcome=collect_source(state,source,'2026-12-29T08:31:11Z',transport=transport,root=ROOT)
        self.assertEqual('failed',outcome['status'])
        self.assertIsNone(outcome['last_success_at'])
        self.assertEqual('Public navigation form fields changed',outcome['last_error'])
        self.assertEqual(1,transport.fetch.call_count)
        self.assertNotIn('form',transport.fetch.call_args.kwargs)
