"""fundamental.income_statement — A股利润表（累计口径），返回 DataFrame。

通过几组示例演示常用参数，可选参数的取值写在注释里；全部参数见 sample/API_PARAMETERS.md。
异步路径为 gangtise.async_.fundamental.income_statement(...)。
"""

from __future__ import annotations

import asyncio

from _utils import show_result

from gangtise_openapi import gangtise


async def main():
    # 示例 1 · 最简调用: 仅传必填证券代码, 返回全部历史报告期（按 endDate 升序）
    show_result(
        await gangtise.async_.fundamental.income_statement(
            security_code="000001.SZ"
        ),  # 单个证券代码
        __file__,
    )

    # 示例 2 · 时间窗 + 财年过滤
    show_result(
        await gangtise.async_.fundamental.income_statement(
            security_code="600519.SH",  # 单个证券代码, 如 000001.SZ/600519.SH
            start_date="2024-01-01",  # 起始日期 YYYY-MM-DD
            end_date="2026-05-28",  # 结束日期 YYYY-MM-DD
            fiscal_year=[2024, 2025],  # 财年过滤, 支持单值或列表; 与日期都给时按日期取
            period=["interim", "annual"],  # 报告期; 只留这几类报告, 不传则返回范围内各期
        ),
        __file__,
    )

    # 示例 3 · 指定报告期/字段 + 原始返回
    show_result(
        await gangtise.async_.fundamental.income_statement(
            security_code="000001.SZ",
            fiscal_year=2025,  # 财年; 单传返回该年各期
            period="annual",  # 报告期: q1/interim/q3/annual/latest, 支持单值或列表
            field=["totalOpRev", "netProfit"],  # 返回字段; 省略返回完整报表, 写错字段名报 100005
            raw=True,  # True=返回服务端原始 data, 不转 DataFrame
        ),
        __file__,
    )
    # 其余可选参数:
    #   report_type=<报告类型>   报表类型: consolidated 合并(默认) / consolidatedRestated 合并(调整) / standalone 母公司 / standaloneRestated 母公司(调整); 支持单值或列表


if __name__ == "__main__":
    asyncio.run(main())
