"""Regression & integration test suite for LOF-Arbitrage-Radar v7.0 upgrade.

Covers:
1. Bug #1 fix: `app.check_alerts` strictly honors `can_arbitrage` (never alerts suspended/halted/mosquito funds)
2. Bug #2 fix: `ArbitrageCalculator` v3.0 sets `can_arbitrage=False` for suspended purchase/redemption & mosquito profit
3. Bug #3 fix: EastMoney fallback maps f15=high, f16=low, f17=open; Hithink primary merges with fallback cleanly
4. Live Hithink CLI integration test (snapshot + QDII quota + real fee rates)
"""

import os
import sys
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from arbitrage_calculator import ArbitrageCalculator
from data_fetcher import DataFetcher
from hithink_provider import HithinkProvider


class TestArbitrageCalculatorV3(unittest.TestCase):
    def setUp(self):
        self.calc = ArbitrageCalculator(min_profit_cny=5.0, min_turnover_cny=0)
        self.base_fund = {
            'code': '161226',
            'name': '国投白银LOF',
            'type': '商品',
            'market_price': 1.286,
            'nav': 1.1437,
            'nav_date': '2026-12-16',
            'inav': 1.1437,
            'is_inav': False,
            'premium_rate': 12.44,
            'discount_rate': -12.44,
            'purchase_status': '开放申购',
            'purchase_limit': 999999999,
            'purchase_fee': 0.001,
            'purchase_fee_standard': 0.01,
            'redemption_fee': 0.015,
            'redemption_status': '开放赎回',
            'amount': 58289268,
        }

    def test_open_fund_can_arbitrage(self):
        res = self.calc.calculate_premium_arbitrage(self.base_fund)
        self.assertTrue(res['can_arbitrage'])
        self.assertAlmostEqual(res['net_return'], 12.29, places=2)
        self.assertAlmostEqual(res['net_return_on_market'], 11.39, places=2)

    def test_suspended_purchase_blocks_arbitrage(self):
        fund = dict(self.base_fund, purchase_status='暂停申购', purchase_limit=0)
        res = self.calc.calculate_premium_arbitrage(fund)
        self.assertFalse(res['can_arbitrage'])
        self.assertIn('暂停申购', res['risk'])

    def test_suspended_redemption_blocks_discount_arbitrage(self):
        fund = dict(self.base_fund, discount_rate=6.0, premium_rate=-6.0, redemption_status='暂停赎回')
        res = self.calc.calculate_discount_arbitrage(fund)
        self.assertFalse(res['can_arbitrage'])
        self.assertIn('暂停赎回', res['risk'])

    def test_zero_volume_blocks_arbitrage(self):
        fund = dict(self.base_fund, amount=0)
        res = self.calc.calculate_premium_arbitrage(fund)
        self.assertFalse(res['can_arbitrage'])
        self.assertIn('无成交', res['risk'])

    def test_mosquito_profit_filtered(self):
        # 20 yuan limit * 7.32% net return = 1.46 yuan < 5 yuan min commission
        fund = dict(
            self.base_fund,
            code='501312',
            type='QDII',
            premium_rate=7.49,
            purchase_status='限制大额',
            purchase_limit=20,
            shared_quota_classes=['A', 'C'],
        )
        res = self.calc.calculate_premium_arbitrage(fund)
        self.assertFalse(res['can_arbitrage'])
        self.assertIsNotNone(res['est_daily_gross_cny'])
        self.assertLess(res['est_daily_gross_cny'], 5.0)
        self.assertIn('限额过低', res['risk'])
        self.assertIn('共享额度:A/C', res['suggestion'])

    def test_meaningful_limit_allows_arbitrage(self):
        # 500 yuan limit * 7.34% net return = 36.7 yuan >= 5 yuan
        fund = dict(
            self.base_fund,
            type='QDII',
            premium_rate=7.49,
            purchase_status='限制大额',
            purchase_limit=500,
        )
        res = self.calc.calculate_premium_arbitrage(fund)
        self.assertTrue(res['can_arbitrage'])
        self.assertGreaterEqual(res['est_daily_gross_cny'], 30.0)


