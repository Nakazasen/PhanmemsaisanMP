"""Bộ đọc dữ liệu mô phỏng công nghệ thông tin của MP2027 Manager.

Đọc các tệp mô phỏng ``.xls`` của năm tài chính, lấy tổng hợp và cả chi tiết
từng hệ thống để bộ xuất dựng lại công thức nghiệp vụ ``so_nguoi * don_gia``.
"""

from __future__ import annotations

import os
import sqlite3
from collections import defaultdict
from urllib.parse import quote

import pandas as pd

from src.utils.excel_helpers import extract_cc_code, safe_float
from src.utils.fiscal_periods import map_system_source_periods
from src.utils.source_manifest import resolve_manifest_files
from src.utils.text_and_hash import normalize_match_text as _normalize_text

MIN_VND_PER_USD = 10_000
MAX_VND_PER_USD = 100_000

BASE_DIR = os.path.dirname(os.path.dirname(os.path.dirname(__file__)))

COMPONENT_SHEETS = {
    "vpn": ("vpn",),
    "mail": ("メール",),
    "r3": ("r3",),
    "mes": ("mes",),
    "plm": ("plm",),
    "qlik_sense": ("qlik", "sense"),
    "vps": ("vps",),
    "ams": ("ams",),
    "copilot": ("copilot",),
}


def _metadata_parts(
    *,
    source_file: str | None = None,
    source_sheet: str | None = None,
    source_filter: str | None = None,
    audit_status: str | None = None,
    audit_diff_vnd: int | float | None = None,
) -> list[str]:
    metadata = {
        "source_file": source_file,
        "source_sheet": source_sheet,
        "source_filter": source_filter,
        "audit_status": audit_status,
        "audit_diff_vnd": audit_diff_vnd,
    }
    parts: list[str] = []
    for key, value in metadata.items():
        if value is None:
            continue
        parts.append(f"{key}={quote(str(value), safe=':-_.')}")
    return parts


def _join_description(*parts: object, metadata: list[str] | None = None) -> str:
    description_parts = [str(part) for part in parts if str(part) != ""]
    if metadata:
        description_parts.extend(metadata)
    return "|".join(description_parts)


def classify_it_summary_variance(detail_vnd: float, summary_vnd: float) -> tuple[str, int]:
    diff = int(round(float(detail_vnd or 0.0) - float(summary_vnd or 0.0)))
    if abs(diff) == 0:
        return "OK", diff
    if abs(diff) <= 5:
        return "WARN_ROUNDING", diff
    return "ERROR_REVIEW", diff


def _attach_summary_audit_metadata(
    records: list[dict[str, object]], detail_vnd_by_cc: dict[int, float]
) -> None:
    for record in records:
        description = str(record.get("description") or "")
        if not description.startswith("it_sim|system_usage_total"):
            continue

        cc_code = int(record["cc_code"])
        if cc_code not in detail_vnd_by_cc:
            continue

        status, diff = classify_it_summary_variance(detail_vnd_by_cc[cc_code], float(record.get("amount_vnd") or 0.0))
        record["description"] = _join_description(
            description,
            metadata=_metadata_parts(audit_status=status, audit_diff_vnd=diff),
        )


def _find_matching_sheet(sheet_names: list[str], tokens: tuple[str, ...]) -> str | None:
    normalized_pairs = [(name, _normalize_text(name)) for name in sheet_names]
    normalized_tokens = tuple(_normalize_text(token) for token in tokens)
    for name, normalized in normalized_pairs:
        if all(token in normalized for token in normalized_tokens):
            return name
    return None


def _find_header_row(df: pd.DataFrame, header_token: str) -> int | None:
    normalized_token = _normalize_text(header_token)
    for row_index in range(min(8, len(df))):
        for value in df.iloc[row_index].tolist():
            if normalized_token in _normalize_text(value):
                return row_index
    return None


def _find_header_index(df: pd.DataFrame, header_row: int, tokens: tuple[str, ...]) -> int | None:
    normalized_tokens = tuple(_normalize_text(token) for token in tokens)
    for col_index, value in enumerate(df.iloc[header_row].tolist()):
        normalized = _normalize_text(value)
        if all(token in normalized for token in normalized_tokens):
            return col_index
    return None


