"""
LOF套利雷达 - 数据采集模块 v7.1
升级与修复:
1. 使用 LSJZ API 获取申购状态（SGZT/SHZT字段），不再爬网页
2. 获取净值日期（FSRQ），区分iNAV和NAV
3. 获取申购限额信息
4. [v6.0] NAV/iNAV 采集改线程池并发；requests.get 直连避免 Session 线程安全问题
5. [v6.0] 折价套利赎回费默认 1.5%（T+1 赎回，持有<7天惩罚性费率）
6. [v6.0] 法定节假日休市判断；结果附带当日成交额 amount
7. [v7.0] 接入同花顺官方 Financial-API 双源架构（Hithink 主源 + 自动降级兜底）：
   - 场内实时价格快照优先走同花顺官方批量接口（100只/批，零反爬）
   - 修复东财降级路径 high/low 字段错位（f15=最高, f16=最低, f17=今开）
   - 叠加同花顺 QDII 精准元限额（quota）与共享额度类别（classify）
   - 对高溢价可操作候选标的读取同花顺真实费率（区分场外1折与场内标准费率，24h缓存）
8. [v7.1] 融合线上热修：
   - 扩展 LOF 名录发现为 `16/501/502` 前缀与 `LOF)` 名称并集
   - 行情降级升级为三级兜底：同花顺主源 → 东财 push2 多镜像重试 → 腾讯行情 qt.gtimg.cn
"""
import requests
import json
import re
import os
import time
import logging
import concurrent.futures
from datetime import datetime

from hithink_provider import HithinkProvider

logger = logging.getLogger(__name__)

# ============ A股法定节假日（休市日）============
# 按国务院公告每年更新；可用环境变量 A_SHARE_HOLIDAYS 覆盖（逗号分隔 YYYY-MM-DD）
_DEFAULT_HOLIDAYS_2026 = [
    '2026-01-01', '2026-01-02',                                  # 元旦
    '2026-02-16', '2026-02-17', '2026-02-18', '2026-02-19', '2026-02-20',  # 春节
    '2026-04-06',                                                # 清明节
    '2026-05-01', '2026-05-04', '2026-05-05',                    # 劳动节
    '2026-06-19',                                                # 端午节
    '2026-09-25',                                                # 中秋节
    '2026-10-01', '2026-10-02', '2026-10-05', '2026-10-06',
    '2026-10-07', '2026-10-08',                                  # 国庆节
]


def _load_holidays():
    """从环境变量 A_SHARE_HOLIDAYS 读取节假日，未配置时用内置当年预测值"""
    env = os.getenv('A_SHARE_HOLIDAYS', '')
    if env.strip():
        return {d.strip() for d in env.split(',') if d.strip()}
    return set(_DEFAULT_HOLIDAYS_2026)


HOLIDAYS = _load_holidays()

# 东方财富 push2 行情镜像列表（多镜像重试，规避单一 host 对服务器 IP 限流）
PUSH2_HOSTS = ('https://push2.eastmoney.com', 'https://1.push2.eastmoney.com')

# [v7.3] QDII / 商品 LOF 纯指数与单品基准映射（仅在 基准交易日期 > 官方净值日期 时触发隔夜校准，杜绝重复计算）
QDII_BENCHMARK_CODE_MAP = {
    '161130': ('usQQQ', '纳指QQQ'),
    '161125': ('usSPY', '标普SPY'),
    '161128': ('usXLK', '美科技XLK'),
    '161127': ('usXBI', '美生科XBI'),
    '161126': ('usXLV', '美医疗XLV'),
    '501225': ('usSOXX', '半导体SOXX'),
    '162411': ('usXOP', '标普油气XOP'),
    '501018': ('usUSO', '美原油USO'),
    '160723': ('usUSO', '美原油USO'),
    '161129': ('usUSO', '美原油USO'),
    '160416': ('usIXC', '全球油IXC'),
    '162719': ('usXLE', '美能源XLE'),
    '160719': ('usGLD', '黄金GLD'),
    '161116': ('usGLD', '黄金GLD'),
    '164824': ('usINDA', '印度INDA'),
    '164906': ('usKWEB', '中概KWEB'),
    '160644': ('usKWEB', '中概KWEB'),
    '160924': ('hkHSI', '恒生指数'),
    '160717': ('hkHSI', '恒生指数'),
    '501301': ('hkHSTECH', '恒生科技'),
}