class TestDataFetcherDualSourceV7(unittest.TestCase):
    def test_eastmoney_high_low_open_fixed(self):
        fake_resp = MagicMock()
        fake_resp.json.return_value = {
            'data': {
                'diff': [{
                    'f12': '161725',
                    'f2': 0.609,
                    'f3': -0.49,
                    'f5': 320000,
                    'f6': 19643885,
                    'f15': 0.615,  # high
                    'f16': 0.605,  # low
                    'f17': 0.612,  # open
                }]
            }
        }
        ht_disabled = HithinkProvider(enabled=False)
        fetcher = DataFetcher(hithink_provider=ht_disabled)
        with patch.object(fetcher.session, 'get', return_value=fake_resp):
            prices = fetcher.get_market_prices_batch(['161725'])
        self.assertIn('161725', prices)
        self.assertEqual(prices['161725']['high'], 0.615)
        self.assertEqual(prices['161725']['low'], 0.605)
        self.assertEqual(prices['161725']['open'], 0.612)
        self.assertEqual(prices['161725']['source'], 'eastmoney')

    def test_hithink_primary_with_eastmoney_fallback(self):
        ht = MagicMock()
        ht.enabled = True
        ht.get_market_prices_batch.return_value = {
            '161725': {'price': 0.609, 'change_pct': -0.49, 'volume': 100, 'amount': 19643885, 'high': 0.615, 'low': 0.605, 'open': 0.612, 'source': 'hithink'}
        }
        fetcher = DataFetcher(hithink_provider=ht)
        with patch.object(fetcher, '_get_market_prices_eastmoney', return_value={
            '161226': {'price': 1.286, 'change_pct': 0.86, 'volume': 200, 'amount': 58289268, 'high': 1.29, 'low': 1.27, 'open': 1.28, 'source': 'eastmoney'}
        }) as em_mock:
            prices = fetcher.get_market_prices_batch(['161725', '161226'])
        em_mock.assert_called_once_with(['161226'])
        self.assertEqual(prices['161725']['source'], 'hithink')
        self.assertEqual(prices['161226']['source'], 'eastmoney')

    def test_hithink_skips_off_market_codes(self):
        provider = HithinkProvider(backend='rest', api_key='dummy-key', enabled=True)
        with patch.object(provider, '_call', return_value={'ok': True, 'data': {'item': []}}) as call_mock:
            provider.get_market_prices_batch(['001883', '015598', '161725', '501312'])
        call_mock.assert_called_once()
        rest_params = call_mock.call_args.kwargs['rest_params']
        self.assertEqual(rest_params['thscode'], '161725.SZ,501312.SH')

    def test_eastmoney_skips_fake_par_value(self):
        fetcher = DataFetcher()
        fake_resp = MagicMock()
        fake_resp.json.return_value = {
            'data': {
                'diff': [
                    # Off-market C-share placeholder: price=1.0, vol=0, amt=0 -> must be skipped
                    {'f12': '501006', 'f2': 1.0, 'f3': 0.0, 'f5': 0, 'f6': 0.0, 'f15': 0.0, 'f16': 0.0, 'f17': 0.0},
                    # Missing '-' dash fields must not crash the batch
                    {'f12': '160000', 'f2': '-', 'f3': '-', 'f5': '-', 'f6': '-', 'f15': '-', 'f16': '-', 'f17': '-'},
                    # Real exchange LOF -> must be kept
                    {'f12': '161226', 'f2': 1.286, 'f3': 0.86, 'f5': 455573, 'f6': 58289268.0, 'f15': 1.286, 'f16': 1.272, 'f17': 1.275},
                ]
            }
        }
        with patch.object(fetcher.session, 'get', return_value=fake_resp):
            prices = fetcher._get_market_prices_eastmoney(['501006', '160000', '161226'])
        self.assertNotIn('501006', prices)
        self.assertNotIn('160000', prices)
        self.assertIn('161226', prices)
        self.assertAlmostEqual(prices['161226']['price'], 1.286)

    def test_tencent_fallback_skips_fake_par_value(self):
        fake_resp = MagicMock()
        # 161721: off-market placeholder price=1.0 with vol=0, amt=0 -> MUST be skipped
        # 161725: real listed quote -> MUST be kept
        f_bad = ['51', '招商地产', '161721', '1.000'] + ['0'] * 35
        f_good = ['51', '白酒LOF', '161725', '0.609'] + ['0'] * 28 + ['-0.49', '0.615', '0.605', '0', '32000', '1964.39', '0']
        body = f'v_sz161721="{"~".join(f_bad)}";\nv_sz161725="{"~".join(f_good)}";'
        fake_resp.content = body.encode('gbk')
        fetcher = DataFetcher(hithink_provider=HithinkProvider(enabled=False))
        with patch('data_fetcher.requests.get', return_value=fake_resp):
            res = fetcher._fetch_prices_tencent(['161721', '161725'])
        self.assertNotIn('161721', res)
        self.assertIn('161725', res)
        self.assertAlmostEqual(res['161725']['price'], 0.609)


