"""比對：物件單價 vs 實價登錄參考價，算折扣。"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass
class Match:
    listing: object
    ref: object          # price_registry.RefPrice
    discount: float      # 0.32 = 比參考價便宜 32%
    unit_price: float = 0.0  # 實際拿去比的物件單價（扣車位口徑時 ≠ listing.unit_price）
    overall_score: int = 0   # 這次判斷的整體信心分數 0-100，見下方 evaluate()


def evaluate(listing, ref, threshold: float, unit_price: float | None = None):
    """折扣達標回 Match，否則 None。ref 為 None（查無參考價）時跳過。
    unit_price 可覆寫物件單價（例如已扣車位的口徑），預設用列表單價。

    overall_score：7 成看基準可信度（ref.confidence_score，同門牌/同房型/
    同樓層的成交比出來的比較可信），3 成看折扣超過門檻多少（margin_score：
    折扣剛好卡在門檻邊緣可能只是雜訊，超過門檻越多越像真的便宜）。跟
    ref.confidence_score 一樣純資訊用途，不影響是否通知。"""
    unit = unit_price if unit_price else listing.unit_price
    if ref is None or ref.unit <= 0 or unit <= 0:
        return None
    discount = 1 - (unit / ref.unit)
    if discount < threshold:
        return None
    margin_score = min(100, round(discount / threshold * 50)) if threshold > 0 else 50
    overall = round(0.7 * getattr(ref, "confidence_score", 50) + 0.3 * margin_score)
    return Match(listing=listing, ref=ref, discount=discount, unit_price=unit,
                overall_score=max(0, min(100, overall)))