def _find_header_index_any(df: pd.DataFrame, header_row: int, token_groups: tuple[tuple[str, ...], ...]) -> int | None:
    for tokens in token_groups:
        found = _find_header_index(df, header_row, tokens)
        if found is not None:
            return found
    return None


def _parse_summary_sheet(
    df: pd.DataFrame,
    target_months: list[str],
    *,
    source_file: str | None = None,
    source_sheet: str | None = None,
) -> list[dict[str, object]]:
    records: list[dict[str, object]] = []
    if len(df) <= 2:
        return records

    header_row = _find_header_row(df, "原価センター")
    if header_row is None:
        header_row = _find_header_row(df, "cost center")
    if header_row is None:
        header_row = 1

    cc_col = _find_header_index_any(df, header_row, (("原価センター",), ("cost", "center")))
    account_code_col = _find_header_index_any(
        df,
        header_row,
        (
            ("勘定科目",),
            ("account", "code"),
            ("account",),
            ("ma", "tai", "khoan"),
        ),
    )
    total_vnd_col = _find_header_index_any(
        df,
        header_row,
        (
            ("課金金額", "vnd"),
            ("amount", "vnd"),
        ),
    )
    if cc_col is None or total_vnd_col is None:
        return records

    for row_index in range(header_row + 1, len(df)):
        cc_code = extract_cc_code(df.iloc[row_index, cc_col])
        if not cc_code:
            continue

        account_code = int(safe_float(df.iloc[row_index, account_code_col])) if account_code_col is not None else 0
        amount_vnd = safe_float(df.iloc[row_index, total_vnd_col])
        if amount_vnd <= 0:
            continue

        for month in target_months:
            records.append(
                {
                    "cc_code": cc_code,
                    "period": month,
                    "amount_vnd": amount_vnd,
                    "amount_usd": 0.0,
                    "account_code": account_code,
                    "source": "it_sim",
                    "description": _join_description(
                        "it_sim",
                        "system_usage_total",
                        metadata=_metadata_parts(
                            source_file=source_file,
                            source_sheet=source_sheet,
                            source_filter=f"cc:{cc_code}",
                        ),
                    ),
                }
            )
    return records


def _summary_account_code_by_cc(records: list[dict[str, object]]) -> dict[int, int]:
    accounts_by_cc: dict[int, set[int]] = defaultdict(set)
    for record in records:
        cc_code = int(record.get("cc_code") or 0)
        account_code = int(record.get("account_code") or 0)
        if cc_code > 0 and account_code > 0:
            accounts_by_cc[cc_code].add(account_code)

    return {
        cc_code: next(iter(account_codes))
        for cc_code, account_codes in accounts_by_cc.items()
        if len(account_codes) == 1
    }


def _sheet_usd_rate(df: pd.DataFrame, header_row: int, amount_vnd_col: int | None) -> float:
    """Return the VND/USD rate printed beside the table heading, or 0 when absent."""
    if amount_vnd_col is None:
        return 0.0
    for row_index in range(header_row + 1):
        for value in df.iloc[row_index, amount_vnd_col + 1:].tolist():
            number = safe_float(value)
            if MIN_VND_PER_USD <= number <= MAX_VND_PER_USD:
                return number
    return 0.0


def _split_total_by_price(
    price_counts: dict[float, float], total_usd: float
) -> list[dict[str, float]] | None:
    """Rebuild a merged total as ``count * price`` only when the listed prices add up to it."""
    listed_total = sum(price * count for price, count in price_counts.items())
    if not price_counts or abs(listed_total - total_usd) > 0.01:
        return None
    return [{"quantity": count, "unit_price_usd": price} for price, count in price_counts.items()]