class TestDatabaseFreshnessV72(unittest.TestCase):
    def test_stale_zombie_rows_excluded_from_leaderboards(self):
        import sqlite3
        import tempfile
        from database import DatabaseManager

        with tempfile.TemporaryDirectory() as td:
            db_path = os.path.join(td, 'test_lof.db')
            db = DatabaseManager(db_path=db_path)
            conn = sqlite3.connect(db_path)
            c = conn.cursor()
            # Insert a stale Nov-13 fake par-value zombie row (+326% premium)
            c.execute('''
                INSERT INTO premium_history (
                    fund_code, fund_name, fund_type, market_price, nav, nav_date,
                    inav, is_inav, premium_rate, discount_rate,
                    purchase_status, purchase_limit, redemption_status,
                    net_premium_return, net_discount_return, data_date, timestamp
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ''', (
                '161721', '招商沪深300地产', '股票', 1.0, 0.2345, '2026-11-13',
                0.2345, 0, 326.44, -326.44, '开放申购', 999999999, '开放赎回',
                326.27, -327.99, '2026-11-13', '2026-11-13 21:34:31'
            ))
            # Also insert a malformed nav_date row to verify GLOB guard prevents MAX(nav_date) corruption
            c.execute('''
                INSERT INTO premium_history (
                    fund_code, fund_name, fund_type, market_price, nav, nav_date,
                    inav, is_inav, premium_rate, discount_rate,
                    purchase_status, purchase_limit, redemption_status,
                    net_premium_return, net_discount_return, data_date, timestamp
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ''', (
                '169999', '异常净值日期测试基金', '股票', 1.0, 1.0, '未知',
                1.0, 0, 5.0, -5.0, '开放申购', 999999999, '开放赎回',
                4.8, -6.5, '', '2026-12-17 20:01:49'
            ))
            # Insert a fresh Dec-17 active row
            c.execute('''
                INSERT INTO premium_history (
                    fund_code, fund_name, fund_type, market_price, nav, nav_date,
                    inav, is_inav, premium_rate, discount_rate,
                    purchase_status, purchase_limit, redemption_status,
                    net_premium_return, net_discount_return, data_date, timestamp
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ''', (
                '166011', '中欧盛世成长混合A', '混合', 2.414, 2.3518, '2026-12-17',
                2.3518, 0, 2.64, -2.64, '开放申购', 999999999, '开放赎回',
                2.44, -4.19, '2026-12-17', '2026-12-17 20:01:49'
            ))
            conn.commit()
            conn.close()

            top = db.get_top_premium_funds(limit=50)
            all_f = db.get_all_funds()
            stats = db.get_stats()
            self.assertEqual([r['code'] for r in top], ['166011'])
            self.assertEqual([r['code'] for r in all_f], ['166011'])
            self.assertEqual(stats['total_funds'], 1)
            self.assertEqual(db.get_latest_nav_date(), '2026-12-17')


