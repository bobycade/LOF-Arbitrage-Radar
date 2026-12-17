"""
LOF套利雷达 - 套利计算模块 v3.0
修复与升级:
1. 折价套利明确标注"赎回价未知"的风险
2. 净收益改名为更清晰的"扣除费用后预估收益"
3. 费率说明更详细
4. QDII基金额外风险提示
5. [v2.1] QDII 溢价套利等待期 T+3；QDII 折价追加资金占用提示；QDII 无实时估值提示
6. [v2.1] 当日无成交基金禁止套利并追加风险提示
7. [v3.0] 修复暂停申购 / 暂停赎回仍返回 can_arbitrage=True 的高危 Bug
8. [v3.0] 新增单户日毛利（元）与“蚊子肉”过滤（低于最低佣金门槛默认不触发可套利）
9. [v3.0] 支持场内标准费率净收益（net_return_on_market）与共享额度类别（拖拉机）提示
"""
import logging
import os

logger = logging.getLogger(__name__)


class ArbitrageCalculator:
    """LOF套利计算类"""

    # 交易佣金费率（默认万五）
    TRADING_COMMISSION = 0.0005

    def __init__(self, min_profit_cny=None, min_turnover_cny=None):
        self.min_profit_cny = (
            float(min_profit_cny)
            if min_profit_cny is not None
            else float(os.getenv('MIN_PROFIT_CNY', '5.0'))
        )
        self.min_turnover_cny = (
            float(min_turnover_cny)
            if min_turnover_cny is not None
            else float(os.getenv('MIN_ARBITRAGE_TURNOVER', '0'))
        )

    def calculate_premium_arbitrage(self, fund_data):
        """
        计算溢价套利收益
        操作: 场内卖出 → 申购基金份额 → T+2/3确认 → 场内卖出
        风险: 确认期间净值可能下跌
        """
        try:
            premium_rate = fund_data['premium_rate']
            purchase_fee = fund_data.get('purchase_fee', 0.0012)
            purchase_status = fund_data.get('purchase_status', '正常')
            purchase_limit = fund_data.get('purchase_limit', 0)
            fund_type = fund_data.get('type', '')
            is_qdii = fund_type == 'QDII'

            # 暂停申购时仍然计算理论收益，标注风险提示
            is_suspended = purchase_status in ('暂停申购', '暂停')

            # 扣费净收益 = 溢价率 - 申购费率 - 卖出佣金
            net_return = premium_rate - (purchase_fee * 100) - (self.TRADING_COMMISSION * 100)
            std_fee = fund_data.get('purchase_fee_standard')
            net_return_on_market = (
                round(premium_rate - (std_fee * 100) - (self.TRADING_COMMISSION * 100), 2)
                if std_fee is not None
                else None
            )
            # QDII 申购 T+2 确认、T+3 可卖；非 QDII 为 T+2
            waiting_days = 3 if is_qdii else 2

            # [v2.1] 当日无成交：可能停牌或流动性枯竭，禁止套利（net_return 照常计算展示）
            amount = fund_data.get('amount', 1)
            no_volume = amount == 0
            low_liquidity = (not no_volume) and self.min_turnover_cny > 0 and (amount < self.min_turnover_cny)

            # 暂停申购时用默认费率（通常1.5%）估算
            if is_suspended:
                net_return = premium_rate - 1.5 - (self.TRADING_COMMISSION * 100)

            # [v3.0] 单账户单日预估毛利（元）与“蚊子肉”过滤（purchase_limit == -2 表示限额未知待查公告，不误判为蚊子肉）
            is_limited = purchase_status in ('限制大额', '限额') and purchase_limit and 0 < purchase_limit < 999999999
            est_daily_gross_cny = (
                round(purchase_limit * (net_return / 100.0), 2)
                if (is_limited and net_return > 0)
                else None
            )
            mosquito_profit = (
                est_daily_gross_cny is not None
                and self.min_profit_cny > 0
                and est_daily_gross_cny < self.min_profit_cny
            )

            # 生成操作建议
            if is_suspended:
                suggestion = f'当前{purchase_status}，理论溢价{premium_rate:.2f}%，扣费后约{net_return:.2f}%'
                risk = '⚠️ 暂停申购无法操作，待开放申购后关注；开放后需评估确认期间净值下跌风险'
            elif net_return >= 3.0:
                suggestion = f'溢价{premium_rate:.2f}%，扣费后预估{net_return:.2f}%，T+{waiting_days}确认'
                risk = '注意确认期间净值下跌风险'
            elif net_return >= 1.5:
                suggestion = f'溢价{premium_rate:.2f}%，扣费后约{net_return:.2f}%，T+{waiting_days}确认'
                risk = '溢价有限，需评估确认期间风险'
            else:
                suggestion = f'溢价{premium_rate:.2f}%，扣费后{net_return:.2f}%，覆盖成本不足'
                risk = '空间不足'

            # 限额与共享额度（拖拉机）提示
            shared_classes = fund_data.get('shared_quota_classes') or []
            if purchase_status in ('限制大额', '限额'):
                if purchase_limit and purchase_limit > 0:
                    if purchase_limit >= 10000:
                        suggestion += f'，限额{purchase_limit / 10000:.2f}万/日'.replace('.00万', '万')
                    else:
                        suggestion += f'，限额{purchase_limit}元/日'
                    if est_daily_gross_cny is not None:
                        suggestion += f'（单户约{est_daily_gross_cny:.2f}元）'
                elif purchase_limit == -2:
                    suggestion += '，限额待查公告'
                else:
                    suggestion += '，有限额'
            if shared_classes:
                suggestion += f'，共享额度:{"/".join(shared_classes)}'

            # QDII额外提示
            if is_qdii:
                risk += '；QDII基金净值受隔夜外盘影响大'
                # QDII 无盘中实时估值，溢价率只能基于 T-1 净值估算
                if not fund_data.get('is_inav'):
                    risk += '；盘中溢价率基于T-1净值估算（QDII无实时估值）'

            # [v3.0] 严格可套利判定：必须同时满足 非暂停 + 有成交 + 非蚊子肉 + 流动性达标 + 净收益达标
            can_arbitrage = (
                (not is_suspended)
                and (not no_volume)
                and (not low_liquidity)
                and (not mosquito_profit)
                and (net_return >= 1.5)
            )
            if no_volume:
                risk = '⚠️ 当日无成交，可能停牌或流动性枯竭；' + risk
            elif low_liquidity:
                risk = f'⚠️ 成交额过低(<{self.min_turnover_cny / 10000:.1f}万)，流动性不足；' + risk
            if mosquito_profit:
                risk = f'⚠️ 限额过低(单户日毛利约{est_daily_gross_cny:.2f}元<最低佣金{self.min_profit_cny:.0f}元)；' + risk

            return {
                'can_arbitrage': can_arbitrage,
                'net_return': round(net_return, 2),
                'net_return_on_market': net_return_on_market,
                'est_daily_gross_cny': est_daily_gross_cny,
                'waiting_days': waiting_days,
                'suggestion': suggestion,
                'risk': risk
            }

        except Exception as e:
            logger.error(f"计算溢价套利失败: {e}")
            return {
                'can_arbitrage': False,
                'net_return': 0,
                'waiting_days': 0,
                'suggestion': '计算错误',
                'risk': '数据异常'
            }

    def calculate_discount_arbitrage(self, fund_data):
        """
        计算折价套利收益
        操作: 场内买入 → 赎回基金份额 → T+1/2确认 → 按赎回日净值结算
        重要风险: 赎回价格是赎回日的未知净值，非当前净值！
        """
        try:
            discount_rate = fund_data['discount_rate']
            redemption_fee = fund_data.get('redemption_fee', 0.005)
            fund_type = fund_data.get('type', '')
            redemption_status = fund_data.get('redemption_status', '未知')
            is_qdii = fund_type == 'QDII'

            # 暂停赎回时仍然计算理论收益，标注风险提示
            is_redemption_suspended = redemption_status == '暂停赎回'

            # 理论扣费净收益 = 折价率 - 买入佣金 - 赎回费
            # 注意: 这是基于当前净值的预估，实际赎回价未知！
            net_return = discount_rate - (self.TRADING_COMMISSION * 100) - (redemption_fee * 100)
            waiting_days = 3  # 场内买入T+1份额到账，赎回T+1确认

            # [v2.1] 当日无成交：可能停牌或流动性枯竭，禁止套利（net_return 照常计算展示）
            no_volume = fund_data.get('amount', 1) == 0

            # 生成操作建议（强调风险）
            if is_redemption_suspended:
                suggestion = f'当前{redemption_status}，理论折价{discount_rate:.2f}%，扣费后约{net_return:.2f}%'
                risk = '⚠️ 暂停赎回无法操作；且赎回价未知，实际收益取决于赎回日净值'
            elif net_return >= 3.0:
                suggestion = f'折价{discount_rate:.2f}%，理论扣费后{net_return:.2f}%'
                risk = '赎回价未知，实际收益取决于赎回日净值'
            elif net_return >= 1.5:
                suggestion = f'折价{discount_rate:.2f}%，理论扣费后约{net_return:.2f}%'
                risk = '赎回价不确定，存在净值波动风险'
            else:
                suggestion = f'折价{discount_rate:.2f}%，扣费后{net_return:.2f}%，覆盖成本不足'
                risk = '空间不足'

            # QDII额外提示
            if is_qdii:
                risk += '；QDII基金隔夜外盘波动可能导致赎回价偏离'
                risk += '；QDII赎回资金T+7以上到账，资金占用成本高'

            # [v3.0] 严格可套利判定：暂停赎回与当日无成交均禁止套利
            can_arbitrage = (not is_redemption_suspended) and (not no_volume) and (net_return >= 1.5)
            if no_volume:
                risk = '⚠️ 当日无成交，可能停牌或流动性枯竭；' + risk

            return {
                'can_arbitrage': can_arbitrage,
                'net_return': round(net_return, 2),
                'waiting_days': waiting_days,
                'suggestion': suggestion,
                'risk': risk
            }

        except Exception as e:
            logger.error(f"计算折价套利失败: {e}")
            return {
                'can_arbitrage': False,
                'net_return': 0,
                'waiting_days': 0,
                'suggestion': '计算错误',
                'risk': '数据异常'
            }

    def calculate_all(self, fund_data_list):
        """批量计算所有基金的套利数据"""
        results = []

        for fund in fund_data_list:
            premium_result = self.calculate_premium_arbitrage(fund)
            discount_result = self.calculate_discount_arbitrage(fund)

            fund['premium_arbitrage'] = premium_result
            fund['discount_arbitrage'] = discount_result

            results.append(fund)

        return results


