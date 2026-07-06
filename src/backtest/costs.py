"""A 股交易成本模型。默认值贴近 2024+ 现实,可按你的券商调整。

印花税分段:2023-08-28 起由 0.1% 降至 0.05%(仅卖出单边)。sell_cost 传入
trade_date 时按日期自动取档;不传日期则退回 stamp_rate(当前档,向后兼容)。
"""
from __future__ import annotations

from dataclasses import dataclass

import pandas as pd

# 印花税减半生效日(2023-08-28 起 0.1% → 0.05%)
STAMP_CUT_DATE = pd.Timestamp("2023-08-28")


@dataclass
class CostModel:
    commission_rate: float = 0.00025   # 佣金 万2.5(双边),按券商可低至万1.x
    min_commission: float = 5.0        # 单笔最低 5 元
    stamp_rate: float = 0.0005         # 印花税 0.05%(2023-08-28 起,仅卖出单边)
    stamp_rate_before: float = 0.001   # 印花税 0.1%(2023-08-28 之前)
    transfer_rate: float = 0.00001     # 过户费 万0.1(双边)
    slippage_bps: float = 5.0          # 滑点(单边,基点)。高换手策略对此极敏感

    def stamp_rate_at(self, trade_date=None) -> float:
        """按交易日期取印花税档;不传日期用当前档(stamp_rate)。"""
        if trade_date is not None and pd.Timestamp(trade_date) < STAMP_CUT_DATE:
            return self.stamp_rate_before
        return self.stamp_rate

    def buy_cost(self, amount: float) -> float:
        """买入费用(佣金 + 过户费)。amount 为成交金额(元)。"""
        return max(amount * self.commission_rate, self.min_commission) + amount * self.transfer_rate

    def sell_cost(self, amount: float, trade_date=None) -> float:
        """卖出费用(佣金 + 印花税 + 过户费)。trade_date 用于印花税分段(可选)。"""
        return (max(amount * self.commission_rate, self.min_commission)
                + amount * self.stamp_rate_at(trade_date) + amount * self.transfer_rate)

    def fill_price(self, price: float, side: str) -> float:
        """加滑点后的成交价。买入上滑、卖出下滑。"""
        s = self.slippage_bps / 1e4
        return price * (1 + s) if side == "buy" else price * (1 - s)
