"""生成演示数据：data/samples/sales_2024.xlsx

刻意包含多工作表、缺失值、退货负数、单月促销异常——
用来验证智能体是否真的会"先看结构、再算、再解释口径"，而不是直接编数字。
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd

REGIONS = ["华东", "华南", "华北", "西南"]
PRODUCTS = {"标准版": 199.0, "专业版": 599.0, "企业版": 1999.0}
CHANNELS = ["直销", "渠道", "线上"]


def build() -> tuple[pd.DataFrame, pd.DataFrame]:
    rng = np.random.default_rng(20240101)
    rows = []
    order_id = 10000
    for month in range(1, 13):
        seasonal = 1.0 + 0.35 * np.sin((month - 3) / 12 * 2 * np.pi)
        for region in REGIONS:
            region_factor = {"华东": 1.35, "华南": 1.1, "华北": 0.95, "西南": 0.7}[region]
            for product, price in PRODUCTS.items():
                base = {"标准版": 42, "专业版": 18, "企业版": 5}[product]
                for _ in range(2):
                    qty = int(max(1, rng.normal(base * seasonal * region_factor, base * 0.25)))
                    if month == 6 and region == "华东" and product == "专业版":
                        qty = int(qty * 3.2)  # 618 促销异常放量
                    order_id += 1
                    rows.append(
                        {
                            "订单号": f"SO{order_id}",
                            "日期": pd.Timestamp(year=2024, month=month, day=int(rng.integers(1, 28))),
                            "区域": region,
                            "产品线": product,
                            "渠道": CHANNELS[int(rng.integers(0, 3))],
                            "销量": qty,
                            "单价": price,
                        }
                    )

    frame = pd.DataFrame(rows)
    frame.loc[frame.sample(6, random_state=7).index, "渠道"] = np.nan  # 渠道缺失
    frame.loc[frame.sample(3, random_state=11).index, "销量"] = -2  # 退货
    # 销售额必须在改完销量之后再算，否则会出现"销量为负、销售额为正"的逻辑矛盾
    frame["销售额"] = frame["销量"] * frame["单价"]
    frame = frame.sort_values("日期").reset_index(drop=True)

    dim = pd.DataFrame(
        {
            "产品线": list(PRODUCTS),
            "标准单价": list(PRODUCTS.values()),
            "毛利区间": ["45%-52%", "55%-60%", "62%-68%"],
        }
    )
    return frame, dim


def main() -> None:
    target = Path(__file__).resolve().parents[1] / "data" / "samples" / "sales_2024.xlsx"
    target.parent.mkdir(parents=True, exist_ok=True)
    orders, dim = build()
    with pd.ExcelWriter(target, engine="openpyxl") as writer:
        orders.to_excel(writer, sheet_name="订单明细", index=False)
        dim.to_excel(writer, sheet_name="产品维度", index=False)
    print(f"written {target} rows={len(orders)}")


if __name__ == "__main__":
    main()