def _parse_component_sheet(
    df: pd.DataFrame,
) -> tuple[dict[int, dict[str, float]], dict[int, list[dict[str, float]]]]:
    header_row = _find_header_row(df, "原価センター")
    if header_row is None:
        header_row = _find_header_row(df, "cost center")
    if header_row is None:
        return {}, {}

    cc_col = _find_header_index_any(df, header_row, (("原価センター",), ("cost", "center")))
    amount_usd_col = _find_header_index_any(
        df,
        header_row,
        (
            ("課金金額", "usd"),
            ("按分課金額", "usd"),
            ("amount", "usd"),
        ),
    )
    amount_vnd_col = _find_header_index_any(
        df,
        header_row,
        (
            ("課金金額", "vnd"),
            ("課金金額", "vnđ"),
            ("按分課金額", "vnd"),
            ("amount", "vnd"),
        ),
    )
    unit_price_usd_col = _find_header_index_any(
        df,
        header_row,
        (
            ("課金単価", "usd"),
            ("unit", "usd"),
        ),
    )
    usage_count_col = _find_header_index_any(
        df,
        header_row,
        (
            ("使用id数",),
            ("id数",),
            ("quantity",),
        ),
    )
    if cc_col is None:
        return {}, {}
    row_count_col = next(
        (index for index, value in enumerate(df.iloc[header_row].tolist()) if _normalize_text(value) == "数"),
        None,
    )
    sheet_rate = _sheet_usd_rate(df, header_row, amount_vnd_col)
    price_counts: dict[int, dict[float, float]] = defaultdict(lambda: defaultdict(float))

    aggregated: dict[int, dict[str, float]] = defaultdict(lambda: {"amount_usd": 0.0, "amount_vnd": 0.0})
    term_map: dict[int, list[dict[str, float]]] = defaultdict(list)

    for row_index in range(header_row + 1, len(df)):
        cc_code = extract_cc_code(df.iloc[row_index, cc_col])
        if not cc_code:
            continue

        amount_usd = safe_float(df.iloc[row_index, amount_usd_col]) if amount_usd_col is not None else 0.0
        amount_vnd = safe_float(df.iloc[row_index, amount_vnd_col]) if amount_vnd_col is not None else 0.0
        unit_price_usd = safe_float(df.iloc[row_index, unit_price_usd_col]) if unit_price_usd_col is not None else 0.0
        usage_count = safe_float(df.iloc[row_index, usage_count_col]) if usage_count_col is not None else 0.0

        if unit_price_usd > 0:
            # One row per user/licence; the total may be merged onto the first row only.
            row_count = safe_float(df.iloc[row_index, row_count_col]) if row_count_col is not None else 0.0
            price_counts[cc_code][unit_price_usd] += row_count or 1.0

        if unit_price_usd_col is None and amount_vnd > 0 and usage_count > 0 and sheet_rate > 0:
            # Copilot prints a yen price and a rounded USD total; VND carries the exact amount.
            amount_usd = amount_vnd / sheet_rate
            unit_price_usd = amount_usd / usage_count
        if unit_price_usd <= 0 and amount_usd > 0 and usage_count > 0:
            unit_price_usd = amount_usd / usage_count
        # Some sheets already contain total USD. Others only expose count + price.
        if amount_usd <= 0 and amount_vnd > 0 and unit_price_usd > 0 and usage_count > 0:
            amount_usd = usage_count * unit_price_usd
        # AMS has a USD price but no USD total and no count.
        if amount_usd <= 0 and amount_vnd > 0 and sheet_rate > 0:
            amount_usd = amount_vnd / sheet_rate

        if amount_usd <= 0 and amount_vnd <= 0:
            continue

        aggregated[cc_code]["amount_usd"] += amount_usd
        aggregated[cc_code]["amount_vnd"] += amount_vnd

        if unit_price_usd > 0 and amount_usd > 0:
            quantity = usage_count if usage_count > 0 else round(amount_usd / unit_price_usd, 6)
            if quantity > 0:
                term_map[cc_code].append(
                    {
                        "quantity": quantity,
                        "unit_price_usd": unit_price_usd,
                    }
                )

    for cc_code, terms in term_map.items():
        if all(float(term["quantity"]).is_integer() for term in terms):
            continue
        split_terms = _split_total_by_price(price_counts[cc_code], aggregated[cc_code]["amount_usd"])
        if split_terms:
            term_map[cc_code] = split_terms

    return aggregated, term_map