QDII_BENCHMARK_KEYWORD_RULES = (
    ('纳斯达克100', ('usQQQ', '纳指QQQ')),
    ('纳指100', ('usQQQ', '纳指QQQ')),
    ('标普500', ('usSPY', '标普SPY')),
    ('标普信息科技', ('usXLK', '美科技XLK')),
    ('标普生物科技', ('usXBI', '美生科XBI')),
    ('标普医疗', ('usXLV', '美医疗XLV')),
    ('恒生科技', ('hkHSTECH', '恒生科技')),
    ('德国', ('usEWG', '德国EWG')),
    ('日经', ('usEWJ', '日本EWJ')),
)


def is_market_closed(now):
    """判断指定时刻是否休市（周末或法定节假日）"""
    return now.weekday() >= 5 or now.strftime('%Y-%m-%d') in HOLIDAYS


class DataFetcher:
    def __init__(self, hithink_provider=None):
        self.session = requests.Session()
        self.session.headers.update({
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
            'Referer': 'https://fund.eastmoney.com/',
        })
        self.hithink = hithink_provider if hithink_provider is not None else HithinkProvider()
        self._lof_cache = None
        self._lof_cache_time = None

    def get_all_lof_list(self):
        """获取全部LOF基金列表"""
        if self._lof_cache and (datetime.now() - self._lof_cache_time).seconds < 3600:
            return self._lof_cache
        try:
            resp = self.session.get('https://fund.eastmoney.com/js/fundcode_search.js', timeout=30)
            match = re.search(r'var\s+r\s*=\s*(\[.*\])\s*;', resp.text.strip(), re.DOTALL)
            if not match:
                return self._lof_cache or []
            all_funds = json.loads(match.group(1))
            lof_list = []
            for item in all_funds:
                name_raw = str(item[2])
                code = str(item[0])
                # 筛选条件：代码前缀匹配 OR 名称匹配（并集）
                # 1) 代码前缀：深市 LOF=16 开头，沪市 LOF=501/502 开头（不放宽为 5，51xxxx 是 ETF）
                # 2) 名称后缀 'LOF)' 覆盖 (LOF)/(QDII-LOF)/(FOF-LOF)
                name_upper = name_raw.upper()
                if not (code.startswith(('16', '501', '502')) or 'LOF)' in name_upper):
                    continue
                name = name_raw.replace('(LOF)', '').replace('(lof)', '').replace('(后端)', '')
                ftype = item[3] if len(item) > 3 else ''
                cat = self._classify(ftype, name)
                if cat:
                    lof_list.append({'code': code, 'name': name, 'type': cat})
            self._lof_cache = lof_list
            self._lof_cache_time = datetime.now()
            logger.info(f"LOF列表: {len(lof_list)} 只")
            return lof_list
        except Exception as e:
            logger.error(f"LOF列表失败: {e}")
            return self._lof_cache or []

    def _classify(self, ftype, name=''):
        """基金分类"""
        text = ftype + name
        if 'QDII' in text or '港股' in text or '美股' in text or '海外' in text:
            return 'QDII'
        if '商品' in text or '黄金' in text or '原油' in text or '白银' in text or '大宗' in text:
            return '商品'
        if '债券' in text or '货币' in text:
            return None
        if '混合' in text:
            return '混合'
        return '股票'

    def get_market_prices_batch(self, fund_codes):
        """批量获取场内实时价格（v7.0: 同花顺官方主源优先 + 东方财富 ulist.np 自动降级补缺）"""
        prices = {}

        # 主源：同花顺官方 fund/market/snapshot（100只/批，零反爬、字段语义准确）
        if self.hithink and self.hithink.enabled:
            ht_prices = self.hithink.get_market_prices_batch(fund_codes)
            if ht_prices:
                prices.update(ht_prices)
                logger.info(f"同花顺主源获取场内价格: {len(ht_prices)}/{len(fund_codes)} 只")

        # 兜底补缺：仅对交易所挂牌代码前缀（过滤场外 0xxxxx 子份额）回退东财多镜像 + 腾讯行情
        listed_codes = [
            c for c in fund_codes
            if str(c).strip().startswith(('15', '16', '18', '50', '51', '52', '56', '58'))
        ]
        missing_codes = [c for c in listed_codes if c not in prices]
        if missing_codes:
            em_prices = self._get_market_prices_eastmoney(missing_codes)
            prices.update(em_prices)
            if em_prices:
                logger.info(f"兜底补齐场内价格: {len(em_prices)}/{len(missing_codes)} 只")

        return prices

    @staticmethod
    def _safe_float(val, default=0.0):
        try:
            if val is None or val == '' or val == '-':
                return default
            return float(val)
        except (ValueError, TypeError):
            return default

    def _get_market_prices_eastmoney(self, fund_codes):
        """二/三级行情兜底：东财 push2 多镜像重试（已修 f15/f16/f17）→ 腾讯行情 qt.gtimg.cn"""
        prices = {}
        batch_size = 100
        for i in range(0, len(fund_codes), batch_size):
            batch = fund_codes[i:i + batch_size]
            secids = []
            for code in batch:
                m = '1' if code.startswith('5') else '0'
                secids.append(f'{m}.{code}')

            secids_str = ','.join(secids)
            batch_ok = False

            # 第二级：东财 push2 多镜像重试
            for host in PUSH2_HOSTS:
                for attempt in range(1, 3):
                    url = f'{host}/api/qt/ulist.np/get?fltt=2&fields=f2,f3,f4,f5,f6,f12,f14,f15,f16,f17&secids={secids_str}'
                    try:
                        resp = self.session.get(url, timeout=15)
                        data = resp.json()
                        if data.get('data') and data['data'].get('diff'):
                            for item in data['data']['diff']:
                                code = item.get('f12', '')
                                price_f = self._safe_float(item.get('f2'))
                                if code and price_f > 0:
                                    vol = int(self._safe_float(item.get('f5')))
                                    amt = self._safe_float(item.get('f6'))
                                    # v7.2: 过滤东财 push2 对场外/退市基金返回的无成交面值占位价 (price=1.0, vol=0, amt=0)
                                    if vol == 0 and amt == 0 and abs(price_f - 1.0) < 1e-6:
                                        continue
                                    # f2=最新价, f3=涨跌幅%, f4=涨跌额, f5=成交量, f6=成交额
                                    # f15=最高, f16=最低, f17=今开
                                    prices[code] = {
                                        'price': price_f,
                                        'change_pct': self._safe_float(item.get('f3')),
                                        'volume': vol,
                                        'amount': amt,
                                        'high': self._safe_float(item.get('f15')),
                                        'low': self._safe_float(item.get('f16')),
                                        'open': self._safe_float(item.get('f17')),
                                        'source': 'eastmoney',
                                    }
                            batch_ok = True
                            break
                        logger.warning(f"push2响应无数据(batch {i}, host {host}, 第{attempt}次)")
                    except Exception as e:
                        logger.warning(f"push2镜像请求失败(batch {i}, host {host}, 第{attempt}次): {e}")
                    if attempt == 1:
                        time.sleep(1)
                if batch_ok:
                    break

            # 第三级：腾讯行情兜底
            if not batch_ok:
                logger.warning(f"东财push2全部镜像失败(batch {i})，回退腾讯行情")
                fallback = self._fetch_prices_tencent(batch)
                if fallback:
                    prices.update(fallback)
                    logger.info(f"腾讯行情兜底成功(batch {i}, {len(fallback)}只)")
                else:
                    logger.error(f"腾讯行情兜底也失败(batch {i})，该批跳过，继续下一批")
            time.sleep(0.3)
        return prices

    def _fetch_prices_tencent(self, batch_codes):
        """腾讯行情兜底：qt.gtimg.cn 批量接口（保留线上热修）"""
        try:
            tencent_codes = []
            for code in batch_codes:
                prefix = 'sh' if code.startswith('5') else 'sz'
                tencent_codes.append(f'{prefix}{code}')
            url = f'https://qt.gtimg.cn/q={",".join(tencent_codes)}'
            resp = requests.get(url, headers={
                'User-Agent': 'Mozilla/5.0',
                'Referer': 'https://gu.qq.com/',
            }, timeout=10)
            text = resp.content.decode('gbk', errors='ignore')
            result = {}
            for line in text.split(';'):
                line = line.strip()
                m = re.match(r'v_(?:sh|sz)(\d{6})="(.*)"', line)
                if not m:
                    continue
                code = m.group(1)
                fields = m.group(2).split('~')
                if len(fields) < 38:
                    continue
                try:
                    price = float(fields[3])
                    if price <= 0:
                        continue
                    vol = int(float(fields[36] or 0))
                    amt = float(fields[37] or 0) * 10000
                    # v7.2: 过滤腾讯行情对场外基金/退市基金返回的无成交面值占位价 (price=1.0, vol=0, amt=0)
                    if vol == 0 and amt == 0 and abs(price - 1.0) < 1e-6:
                        continue
                    result[code] = {
                        'price': price,
                        'change_pct': float(fields[32] or 0),
                        'volume': vol,
                        'amount': amt,
                        'high': float(fields[33] or 0),
                        'low': float(fields[34] or 0),
                        'source': 'tencent',
                    }
                except (ValueError, IndexError) as e:
                    logger.debug(f"腾讯行情解析跳过 {code}: {e}")
            return result
        except Exception as e:
            logger.error(f"腾讯行情兜底请求失败: {e}")
            return {}

    def get_fund_nav_info(self, fund_code):
        """通过 LSJZ API 获取基金净值信息，包含申购状态和净值日期
        返回: dict with nav, nav_date, acc_nav, nav_change_pct, purchase_status, redemption_status, is_inav
        注意: 使用 requests.get 直连（headers 内联），不用 self.session —— 供线程池并发调用
        """
        try:
            url = f'https://api.fund.eastmoney.com/f10/lsjz?fundCode={fund_code}&pageIndex=1&pageSize=1'
            headers = {
                'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
                'Referer': 'https://fundf10.eastmoney.com/',
            }
            resp = requests.get(url, headers=headers, timeout=10)
            data = resp.json()
            if data.get('Data') and data['Data'].get('LSJZList'):
                item = data['Data']['LSJZList'][0]
                return {
                    'nav': float(item.get('DWJZ', 0) or 0),
                    'acc_nav': float(item.get('LJJZ', 0) or 0),
                    'nav_date': item.get('FSRQ', ''),  # 净值日期
                    'nav_change_pct': float(item.get('JZZZL', 0) or 0),  # 净值涨跌幅%
                    'purchase_status': item.get('SGZT', ''),  # 申购状态
                    'redemption_status': item.get('SHZT', ''),  # 赎回状态
                    'nav_type': item.get('NAVTYPE', ''),  # 净值类型
                    'is_inav': False,  # 这是历史净值，不是iNAV
                }
        except Exception as e:
            logger.debug(f"NAV API失败 {fund_code}: {e}")
        return None

    def get_inav(self, fund_code):
        """获取盘中实时估值 iNAV（仅交易时间有效）
        返回: dict with inav, inav_date, inav_time, is_inav=True
        注意: 使用 requests.get 直连（headers 内联），不用 self.session —— 供线程池并发调用
        """
        try:
            headers = {
                'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
            }
            resp = requests.get(f'http://fundgz.1234567.com.cn/js/{fund_code}.js', headers=headers, timeout=10)
            text = resp.text
            match = re.search(r'"gsz":"([\d.]+)"', text)
            if match:
                inav = float(match.group(1))
                # 解析估值时间
                gztime = ''
                time_match = re.search(r'"gztime":"([\d-: ]+)"', text)
                if time_match:
                    gztime = time_match.group(1)
                # 解析估值日期
                jzrq = ''
                jzrq_match = re.search(r'"jzrq":"([\d-]+)"', text)
                if jzrq_match:
                    jzrq = jzrq_match.group(1)
                return {
                    'nav': inav,
                    'nav_date': jzrq,
                    'inav_time': gztime,
                    'is_inav': True,
                }
        except:
            pass
        return None

    @staticmethod
    def _match_qdii_benchmark(code, name=''):
        """仅对纯指数/单品 QDII 匹配隔夜外盘基准 (bm_code, bm_label)，主动选股型不强行套基准"""
        if code in QDII_BENCHMARK_CODE_MAP:
            return QDII_BENCHMARK_CODE_MAP[code]
        for kw, pair in QDII_BENCHMARK_KEYWORD_RULES:
            if kw in (name or ''):
                return pair
        return None

    def _fetch_qdii_benchmarks(self):
        """单次批量拉取海外 ETF/港股基准最新收盘日与涨跌幅（用于 QDII 滞后净值隔夜校准）"""
        tickers = sorted(
            {v[0] for v in QDII_BENCHMARK_CODE_MAP.values()}
            | {v[0] for _, v in QDII_BENCHMARK_KEYWORD_RULES}
        )
        if not tickers:
            return {}
        try:
            url = f'https://qt.gtimg.cn/q={",".join(tickers)}'
            resp = requests.get(
                url,
                headers={'User-Agent': 'Mozilla/5.0', 'Referer': 'https://gu.qq.com/'},
                timeout=10,
            )
            text = resp.content.decode('gbk', errors='ignore')
            out = {}
            for line in text.split(';'):
                line = line.strip()
                m = re.match(r'v_([a-zA-Z0-9._-]+)="(.*)"', line)
                if not m:
                    continue
                ticker = m.group(1)
                fields = m.group(2).split('~')
                if len(fields) < 35:
                    continue
                chg_pct = self._safe_float(fields[32], default=None)
                raw_time = (fields[30] or '').strip()
                dm = re.search(r'(\d{4})[-/](\d{2})[-/](\d{2})', raw_time)
                if chg_pct is None or not dm:
                    continue
                bm_date = f'{dm.group(1)}-{dm.group(2)}-{dm.group(3)}'
                out[ticker] = {
                    'date': bm_date,
                    'chg_pct': chg_pct,
                    'price': self._safe_float(fields[3]),
                }
            return out
        except Exception as e:
            logger.warning(f"获取QDII海外基准失败（不影响主流程）: {e}")
            return {}

    def _reconcile_nav_with_hithink(self, priced_codes, nav_info_map):
        """[v7.3] 用同花顺官方 nav-snapshot 与东财 LSJZ 交叉校验；仅在数值不一致或东财缺失时查精确 nav_date 择新"""
        if not (self.hithink and self.hithink.enabled and priced_codes):
            for info in nav_info_map.values():
                info.setdefault('nav_source', 'eastmoney')
            return

        ht_snaps = self.hithink.get_nav_snapshot_batch(priced_codes)
        if not ht_snaps:
            for info in nav_info_map.values():
                info.setdefault('nav_source', 'eastmoney')
            return

        consistent_cnt = 0
        upgraded_cnt = 0
        fallback_cnt = 0
        need_date_check = []

        for code in priced_codes:
            em_info = nav_info_map.get(code)
            ht_snap = ht_snaps.get(code)
            if em_info and ht_snap:
                if abs(ht_snap['unit_nav'] - em_info['nav']) <= 1e-4:
                    em_info['nav_source'] = 'hithink+em'
                    consistent_cnt += 1
                else:
                    need_date_check.append(code)
            elif em_info:
                em_info['nav_source'] = 'eastmoney'
            elif ht_snap:
                need_date_check.append(code)

        if need_date_check:
            workers = 5 if self.hithink.backend == 'rest' else 1
            with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
                fut_map = {ex.submit(self.hithink.get_latest_nav_with_date, c): c for c in need_date_check}
                for fut in concurrent.futures.as_completed(fut_map):
                    code = fut_map[fut]
                    try:
                        ht_dated = fut.result()
                    except Exception:
                        ht_dated = None
                    em_info = nav_info_map.get(code)
                    if not ht_dated or not ht_dated.get('nav_date'):
                        if em_info:
                            em_info['nav_source'] = 'eastmoney'
                        continue

                    if not em_info:
                        nav_info_map[code] = {
                            'nav': ht_dated['nav'],
                            'acc_nav': ht_dated['acc_nav'],
                            'nav_date': ht_dated['nav_date'],
                            'nav_change_pct': ht_dated['nav_change_pct'],
                            'purchase_status': '',
                            'redemption_status': '',
                            'nav_type': '',
                            'is_inav': False,
                            'nav_source': 'hithink',
                        }
                        fallback_cnt += 1
                    else:
                        em_date = em_info.get('nav_date') or ''
                        if ht_dated['nav_date'] >= em_date:
                            em_info['nav'] = ht_dated['nav']
                            em_info['nav_date'] = ht_dated['nav_date']
                            if ht_dated['nav_date'] > em_date:
                                em_info['nav_change_pct'] = ht_dated['nav_change_pct']
                                upgraded_cnt += 1
                            em_info['nav_source'] = 'hithink'
                        else:
                            em_info['nav_source'] = 'eastmoney'

        logger.info(
            f"同花顺官方净值交叉校验: 双源一致={consistent_cnt}, "
            f"同花顺抢先更新={upgraded_cnt}, 东财缺失补齐={fallback_cnt}, 待核对={len(need_date_check)}"
        )

    def fetch_all_data(self, fund_list=None):
        """采集全部基金数据
        交易时间: 优先用iNAV（盘中估值），否则用历史净值
        非交易时间: 使用最新历史净值
        """
        if not fund_list:
            fund_list = self.get_all_lof_list()
        if not fund_list:
            return []

        results = []
        start_time = time.time()

        # Step 1: 批量获取场内价格
        codes = [f['code'] for f in fund_list]
        logger.info(f"批量获取 {len(codes)} 只基金场内价格...")
        prices = self.get_market_prices_batch(codes)
        priced_codes = [c for c in codes if c in prices]
        logger.info(f"获取到 {len(prices)} 只场内价格（跳过 {len(codes) - len(priced_codes)} 只无场内报价代码）")

        # Step 2: 仅为有场内价格的活跃标的获取东财 LSJZ（净值+申赎状态）
        logger.info(f"获取 {len(priced_codes)} 只活跃标的净值和申购状态（并发）...")
        nav_info_map = {}
        with concurrent.futures.ThreadPoolExecutor(max_workers=10) as executor:
            future_to_code = {executor.submit(self.get_fund_nav_info, code): code for code in priced_codes}
            for i, future in enumerate(concurrent.futures.as_completed(future_to_code)):
                code = future_to_code[future]
                try:
                    info = future.result()
                    if info and info.get('nav', 0) > 0:
                        nav_info_map[code] = info
                except Exception as e:
                    logger.debug(f"NAV获取失败 {code}: {e}")
                if (i + 1) % 100 == 0:
                    logger.info(f"NAV进度: {i + 1}/{len(priced_codes)}")

        logger.info(f"东财 LSJZ 获取到 {len(nav_info_map)} 只NAV信息")

        # Step 2.5: [v7.3] 同花顺官方净值交叉校验 & 抢先更新（消除盘后东财延迟导致的旧净值假溢价）
        self._reconcile_nav_with_hithink(priced_codes, nav_info_map)

        # Step 3: 获取iNAV（盘中估值，仅在交易时间有效，且仅拉活跃场内标的）
        now = datetime.now()
        is_trading_time = (not is_market_closed(now) and
                           ((9, 30) <= (now.hour, now.minute) <= (11, 30) or
                            (13, 0) <= (now.hour, now.minute) <= (15, 0)))

        inav_map = {}
        if is_trading_time:
            logger.info("交易时间内，获取iNAV（并发）...")
            with concurrent.futures.ThreadPoolExecutor(max_workers=10) as executor:
                future_to_code = {executor.submit(self.get_inav, code): code for code in priced_codes}
                for i, future in enumerate(concurrent.futures.as_completed(future_to_code)):
                    code = future_to_code[future]
                    try:
                        inav = future.result()
                        if inav and inav.get('nav', 0) > 0:
                            inav_map[code] = inav
                    except Exception as e:
                        logger.debug(f"iNAV获取失败 {code}: {e}")
                    if (i + 1) % 100 == 0:
                        logger.info(f"iNAV进度: {i + 1}/{len(priced_codes)}")
            logger.info(f"获取到 {len(inav_map)} 只iNAV")

        # Step 3.5: 获取同花顺官方 QDII 精准限额与共享额度类别（半小时缓存，1 次调用）
        qdii_quota_map = {}
        if self.hithink and self.hithink.enabled:
            qdii_quota_map = self.hithink.get_qdii_quota_map()
            if qdii_quota_map:
                logger.info(f"同花顺 QDII 精准限额加载: {len(qdii_quota_map)} 只")

        # Step 3.6: [v7.3] 获取海外 ETF / 港股基准（严格日期门槛：仅 基准交易日 > 官方净值日 时估算）
        qdii_benchmarks = self._fetch_qdii_benchmarks()
        qdii_est_cnt = 0

        # Step 4: 合并数据
        for fund in fund_list:
            code = fund['code']
            price_info = prices.get(code)
            nav_info = nav_info_map.get(code)

            if not price_info or not nav_info:
                continue

            market_price = price_info['price']
            nav = nav_info['nav']
            nav_date = nav_info['nav_date']
            nav_source = nav_info.get('nav_source', 'eastmoney')

            # 确定使用 iNAV（A股盘中估值）还是 QDII 基准隔夜校准估算，或官方 NAV
            inav_info = inav_map.get(code)
            if inav_info:
                ref_nav = inav_info['nav']
                is_inav = True
                inav_time = inav_info.get('inav_time', '')
                display_date = nav_date + ' ' + inav_time if inav_time else nav_date
            else:
                ref_nav = nav
                is_inav = False
                inav_time = ''
                display_date = nav_date

                # [v7.3] 对纯指数/单品 QDII，若外盘基准已有晚于 nav_date 的新收盘日，则叠加隔夜涨跌幅估算参考净值
                if fund['type'] in ('QDII', '商品') and nav_date:
                    bm_match = self._match_qdii_benchmark(code, fund.get('name', ''))
                    if bm_match:
                        bm_ticker, bm_label = bm_match
                        bm = qdii_benchmarks.get(bm_ticker)
                        if bm and bm['date'] > nav_date:
                            ref_nav = round(nav * (1.0 + bm['chg_pct'] / 100.0), 4)
                            is_inav = True
                            inav_time = f"{bm_label}{bm['chg_pct']:+.2f}%({bm['date'][5:]})"
                            display_date = f"{nav_date} {inav_time}"
                            nav_source = f"{nav_source}+est"
                            qdii_est_cnt += 1

            if not ref_nav or ref_nav <= 0:
                continue

            # 计算溢价率/折价率
            premium_rate = round((market_price - ref_nav) / ref_nav * 100, 2)
            discount_rate = round((ref_nav - market_price) / ref_nav * 100, 2)

            # 解析申购状态（东财 LSJZ + 同花顺 QDII 精准限额叠加）
            sgzt = nav_info.get('purchase_status', '')
            shzt = nav_info.get('redemption_status', '')
            purchase_status, purchase_limit = self._parse_purchase_status(sgzt)
            redemption_status = self._parse_redemption_status(shzt)

            shared_quota_classes = []
            qinfo = qdii_quota_map.get(code)
            if qinfo:
                shared_quota_classes = qinfo.get('shared_quota_classes') or []
                if purchase_status != '暂停申购':
                    if qinfo.get('is_unlimited'):
                        purchase_status = '开放申购'
                        purchase_limit = 999999999
                    elif qinfo.get('quota_cny') is not None:
                        purchase_status = '限制大额'
                        purchase_limit = int(round(qinfo['quota_cny']))

            # 费率：默认保守值；对潜在可操作套利候选按24h缓存读取同花顺真实费率（暂停申购的纯溢价标的不消耗接口额度）
            purchase_fee = 0.0015 if fund['type'] == 'QDII' else 0.0012
            purchase_fee_standard = 0.015 if fund['type'] == 'QDII' else 0.012
            redemption_fee = 0.015
            need_real_fee = (
                (premium_rate >= 1.5 and purchase_status != '暂停申购')
                or (discount_rate >= 1.5 and redemption_status != '暂停赎回')
            )
            if self.hithink and self.hithink.enabled and need_real_fee:
                real_fees = self.hithink.get_fund_fees(code)
                if real_fees:
                    if real_fees.get('purchase_fee_discounted') is not None:
                        purchase_fee = real_fees['purchase_fee_discounted']
                    if real_fees.get('purchase_fee_standard') is not None:
                        purchase_fee_standard = real_fees['purchase_fee_standard']
                    if real_fees.get('redemption_fee_lt7d') is not None:
                        redemption_fee = real_fees['redemption_fee_lt7d']

            results.append({
                'code': code,
                'name': fund['name'],
                'type': fund['type'],
                'market_price': round(market_price, 4),
                'market_change_pct': round(price_info.get('change_pct', 0), 2),
                'price_source': price_info.get('source', 'eastmoney'),
                'nav_source': nav_source,
                'nav': round(nav, 4),          # 最新收盘净值
                'nav_date': nav_date,           # 净值日期
                'inav': round(ref_nav, 4),      # 参考净值（交易时间=iNAV，非交易时间=NAV）
                'is_inav': is_inav,             # 是否为盘中估值
                'inav_time': inav_time,         # 估值时间
                'premium_rate': premium_rate,
                'discount_rate': discount_rate,
                'purchase_status': purchase_status,
                'purchase_limit': purchase_limit,
                'shared_quota_classes': shared_quota_classes,
                'redemption_status': redemption_status,
                'purchase_fee': purchase_fee,
                'purchase_fee_standard': purchase_fee_standard,
                'redemption_fee': redemption_fee,  # 折价套利持有期<7天，适用惩罚性赎回费
                'amount': price_info.get('amount', 0),  # 当日成交额，0 表示无成交（可能停牌）
                'data_date': display_date,
                'nav_change_pct': round(nav_info.get('nav_change_pct', 0), 2),
                'update_time': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
            })

        elapsed = time.time() - start_time
        logger.info(f"采集完成: {len(results)}只 (QDII隔夜基准校准 {qdii_est_cnt} 只), 耗时{elapsed:.1f}秒")
        return results

    @staticmethod
    def _parse_purchase_status(sgzt):
        """解析申购状态
        返回: (status_text, limit_amount)
        """
        if not sgzt:
            return '未知', 0
        
        if '暂停' in sgzt or '封闭' in sgzt:
            return '暂停申购', 0
        if '限大额' in sgzt or '限制大额' in sgzt:
            # 尝试提取限额金额
            m = re.search(r'(\d+\.?\d*)\s*(万|元)', sgzt)
            if m:
                amount = float(m.group(1))
                unit = m.group(2)
                if unit == '万':
                    amount *= 10000
                return '限制大额', int(amount)
            # [v7.3] 东财只写“限制大额申购”不带具体金额时，绝不硬编码编造 10000；-2 表示“限额待查公告”
            return '限制大额', -2
        if '开放' in sgzt:
            return '开放申购', 999999999
        
        return sgzt, 0

    @staticmethod
    def _parse_redemption_status(shzt):
        """解析赎回状态"""
        if not shzt:
            return '未知'
        if '暂停' in shzt or '封闭' in shzt:
            return '暂停赎回'
        if '限大额' in shzt or '限制大额' in shzt:
            return '限制大额赎回'
        if '开放' in shzt:
            return '开放赎回'
        return shzt
