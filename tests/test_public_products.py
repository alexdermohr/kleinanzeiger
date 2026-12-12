"""Public product profiles reuse the SACD transport and radar history.

All fixtures are offline. Real user profiles and systemd are not touched.
"""
import json
from itertools import count
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from test_public_sacd import card, page
from mark_api.bargain_hunter import DealInputError, search_url
from mark_api.bargain_radar import run as radar_run
from mark_api.public_sacd import fetch_html, parse_search_html, run_public, PublicFetchDeferred
from mark_api.radar_watch import RadarWatch
from mark_api.public_product_detail import parse_detail, fetch_detail


class PublicProductTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.manager = RadarWatch(root / 'data', root / 'units')
        self.profile = self.manager.create_public('Blu-ray Laufwerk')
        clock = patch('mark_api.public_sacd._attempt_time', side_effect=count(1800000000, 1801))
        clock.start()
        self.addCleanup(clock.stop)
        no_notify = patch('mark_api.bargain_radar.shutil.which', return_value=None)
        no_notify.start()
        self.addCleanup(no_notify.stop)

    @staticmethod
    def detail(title, price, visible=None):
        # Offline fixture based on documented classic detail-page selectors.
        # This is not a live-provider acceptance test.
        return ('<html><body><h1 id="viewad-title">'
                + ''.join('<span class="pvap-reserved-title'
                          + ('' if visible == state else ' is-hidden')
                          + '">' + label + ' •</span>'
                          for state, label in (('reserved', 'Reserviert'), ('deleted', 'Gelöscht')))
                + title + '</h1><h2 id="viewad-price">' + price + '</h2></body></html>')

    def test_catalog_policy_rotation_priority_and_detail_budget(self):
        from mark_api.bargain_hunter import catalog_match
        policy = {"version": 2, "queries": ["Blu-ray Laufwerk", "Blu-ray Brenner", "BD-ROM"],
                  "targets": {"model:A:BW-16D1HT": "80.00", "model:A:BW-16D1HT PRO": "85.00",
                              "model:B:WH16NS40": "70.00", "model:C:IHOS104": "30.00"}}
        original = self.profile.read_bytes()
        self.assertEqual(self.manager.set_public_catalog(self.profile, policy), policy)
        self.assertEqual(self.manager.price_policy(self.profile), policy)
        self.assertEqual(self.profile.read_bytes(), original)
        self.assertEqual(len(self.manager.price_target_models(self.profile)), 4)
        self.assertEqual(catalog_match('ASUS BW-16D1HT PRO Laufwerk', policy['targets']),
                         'model:A:BW-16D1HT PRO')
        self.assertIsNone(catalog_match('BW-16D1HT und WH16NS40', policy['targets']))
        self.assertIsNone(catalog_match('iHOS1040', policy['targets']))
        self.assertIsNone(catalog_match('Ersatzlaser für iHOS104', policy['targets']))
        calls = []
        def fetch(expected, body):
            def callback(url):
                self.assertEqual(url, expected)
                calls.append(url)
                return body
            return callback
        with patch('mark_api.bargain_radar.shutil.which', return_value='/mock/notify-send'), \
             patch('mark_api.bargain_radar.subprocess.run') as notifier:
            baseline = run_public(self.profile, fetcher=fetch(search_url('Blu-ray Laufwerk'),
                                       self.empty_page(query='blu ray laufwerk')))
            self.assertEqual(baseline['candidate_events'], 0)
            rows = page(card('1234567', 'Lite-On iHOS104', '25 €'),
                        card('1234568', 'LG WH16NS40 Blu-ray', '60 €'),
                        card('1234569', 'ASUS BW-16D1HT PRO', '85 €'),
                        card('1234570', 'ASUS BW-16D1HT', '81 €'),
                        card('1234571', 'Unbekanntes Blu-ray Laufwerk', '20 €'),
                        card('1234572', 'Ersatzlaser für iHOS104', '5 €'))
            arrived = run_public(self.profile, fetcher=fetch(search_url('Blu-ray Brenner'), rows))
            self.assertEqual(arrived['public_search']['catalog_matches'], 4)
            self.assertEqual(arrived['known_candidate_count'], 4)
            self.assertEqual([x['id'] for x in arrived['detail_pending']], ['1234569','1234568','1234567'])
            self.assertFalse(any(x['personal_price_met'] for x in arrived['known_candidates'] if x['id']=='1234570'))
            notifier.assert_not_called()
            for uid, title, price in (('1234569','ASUS BW-16D1HT PRO','85 €'),
                                      ('1234568','LG WH16NS40 Blu-ray','60 €'),
                                      ('1234567','Lite-On iHOS104','25 €')):
                expected = next(x['url'] for x in arrived['detail_pending'] if x['id']==uid)
                detail = run_public(self.profile, fetcher=fetch(expected,self.detail(title,price)))
                self.assertEqual(detail['detail_checked']['status'],'available')
                self.assertEqual(detail['verified_detail_events'],1)
            self.assertEqual(notifier.call_count,3)
            # A manual legacy product scan shares the budget but must not reset
            # or advance the catalog search cursor.
            legacy = self.manager.create_public('Other device')
            run_public(legacy,fetcher=fetch(search_url('Other device'),self.empty_page(query='other device')))
            after = run_public(self.profile,fetcher=fetch(search_url('BD-ROM'),self.empty_page(query='bd rom')))
            self.assertEqual(after['public_search']['query_index'],3)
            self.assertEqual(len(calls),7)
            self.assertEqual(notifier.call_count,3)
            self.assertEqual(self.profile.read_bytes(),original)

    def test_catalog_policy_validation_and_recheck_current_limits(self):
        policy = {"version":2,"queries":["Blu-ray Laufwerk"],
                  "targets":{"model:A:BC-12D2HT":"70.00","model:C:IHOS104":"30.00"}}
        self.manager.set_public_catalog(self.profile,policy)
        before=(self.profile.parent/'preisziele.json').read_bytes()
        for bad in (dict(policy,queries=['Blu-ray Laufwerk','Blu-ray Laufwerk']),
                    dict(policy,targets={'profile:MAX':'70.00'}),
                    dict(policy,targets={'model:A:BC-12D2HT':'70.00','model:C:BC12D2HT':'60.00'}),
                    dict(policy,targets={'model:A:HP':'70.00'})):
            with self.assertRaises(ValueError):
                self.manager.set_public_catalog(self.profile,bad)
            self.assertEqual((self.profile.parent/'preisziele.json').read_bytes(),before)
        exact=self.manager.create_public('ASUS BC-12D2HT',exact_model=True)
        with self.assertRaises(ValueError):
            self.manager.set_public_catalog(exact,policy)
        with self.assertRaises(ValueError):
            self.manager.set_price_target(self.profile,'profile:MAX','50')
        run_public(self.profile,fetcher=lambda _:self.empty_page(query='blu ray laufwerk'))
        arriving=page(card('1234567','ASUS BC-12D2HT','65 €'),card('1234568','Lite-On iHOS104','25 €'))
        queued=run_public(self.profile,fetcher=lambda _:arriving)
        self.assertEqual(len(queued['detail_pending']),2)
        self.manager.set_price_target(self.profile,'model:A:BC-12D2HT','60')
        self.assertEqual(self.manager.price_policy(self.profile)['version'],2)
        with patch('mark_api.bargain_radar.shutil.which', return_value='/mock/notify-send'), \
             patch('mark_api.bargain_radar.subprocess.run') as notifier:
            def check(url):
                self.assertEqual(url,queued['detail_pending'][1]['url'])
                return self.detail('Lite-On iHOS104','25 €','reserved')
            checked=run_public(self.profile,fetcher=check)
            self.assertEqual(checked['detail_checked']['status'],'reserved')
            self.assertEqual(checked['detail_pending'],[])
            notifier.assert_not_called()

    def test_large_catalog_roundtrip_and_existing_price_update(self):
        from mark_api.radar_watch import MAX_PUBLIC_CATALOG_MODELS
        from mark_api.bargain_hunter import catalog_match
        targets = {f'model:B:TEST-{i:03d}': '20.00'
                   for i in range(MAX_PUBLIC_CATALOG_MODELS - 1)}
        targets['model:A:BDR-212UBK'] = '100.00'
        policy = {'version': 2, 'queries': ['Blu-ray Laufwerk', 'BD-ROM'],
                  'targets': targets}
        original = self.profile.read_bytes()
        self.assertEqual(self.manager.set_public_catalog(self.profile, policy), policy)
        self.assertEqual(self.manager.price_policy(self.profile), policy)
        self.assertEqual(len(self.manager.price_target_models(self.profile)), 128)
        self.assertEqual(catalog_match('Pioneer BDR-212UBK', targets),
                         'model:A:BDR-212UBK')
        self.manager.set_price_target(self.profile, 'model:A:BDR-212UBK', '90')
        self.assertEqual(self.manager.price_targets(self.profile)['model:A:BDR-212UBK'], '90.00')
        self.assertEqual(len(self.manager.price_targets(self.profile)), 128)
        target_file = self.profile.parent / 'preisziele.json'
        before = target_file.read_bytes()
        oversized = dict(policy, targets=dict(targets, **{'model:C:TEST-999': '20.00'}))
        with self.assertRaises(ValueError):
            self.manager.set_public_catalog(self.profile, oversized)
        self.assertEqual(target_file.read_bytes(), before)
        self.assertEqual(self.profile.read_bytes(), original)

    def test_large_catalog_rejects_unreadable_serialization(self):
        policy = {'version': 2, 'queries': ['Blu-ray Laufwerk'],
                  'targets': {'model:A:BDR-212UBK': '100.00'}}
        self.manager.set_public_catalog(self.profile, policy)
        target_file = self.profile.parent / 'preisziele.json'
        before = target_file.read_bytes()
        targets = {f'model:B:{"X" * 36}{i:03d}': '20.00' for i in range(128)}
        queries = ['光' * 159 + str(i) for i in range(6)]
        with self.assertRaisesRegex(ValueError, 'Preisziel-Datei zu groß'):
            self.manager.set_public_catalog(self.profile,
                                           dict(policy, queries=queries, targets=targets))
        self.assertEqual(target_file.read_bytes(), before)
        self.assertEqual(self.manager.price_policy(self.profile), policy)

    def test_profile_identity_url_timer_and_targets(self):
        self.assertEqual(self.manager.create_public(' Blu-ray Laufwerk '), self.profile)
        exact = self.manager.create_public('Blu-ray Laufwerk', exact_model=True)
        self.assertNotEqual(exact, self.profile)
        self.assertEqual(self.manager.load(self.profile)['search_url'], search_url('Blu-ray Laufwerk'))
        self.assertEqual(self.manager.price_targets(self.profile), {})
        original = self.profile.read_bytes()
        self.manager.set_price_target(self.profile, 'profile:MAX', '80')
        self.assertEqual(self.manager.price_targets(self.profile), {'profile:MAX': '80.00'})
        self.assertEqual(self.manager.create_public('Blu-ray Laufwerk'), self.profile)
        self.assertEqual(self.profile.read_bytes(), original)
        self.assertEqual(self.manager.price_target_models(self.profile),
                         {'profile:MAX': 'Blu-ray Laufwerk · persönlicher Angebotspreis'})
        with self.assertRaises(ValueError):
            self.manager.set_price_target(self.profile, 'denon:DCD1700NE', '80')
        self.assertEqual(self.manager.set_price_target(self.profile, 'profile:MAX', None), {})
        contents = self.manager.unit_content(self.profile)
        self.assertIn('mark_api.public_sacd', next(v for k, v in contents.items() if k.endswith('.service')))
        self.assertIn('OnUnitActiveSec=30min', next(v for k, v in contents.items() if k.endswith('.timer')))
        bad = dict(self.manager.load(self.profile), search_url='https://evil.example/')
        self.profile.write_text(json.dumps(bad))
        with self.assertRaises(ValueError):
            run_public(self.profile, fetcher=lambda _: self.fail('unexpected fetch'))

    def test_broad_query_never_claims_mixed_models_are_comparable(self):
        rows = [card(str(1234567 + i), title, price) for i, (title, price) in enumerate([
            ('Pioneer BDR-XD08EMB-S Blu-ray Laufwerk', '70 €'),
            ('LG BP55EB40 Blu-ray Brenner', '50 €'),
            ('ASUS BW-16D1HT Blu-ray Laufwerk', '180 €'),
            ('LG BH16NS55 Blu-ray Brenner', '160 €'),
            ('Verbatim Blu-ray Brenner', '150 €'),
            ('Plextor PX-B310U Blu-ray Laufwerk', '140 €'),
            ('Blu-ray Laufwerk defekt', '20 €'),
            ('Suche Blu-ray Laufwerk', '30 € VB'),
        ])]
        result = run_public(self.profile, fetcher=lambda _: page(*rows))
        self.assertEqual(result['reference_type'], 'public_query_asking_prices')
        self.assertEqual(result['known_candidate_count'], 6)
        self.assertEqual(result['candidate_events'], 0)
        self.assertEqual(result['new'], 0)
        self.assertEqual(result['hits'], 0)
        self.assertTrue(all(x['peer_median_eur'] is None and x['peer_count'] == 0
                            for x in result['known_candidates']))
        self.assertEqual(result['known_candidates'][0]['title'], 'LG BP55EB40 Blu-ray Brenner')
        self.assertIn('LG BP55EB40', (self.profile.parent / 'bericht.html').read_text())
        self.assertEqual(json.loads((self.profile.parent / 'bericht.json').read_text()), result)

    def test_initial_baseline_and_price_target_event_are_deduplicated(self):
        self.manager.set_price_target(self.profile, 'profile:MAX', '80')
        before = page(card('1234567', 'Pioneer Blu-ray Brenner', '100 €'),
                      card('1234568', 'LG Blu-ray Brenner', '60 €'))
        after = page(card('1234567', 'Pioneer Blu-ray Brenner', '75 €'),
                     card('1234568', 'LG Blu-ray Brenner', '60 €'))
        with patch('mark_api.bargain_radar.shutil.which', return_value='/mock/notify-send'), \
             patch('mark_api.bargain_radar.subprocess.run') as notifier:
            baseline = run_public(self.profile, fetcher=lambda _: before)
            self.assertEqual(baseline['candidate_events'], 0)
            notifier.assert_not_called()
            result = run_public(self.profile, fetcher=lambda _: after)
            self.assertEqual((result['price_changes'], result['personal_price_hits'], result['hits']), (1, 1, 0))
            self.assertEqual(result['offers'][0]['previous_price_eur'], '100.00')
            notifier.assert_not_called()
            self.assertEqual(len(result['detail_pending']), 1)
            self.assertEqual(result['verified_detail_events'], 0)
            calls = []
            def detail_fetch(url):
                calls.append(url)
                return self.detail('Pioneer Blu-ray Brenner', '75 €')
            verified = run_public(self.profile, fetcher=detail_fetch)
            self.assertEqual(calls, [result['detail_pending'][0]['url']])
            self.assertEqual(verified['detail_checked']['status'], 'available')
            self.assertEqual(verified['verified_detail_events'], 1)
            self.assertEqual(verified['detail_pending'], [])
            notifier.assert_called_once()
            again = run_public(self.profile, fetcher=lambda _: after)
            self.assertEqual(again['candidate_events'], 0)
            notifier.assert_called_once()

    def test_exact_model_reuses_existing_peer_comparison(self):
        profile = self.manager.create_public('LG BP55EB40', exact_model=True)
        listings = [card(str(1234567+i), 'LG BP55EB40 Blu-ray Brenner', f'{price} €')
                    for i, price in enumerate([20, 100, 110, 120, 130])]
        listings += [card('1234572', 'LG BP50NB40 Blu-ray Brenner', '10 €')]
        result = run_public(profile, fetcher=lambda _: page(*listings))
        self.assertEqual(result['reference_type'], 'public_model_asking_prices')
        self.assertEqual(result['known_candidate_count'], 5)
        cheap = result['known_candidates'][0]
        self.assertEqual(cheap['peer_count'], 4)
        self.assertEqual(cheap['peer_median_eur'], '115.00')
        self.assertEqual(cheap['classification'], 'auffällig günstig')
        self.assertEqual(result['candidate_events'], 0)

    def test_all_product_profiles_share_cooldown_even_after_failure(self):
        second = self.manager.create_public('LG BP55EB40')
        before = page(card('1234567', 'LG BP55EB40 Blu-ray Brenner', '65 €'))
        with patch('mark_api.public_sacd._attempt_time', side_effect=[1800000000, 1800000001, 1800001801, 1800001802]):
            run_public(self.profile, fetcher=lambda _: before)
            with self.assertRaises(PublicFetchDeferred):
                run_public(second, fetcher=lambda _: self.fail('extra request'))
            with self.assertRaisesRegex(DealInputError, 'HTTP 403'):
                run_public(second, fetcher=lambda _: (_ for _ in ()).throw(DealInputError('HTTP 403')))
            with self.assertRaises(PublicFetchDeferred):
                run_public(self.profile, fetcher=lambda _: self.fail('extra request'))
        self.assertFalse((second.parent / 'bericht.json').exists())

    def test_concurrent_product_timers_defer_without_a_request(self):
        from mark_api.public_sacd import _single_public_run
        other = self.manager.create_public('LG BP55EB40')
        with _single_public_run(self.profile, product=True):
            with self.assertRaises(PublicFetchDeferred):
                run_public(other, fetcher=lambda _: self.fail('overlapping request'))

    def test_invalid_page_preserves_last_good_report_and_no_snapshot_replay(self):
        run_public(self.profile, fetcher=lambda _: page(card('1234567', 'LG BP55EB40 Blu-ray Brenner', '65 €')))
        before = {name: (self.profile.parent / name).read_bytes()
                  for name in ('angebote.json', 'bericht.json', 'bericht.html', 'history.sqlite')}
        with self.assertRaises(DealInputError):
            run_public(self.profile, fetcher=lambda _: '<html>Bitte anmelden</html>')
        with self.assertRaises(DealInputError):
            radar_run(self.profile)
        self.assertEqual(before, {name: (self.profile.parent / name).read_bytes()
                                  for name in before})
        with self.assertRaises(DealInputError):
            fetch_html('https://evil.example/', product_query='Blu-ray')
        with self.assertRaises(DealInputError):
            parse_search_html(page(card('1234567')), review_missing_color=True, product_query='Blu-ray')


    @staticmethod
    def empty_page(content=None, *, query="lg bp55eb40"):
        # Reduced fixture of the actual 2026-12-09 LG response. The two
        # independently scoped markers and zero-card condition were observed
        # in task 02a06affb36a49c1b29adf8d; no personal or seller data.
        if content is None:
            content = ("<p>Es wurden leider keine Ergebnisse für "
                       "<strong>" + query + "</strong> gefunden.</p>")
        return ('<html><body id="srchrslt"><div><h1>'
                '<span id="srp-breadcrumb-summary">Es wurden keine Ergebnisse für „'
                + query + '“ in Deutschland gefunden,</span></h1></div>'
                '<main id="srchrslt-content"><div id="srchrslt-results">'
                '<section id="saved-search-empty-result"><div>' + content +
                '</div></section></div></main></body></html>')

    def test_explicit_empty_product_page_is_successful_and_not_a_false_market_event(self):
        profile = self.manager.create_public('LG BP55EB40', exact_model=True)
        self.manager.set_price_target(profile, 'profile:MAX', '80')
        empty = self.empty_page()
        with patch('mark_api.bargain_radar.shutil.which', return_value='/mock/notify-send'), \
             patch('mark_api.bargain_radar.subprocess.run') as notifier:
            baseline = run_public(profile, fetcher=lambda _: empty)
            self.assertTrue(baseline['public_search']['explicit_empty_result'])
            self.assertEqual((baseline['known_candidate_count'], baseline['candidate_events']), (0, 0))
            self.assertEqual(json.loads((profile.parent / 'angebote.json').read_text()), [])
            self.assertIn('meldet ausdrücklich keine Ergebnisse', (profile.parent / 'bericht.html').read_text())
            notifier.assert_not_called()
            listing = page(card('1234567', 'LG BP55EB40 Blu-ray Brenner', '70 €'))
            arrived = run_public(profile, fetcher=lambda _: listing)
            self.assertEqual((arrived['new'], arrived['personal_price_hits']), (1, 1))
            notifier.assert_not_called()
            verified = run_public(profile, fetcher=lambda _: self.detail('LG BP55EB40 Blu-ray Brenner', '70 €'))
            self.assertEqual(verified['verified_detail_events'], 1)
            notifier.assert_called_once()
            empty_again = run_public(profile, fetcher=lambda _: empty)
            self.assertEqual(empty_again['known_candidates'], [])
            self.assertEqual(empty_again['candidate_events'], 0)
            reappeared = run_public(profile, fetcher=lambda _: listing)
            self.assertEqual(reappeared['known_candidate_count'], 1)
            self.assertEqual(reappeared['candidate_events'], 0)
            notifier.assert_called_once()

    def test_detail_status_fails_closed(self):
        event = {'title': 'ASUS BC-12D2HT', 'price_eur': '70.00'}
        active = self.detail(event['title'], '70 €')
        self.assertEqual(parse_detail(active, event), 'available')
        self.assertEqual(parse_detail(self.detail(event['title'], '70 €', 'reserved'), event), 'reserved')
        self.assertEqual(parse_detail(self.detail(event['title'], '70 €', 'deleted'), event), 'deleted')
        self.assertEqual(parse_detail(None, event), 'unavailable')
        self.assertEqual(parse_detail(self.detail(event['title'], '90 €'), event), 'changed')
        self.assertEqual(parse_detail(self.detail('anderes Modell', '70 €'), event), 'changed')
        for invalid in (
            '<html>Anzeige gelöscht</html>',
            '<h1 id="viewad-title">ASUS BC-12D2HT</h1><h2 id="viewad-price">70 €</h2>',
            active.replace('is-hidden', 'hidden'),
            active.replace('<h1 ', '<h1 hidden '),
            active.replace('</h1>', ''),
            active.replace('70 €', '70 € VB'),
            active.replace('Gelöscht', 'Reserviert'),
        ):
            with self.subTest(page=invalid):
                self.assertEqual(parse_detail(invalid, event), 'unknown')
        with self.assertRaises(DealInputError):
            fetch_detail('https://evil.example/s-anzeige/a/1234567')

    def test_reserved_detail_never_notifies_and_preserves_search_snapshot(self):
        self.manager.set_price_target(self.profile, 'profile:MAX', '80')
        empty = self.empty_page(query='blu ray laufwerk')
        with patch('mark_api.bargain_radar.shutil.which', return_value='/mock/notify-send'), \
             patch('mark_api.bargain_radar.subprocess.run') as notifier:
            run_public(self.profile, fetcher=lambda _: empty)
            listing = page(card('1234567', 'ASUS BC-12D2HT', '70 €'))
            arrived = run_public(self.profile, fetcher=lambda _: listing)
            self.assertEqual(len(arrived['detail_pending']), 1)
            snapshot = (self.profile.parent / 'angebote.json').read_bytes()
            notifier.assert_not_called()
            checked = run_public(self.profile, fetcher=lambda _: self.detail('ASUS BC-12D2HT', '70 €', 'reserved'))
            self.assertEqual(checked['detail_checked']['status'], 'reserved')
            self.assertEqual(checked['verified_detail_events'], 0)
            self.assertEqual(checked['known_candidates'], [])
            self.assertEqual(checked['detail_pending'], [])
            self.assertEqual(snapshot, (self.profile.parent / 'angebote.json').read_bytes())
            notifier.assert_not_called()

    def test_detail_http_failure_is_unknown_not_unavailable_and_not_retried(self):
        empty = self.empty_page(query='blu ray laufwerk')
        with patch('mark_api.bargain_radar.shutil.which', return_value='/mock/notify-send'), \
             patch('mark_api.bargain_radar.subprocess.run') as notifier:
            run_public(self.profile, fetcher=lambda _: empty)
            listing = page(card('1234567', 'ASUS BC-12D2HT', '70 €'))
            run_public(self.profile, fetcher=lambda _: listing)
            snapshot = (self.profile.parent / 'angebote.json').read_bytes()
            with self.assertRaisesRegex(DealInputError, 'HTTP 403'):
                run_public(self.profile, fetcher=lambda _: (_ for _ in ()).throw(DealInputError('HTTP 403')))
            checked = json.loads((self.profile.parent / 'bericht.json').read_text())
            self.assertEqual(checked['detail_checked']['status'], 'unknown')
            self.assertEqual(checked['detail_pending'], [])
            self.assertEqual(snapshot, (self.profile.parent / 'angebote.json').read_bytes())
            again = run_public(self.profile, fetcher=lambda _: listing)
            self.assertEqual(again['candidate_events'], 0)
            notifier.assert_not_called()

    def test_empty_list_requires_explicit_scoped_notice(self):
        rows, stats = parse_search_html(
            self.empty_page('<p>Es wurden leider keine Ergebnisse für '
                            '<strong>lg bp55eb40</strong> gefunden.</p>'
                            '<ul id="srchrslt-adtable"></ul>'),
            product_query='LG BP55EB40')
        self.assertEqual(rows, [])
        self.assertTrue(stats['explicit_empty_result'])
        invalid = [
            '<html>Es wurden leider keine Ergebnisse gefunden.</html>',
            self.empty_page('<script>Es wurden leider keine Ergebnisse gefunden.</script>'),
            self.empty_page('<template>Es wurden leider keine Ergebnisse gefunden.</template>'),
            self.empty_page('<div hidden>Es wurden leider keine Ergebnisse gefunden.</div>'),
            self.empty_page('<p style="display: none">Es wurden leider keine Ergebnisse gefunden.</p>'),
            self.empty_page('<span aria-hidden="true">Es wurden leider keine Ergebnisse gefunden.</span>'),
            self.empty_page('<article>Es wurden leider keine Ergebnisse gefunden.</article>'),
            self.empty_page('<div title="Es wurden leider keine Ergebnisse gefunden."></div>'),
            self.empty_page('<p>Bitte anmelden</p>'),
            self.empty_page('<ul id="srchrslt-adtable"></ul>'),
            self.empty_page().replace('</main>', ''),
            self.empty_page(query="lg bp50nb40"),
            self.empty_page().replace('id="saved-search-empty-result"', 'id="other"'),
            self.empty_page().replace('id="srp-breadcrumb-summary"', 'id="other"'),
            self.empty_page().replace('<h1>', '<h2>').replace('</h1>', '</h2>'),
            self.empty_page().replace('<section id=', '<section hidden id='),
            self.empty_page().replace('<span id=', '<span hidden id='),
            self.empty_page('<script>Es wurden leider keine Ergebnisse für lg bp55eb40 gefunden.</script>'),
            self.empty_page('<div hidden>Es wurden leider keine Ergebnisse für lg bp55eb40 gefunden.</div>'),
            self.empty_page().replace('</body>', card('1234567', 'LG BP55EB40', '70 €') + '</body>'),

            self.empty_page('<p>Es wurden leider keine Ergebnisse für lg bp55eb40 gefunden.</p>' +
                            card('1234567', 'LG BP55EB40', '70 €')),
        ]
        for body in invalid:
            with self.subTest(body=body):
                with self.assertRaises(DealInputError):
                    parse_search_html(body, product_query='LG BP55EB40')
        # Provider search normalization may split hyphens, but order and
        # actual query identity must remain bound.
        rows, stats = parse_search_html(self.empty_page(query="pioneer bdr xd08emb s"),
                                        product_query="Pioneer BDR-XD08EMB-S")
        self.assertEqual(rows, [])
        self.assertTrue(stats["explicit_empty_result"])
        # The preexisting SACD semantics are unchanged.
        with self.assertRaises(DealInputError):
            parse_search_html(self.empty_page(), review_missing_color=True)

    def test_invalid_empty_lookalike_does_not_replace_good_history(self):
        profile = self.manager.create_public('LG BP55EB40', exact_model=True)
        run_public(profile, fetcher=lambda _: page(card('1234567', 'LG BP55EB40', '70 €')))
        filenames = ('angebote.json', 'bericht.json', 'bericht.html', 'history.sqlite')
        before = {name: (profile.parent / name).read_bytes() for name in filenames}
        with self.assertRaises(DealInputError):
            run_public(profile, fetcher=lambda _: self.empty_page(
                '<script>Es wurden leider keine Ergebnisse gefunden.</script>'))
        self.assertEqual(before, {name: (profile.parent / name).read_bytes() for name in filenames})

    def test_gui_creates_profile_without_activating_on_cancel(self):
        from kleinanzeiger.linux_center import Center
        center = Center('/usr/bin/kdialog', db=self.profile.parent / 'not-a-db')
        with patch('mark_api.radar_watch.RadarWatch', return_value=self.manager), \
             patch.object(center, 'text'), \
             patch.object(center, 'dialog', side_effect=['LG BP55EB40', '80', None]), \
             patch.object(self.manager, 'watch') as watch:
            center.radar_monitoring('public-model')
        profile = self.manager.create_public('LG BP55EB40', exact_model=True)
        self.assertEqual(self.manager.price_targets(profile), {'profile:MAX': '80.00'})
        watch.assert_not_called()


if __name__ == '__main__':
    unittest.main()