if __name__ == '__main__':
    # 测试
    test_fund = {
        'code': '161725',
        'name': '招商中证白酒指数',
        'type': '股票',
        'market_price': 1.250,
        'nav': 1.200,
        'nav_date': '2026-04-02',
        'inav': 1.200,
        'is_inav': False,
        'premium_rate': 4.17,
        'discount_rate': -4.17,
        'purchase_status': '开放申购',
        'purchase_limit': 999999999,
        'purchase_fee': 0.0015,
        'redemption_fee': 0.015,  # v2.1: 与采集端默认一致（T+1赎回，持有<7天）
        'redemption_status': '开放赎回',
        'amount': 12345678,
    }

    calc = ArbitrageCalculator()
    premium = calc.calculate_premium_arbitrage(test_fund)
    discount = calc.calculate_discount_arbitrage(test_fund)

    print("溢价套利:", premium)
    print("折价套利:", discount)

    # v2.1 新增：当日无成交（停牌/流动性枯竭）用例 —— can_arbitrage 必须为 False 且 risk 含新提示
    test_halt = dict(test_fund, amount=0, premium_rate=-3.0, discount_rate=3.0,
                     market_price=1.164)
    print("无成交-溢价套利:", calc.calculate_premium_arbitrage(test_halt))
    print("无成交-折价套利:", calc.calculate_discount_arbitrage(test_halt))

    # v2.1 新增：QDII 用例 —— 等待期 T+3，risk 含资金占用与无实时估值提示
    test_qdii = dict(test_fund, code='160416', name='华安石油QDII', type='QDII',
                     is_inav=False)
    print("QDII-溢价套利:", calc.calculate_premium_arbitrage(test_qdii))
    print("QDII-折价套利:", calc.calculate_discount_arbitrage(test_qdii))