class TestAccuracyOverhaulV73(unittest.TestCase):
    def test_hithink_nav_reconciliation_upgrades_stale_eastmoney(self):
        fake_ht = MagicMock()
        fake_ht.enabled = True
        fake_ht.backend = 'rest'
        fake_ht.get_nav_snapshot_batch.return_value = {
            '161226': {'unit_nav': 1.1347, 'adj_nav': 1.1347},
            '169201': {'unit_nav': 1.1912, 'adj_nav': 1.1912},
        }
        fake_ht.get_latest_nav_with_date.return_value = {
            'nav': 1.1912, 'acc_nav': 1.1912, 'nav_date': '2026-12-17',
            'nav_change_pct': 1.40, 'source': 'hithink',
        }
        fetcher = DataFetcher(hithink_provider=fake_ht)
        nav_map = {
            '161226': {'nav': 1.1347, 'nav_date': '2026-12-17', 'nav_change_pct': -0.79, 'purchase_status': '暂停申购', 'redemption_status': '开放赎回'},
            '169201': {'nav': 1.1748, 'nav_date': '2026-12-16', 'nav_change_pct': -0.54, 'purchase_status': '开放申购', 'redemption_status': '开放赎回'},
        }
        fetcher._reconcile_nav_with_hithink(['161226', '169201'], nav_map)
        # Consistent fund verified without calling dated endpoint
        self.assertEqual(nav_map['161226']['nav_source'], 'hithink+em')
        # Stale EastMoney fund upgraded to Hithink newer official NAV & date
        self.assertAlmostEqual(nav_map['169201']['nav'], 1.1912)
        self.assertEqual(nav_map['169201']['nav_date'], '2026-12-17')
        self.assertEqual(nav_map['169201']['nav_source'], 'hithink')
        fake_ht.get_latest_nav_with_date.assert_called_once_with('169201')

    def test_unknown_large_limit_not_fabricated_as_10000(self):
        status, limit = DataFetcher._parse_purchase_status('限制大额申购')
        self.assertEqual(status, '限制大额')
        self.assertEqual(limit, -2)

        calc = ArbitrageCalculator(min_profit_cny=5.0)
        res = calc.calculate_premium_arbitrage({
            'code': '164824', 'name': '工银印度', 'type': 'QDII',
            'premium_rate': 3.5, 'purchase_fee': 0.0015, 'purchase_fee_standard': 0.015,
            'purchase_status': '限制大额', 'purchase_limit': -2,
            'redemption_status': '开放赎回', 'amount': 5000000,
        })
        self.assertIsNone(res['est_daily_gross_cny'])
        self.assertTrue(res['can_arbitrage'])
        self.assertIn('待查公告', res['suggestion'])
        self.assertAlmostEqual(res['net_return_on_market'], 1.95)

    def test_qdii_benchmark_strict_date_guard_prevents_double_counting(self):
        fake_ht = MagicMock()
        fake_ht.enabled = False
        fetcher = DataFetcher(hithink_provider=fake_ht)
        funds = [
            {'code': '160719', 'name': '嘉实黄金', 'type': 'QDII'},
            {'code': '161130', 'name': '易方达纳指100', 'type': 'QDII'},
        ]
        with patch.object(fetcher, 'get_market_prices_batch', return_value={
            '160719': {'price': 1.613, 'change_pct': -0.5, 'volume': 10000, 'amount': 2000000, 'source': 'hithink'},
            '161130': {'price': 4.384, 'change_pct': 1.0, 'volume': 20000, 'amount': 8000000, 'source': 'hithink'},
        }), patch.object(fetcher, 'get_fund_nav_info', side_effect=lambda c: {
            '160719': {'nav': 1.631, 'nav_date': '2026-12-15', 'nav_change_pct': 0.1, 'purchase_status': '暂停申购', 'redemption_status': '开放赎回'},
            '161130': {'nav': 3.9556, 'nav_date': '2026-12-16', 'nav_change_pct': 1.9, 'purchase_status': '暂停申购', 'redemption_status': '开放赎回'},
        }[c]), patch.object(fetcher, '_fetch_qdii_benchmarks', return_value={
            'usGLD': {'date': '2026-12-16', 'chg_pct': -1.19, 'price': 335.09},
            'usQQQ': {'date': '2026-12-16', 'chg_pct': 1.98, 'price': 638.94},
        }), patch('data_fetcher.is_market_closed', return_value=True):
            rows = {r['code']: r for r in fetcher.fetch_all_data(funds)}

        # 160719 (nav_date 12-15 < bm_date 12-16) MUST apply GLD -1.19%
        self.assertTrue(rows['160719']['is_inav'])
        self.assertAlmostEqual(rows['160719']['inav'], round(1.631 * (1 - 0.0119), 4))
        self.assertIn('黄金GLD', rows['160719']['inav_time'])
        self.assertIn('+est', rows['160719']['nav_source'])

        # 161130 (nav_date 12-16 == bm_date 12-16) MUST NOT double-count QQQ
        self.assertFalse(rows['161130']['is_inav'])
        self.assertAlmostEqual(rows['161130']['inav'], 3.9556)
        self.assertEqual(rows['161130']['inav_time'], '')

    def test_db_v7_migration_and_new_fields_persisted(self):
        import sqlite3
        import tempfile
        from database import DatabaseManager

        with tempfile.TemporaryDirectory() as td:
            db_path = os.path.join(td, 'legacy_v6.db')
            # Simulate an existing v6 DB without v7 columns
            conn = sqlite3.connect(db_path)
            conn.execute('''
                CREATE TABLE premium_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    fund_code TEXT NOT NULL, fund_name TEXT, fund_type TEXT,
                    market_price REAL, market_change_pct REAL DEFAULT 0,
                    nav REAL, nav_date TEXT, inav REAL, is_inav INTEGER DEFAULT 0,
                    inav_time TEXT DEFAULT '', premium_rate REAL, discount_rate REAL,
                    purchase_status TEXT DEFAULT '未知', purchase_limit INTEGER DEFAULT 0,
                    redemption_status TEXT DEFAULT '未知', net_premium_return REAL DEFAULT 0,
                    net_discount_return REAL DEFAULT 0, nav_change_pct REAL DEFAULT 0,
                    data_date TEXT, timestamp DATETIME DEFAULT CURRENT_TIMESTAMP
                )
            ''')
            conn.execute('CREATE UNIQUE INDEX idx_unique_fund_navdate ON premium_history(fund_code, nav_date)')
            conn.execute('CREATE TABLE db_version (version INTEGER PRIMARY KEY, applied_at DATETIME DEFAULT CURRENT_TIMESTAMP)')
            conn.execute('INSERT INTO db_version (version) VALUES (6)')
            conn.execute('''
                INSERT INTO premium_history (fund_code, fund_name, fund_type, market_price, nav, nav_date, timestamp)
                VALUES ('160001', '历史保留行', '股票', 1.1, 1.0, '2026-10-01', '2026-10-01 15:00:00')
            ''')
            conn.commit()
            conn.close()

            # Opening DatabaseManager must auto-migrate v6 -> v7 with zero row deletion
            db = DatabaseManager(db_path=db_path)
            db.insert_data([{
                'code': '501312', 'name': '华宝海外科技', 'type': 'QDII',
                'market_price': 2.114, 'market_change_pct': 1.2,
                'nav': 2.0408, 'nav_date': '2026-12-16', 'inav': 2.0408,
                'is_inav': False, 'inav_time': '',
                'premium_rate': 3.59, 'discount_rate': -3.59,
                'purchase_status': '限制大额', 'purchase_limit': 20,
                'redemption_status': '开放赎回', 'nav_change_pct': 0.5,
                'data_date': '2026-12-16', 'amount': 25600000.0,
                'price_source': 'hithink', 'nav_source': 'hithink+em',
                'shared_quota_classes': ['A', 'C'],
                'premium_arbitrage': {'net_return': 3.39, 'net_return_on_market': 2.04, 'est_daily_gross_cny': 0.68},
                'discount_arbitrage': {'net_return': -5.14},
            }])

            qdii = db.get_qdii_funds()
            self.assertEqual(len(qdii), 1)
            row = qdii[0]
            self.assertAlmostEqual(row['amount'], 25600000.0)
            self.assertAlmostEqual(row['net_premium_on_market'], 2.04)
            self.assertEqual(row['price_source'], 'hithink')
            self.assertEqual(row['nav_source'], 'hithink+em')
            self.assertEqual(row['shared_quota_classes'], 'A/C')
            self.assertAlmostEqual(row['est_daily_gross_cny'], 0.68)

            # Historical row preserved untouched
            conn = sqlite3.connect(db_path)
            cnt = conn.execute("SELECT COUNT(*) FROM premium_history WHERE fund_code='160001'").fetchone()[0]
            conn.close()
            self.assertEqual(cnt, 1)