def parse_it_sim_file(path: str, target_months: list[str]) -> list[dict[str, object]]:
    """Parse a single IT Simulation .xls file."""
    records: list[dict[str, object]] = []
    detail_vnd_by_cc: dict[int, float] = defaultdict(float)
    try:
        excel_file = pd.ExcelFile(path, engine="xlrd")
    except Exception as exc:
        print(f"Cảnh báo: không mở được {os.path.basename(path)}: {exc}")
        return records

    try:
        summary_records: list[dict[str, object]] = []
        summary_sheet = _find_matching_sheet(excel_file.sheet_names, ("サマリー", "vnd"))
        if summary_sheet:
            summary_df = pd.read_excel(path, sheet_name=summary_sheet, header=None, engine="xlrd")
            summary_records = _parse_summary_sheet(
                summary_df,
                target_months,
                source_file=os.path.basename(path),
                source_sheet=summary_sheet,
            )
            records.extend(summary_records)

        account_code_by_cc = _summary_account_code_by_cc(summary_records)

        for component_key, tokens in COMPONENT_SHEETS.items():
            sheet_name = _find_matching_sheet(excel_file.sheet_names, tokens)
            if not sheet_name:
                continue

            component_df = pd.read_excel(path, sheet_name=sheet_name, header=None, engine="xlrd")
            aggregated, term_map = _parse_component_sheet(component_df)

            for cc_code, amounts in aggregated.items():
                detail_vnd_by_cc[cc_code] += float(amounts["amount_vnd"] or 0.0)
                for month in target_months:
                    records.append(
                        {
                            "cc_code": cc_code,
                            "period": month,
                            "amount_vnd": amounts["amount_vnd"],
                            "amount_usd": amounts["amount_usd"],
                            "account_code": account_code_by_cc.get(cc_code, 0),
                            "source": "it_sim",
                            "description": _join_description(
                                "it_sim",
                                "component",
                                component_key,
                                metadata=_metadata_parts(
                                    source_file=os.path.basename(path),
                                    source_sheet=sheet_name,
                                    source_filter=f"cc:{cc_code}",
                                ),
                            ),
                        }
                    )

            for cc_code, terms in term_map.items():
                for term in terms:
                    for month in target_months:
                        records.append(
                            {
                                "cc_code": cc_code,
                                "period": month,
                                "amount_vnd": 0.0,
                                "amount_usd": term["quantity"] * term["unit_price_usd"],
                                "account_code": account_code_by_cc.get(cc_code, 0),
                                "source": "it_sim",
                                "description": _join_description(
                                    "it_sim",
                                    "component_term",
                                    component_key,
                                    f"qty={term['quantity']}",
                                    f"unit_usd={term['unit_price_usd']}",
                                    metadata=_metadata_parts(
                                        source_file=os.path.basename(path),
                                        source_sheet=sheet_name,
                                        source_filter=f"cc:{cc_code}",
                                    ),
                                ),
                            }
                        )
    finally:
        excel_file.close()

    _attach_summary_audit_metadata(records, detail_vnd_by_cc)
    return records


def parse_it_simulation(
    conn: sqlite3.Connection,
    source_dir: str | None = None,
    source_paths: list[str] | tuple[str, ...] | None = None,
) -> dict[str, int]:
    """Parse only approved IT Simulation paths, or discover for legacy callers."""
    fy_row = conn.execute("SELECT value FROM sys_params WHERE key='fiscal_year'").fetchone()
    if not fy_row:
        raise ValueError("Thiếu năm tài chính trong dữ liệu lần chạy; không được tự mặc định FY2027.")
    fy_str = fy_row[0]
    fy_int = int(str(fy_str).replace("FY", ""))
    search_dir = source_dir or BASE_DIR
    manifest_files = (
        list(source_paths)
        if source_paths is not None
        else resolve_manifest_files(search_dir, "it_simulation")
    )
    assignments = map_system_source_periods(
        manifest_files,
        fy_int,
        require_complete=False,
        allow_single_full_fy=len(manifest_files) == 1,
    )
    files_to_parse = [
        (assignment.path, list(assignment.periods))
        for assignment in assignments
    ]

    cursor = conn.cursor()
    cursor.execute("DELETE FROM fact_input_data WHERE source = 'it_sim'")

    total = 0
    results: dict[str, int] = {}

    for path, months in files_to_parse:
        records = parse_it_sim_file(path, months)
        for record in records:
            cursor.execute(
                """
                INSERT INTO fact_input_data
                (source, period, amount_vnd, amount_usd, cc_code, account_code, scenario_id, description)
                VALUES ('it_sim', ?, ?, ?, ?, ?, 'base', ?)
                """,
                (
                    record["period"],
                    record["amount_vnd"],
                    record["amount_usd"],
                    record["cc_code"],
                    int(record.get("account_code") or 0),
                    record["description"],
                ),
            )
            total += 1
        results[os.path.basename(path)[:30]] = len(records)

    conn.commit()
    results["total"] = total
    print(f"Mô phỏng hệ thống: tổng {total} bản ghi.")
    return results