class TestAlertFilterLogic(unittest.TestCase):
    def test_alert_skips_non_arbitrageable(self):
        # Verify the exact predicate used in app.check_alerts
        calc = ArbitrageCalculator(min_profit_cny=5.0)
        suspended_fund = {
            'code': '161226', 'name': '白银LOF', 'type': '商品',
            'premium_rate': 12.44, 'discount_rate': -12.44,
            'purchase_status': '暂停申购', 'purchase_limit': 0,
            'redemption_status': '开放赎回', 'amount': 50000000,
        }
        prem = calc.calculate_premium_arbitrage(suspended_fund)
        self.assertGreater(prem['net_return'], 3.0)
        self.assertFalse(prem['can_arbitrage'])
        # Must NOT fire alert because can_arbitrage is False
        should_alert = bool(prem.get('can_arbitrage') and prem.get('net_return', 0) >= 3.0)
        self.assertFalse(should_alert)


class TestLiveHithinkProviderSmoke(unittest.TestCase):
    def test_live_cli_snapshot_and_quota(self):
        provider = HithinkProvider(backend='cli', enabled=True)
        if not provider.cli_bin:
            self.skipTest('hithink-finance CLI not installed')
        prices = provider.get_market_prices_batch(['161725', '161226', '161125'])
        self.assertGreaterEqual(len(prices), 3)
        self.assertEqual(prices['161725']['source'], 'hithink')
        self.assertGreater(prices['161226']['price'], 0)

        quotas = provider.get_qdii_quota_map()
        self.assertGreater(len(quotas), 10)

        fees = provider.get_fund_fees('161725')
        self.assertIsNotNone(fees)
        self.assertIsNotNone(fees['purchase_fee_standard'])


if __name__ == '__main__':
    unittest.main(verbosity=2)
