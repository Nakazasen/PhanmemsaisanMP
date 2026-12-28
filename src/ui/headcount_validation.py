"""Checks for values typed into the headcount windows before they are saved."""

from __future__ import annotations

from src.services.i18n import t


def _headcount_save_error(period: str, field: str, raw_value: str, validation_rule: str, reason: str) -> dict:
    return {
        "period": period,
        "field": field,
        "raw_value": raw_value,
        "validation_rule": validation_rule,
        "reason": reason,
        "csv_row_written": False,
        "db_row_inserted": False,
    }


def _parse_blank_zero_save_int(period: str, field: str, raw_value: str, label: str) -> tuple[str | None, dict | None]:
    text = str(raw_value or "").strip()
    if text == "":
        return "0", None
    if not text.isdecimal():
        return None, _headcount_save_error(period, field, text, "INTEGER_GTE_0", t("hc_err_integer_gte_0", label=label.capitalize()))
    return str(int(text)), None


def _parse_optional_save_int(period: str, field: str, raw_value: str, label: str) -> tuple[str, dict | None]:
    text = str(raw_value or "").strip()
    if text == "":
        return "", None
    if not text.isdecimal():
        return "", _headcount_save_error(
            period,
            field,
            text,
            "INTEGER_GTE_0",
            t("hc_err_integer_gte_0", label=label.capitalize()),
        )
    return str(int(text)), None


def validate_headcount_save_period_rows(periods, month_values, label_by_period=None):
    """Validate GUI headcount inputs for an atomic full-series save."""
    label_by_period = label_by_period or {}
    periods = tuple(periods)
    baseline_period = periods[0] if periods else None
    rows = []
    errors = []
    for period in periods:
        values = month_values.get(period, {})
        label = label_by_period.get(period, period)
        row_error_count = len(errors)

        if period == baseline_period and not any(
            str(values.get(field, "") or "").strip()
            for field in ("expat", "staff", "worker")
        ):
            errors.append(
                _headcount_save_error(
                    period,
                    "baseline_t3",
                    "",
                    "REQUIRED",
                    t("hc_err_baseline_required"),
                )
            )
            continue

        expat, expat_error = _parse_blank_zero_save_int(
            period,
            "headcount_expat",
            values.get("expat", ""),
            t("hc_err_expat_at", label=str(label)),
        )
        staff, staff_error = _parse_blank_zero_save_int(
            period,
            "headcount_staff",
            values.get("staff", ""),
            t("hc_err_staff_at", label=str(label)),
        )
        worker, worker_error = _parse_blank_zero_save_int(
            period,
            "headcount_worker",
            values.get("worker", ""),
            t("hc_err_worker_at", label=str(label)),
        )
        if expat_error:
            errors.append(expat_error)
        if staff_error:
            errors.append(staff_error)
        if worker_error:
            errors.append(worker_error)

        male = ""
        female = ""
        if str(period).endswith("12"):
            male, male_error = _parse_optional_save_int(
                period,
                "headcount_male",
                values.get("male", ""),
                t("hc_err_male_at", label=str(label)),
            )
            female, female_error = _parse_optional_save_int(
                period,
                "headcount_female",
                values.get("female", ""),
                t("hc_err_female_at", label=str(label)),
            )
            if male_error:
                errors.append(male_error)
            if female_error:
                errors.append(female_error)

        if len(errors) != row_error_count:
            continue

        expat_int = int(expat or "0")
        staff_int = int(staff or "0")
        worker_int = int(worker or "0")
        male_int = int(male or "0")
        female_int = int(female or "0")
        if male_int + female_int > expat_int + staff_int + worker_int:
            errors.append(
                _headcount_save_error(
                    period,
                    "headcount_male/headcount_female",
                    f"{values.get('male', '')}/{values.get('female', '')}",
                    "SUM_LE_TOTAL",
                    t("hc_err_gender_sum_exceeded", label=label),
                )
            )
            continue

        rows.append(
            {
                "period": period,
                "headcount_staff": staff,
                "headcount_worker": worker,
                "headcount_male": male,
                "headcount_female": female,
                "description": str(values.get("description", "") or "").strip(),
            }
        )
    return rows, errors


def format_headcount_save_errors(errors) -> str:
    field_labels = {
        "baseline_t3": t("hc_field_baseline_t3"),
        "headcount_staff": t("hc_field_headcount_staff"),
        "headcount_worker": t("hc_field_headcount_worker"),
        "headcount_male": t("hc_field_headcount_male"),
        "headcount_female": t("hc_field_headcount_female"),
        "headcount_male/headcount_female": t("hc_field_gender_split"),
        "cc_code": t("hc_field_cc_code"),
        "bus_expat_count": t("hc_field_bus_expat"),
        "bus_vietnamese_count": t("hc_field_bus_vn"),
    }
    rule_labels = {
        "REQUIRED": t("hc_rule_required"),
        "INTEGER_GTE_0": t("hc_rule_integer_gte_0"),
        "SUM_LE_TOTAL": t("hc_rule_sum_le_total"),
        "VALID_CC": t("hc_rule_valid_cc"),
        "UNIQUE_CC": t("hc_rule_unique_cc"),
    }
    period_labels = {"bus": t("hc_period_bus")}
    lines = []
    for error in errors:
        raw_period = str(error.get("period", "") or "-")
        period = period_labels.get(raw_period, raw_period)
        field = field_labels.get(
            str(error.get("field", "") or "-"),
            str(error.get("field", "") or "-").replace("_", " "),
        )
        raw_value = str(error.get("raw_value", ""))
        raw_display = t("hc_val_empty") if raw_value == "" else raw_value
        raw_rule = str(error.get("validation_rule", "") or "-")
        rule = rule_labels.get(raw_rule, raw_rule.replace("_", " "))
        reason = str(error.get("reason", "") or "-")
        csv_written = t("hc_val_yes") if error.get("csv_row_written", False) else t("hc_val_no")
        db_inserted = t("hc_val_yes") if error.get("db_row_inserted", False) else t("hc_val_no")
        lines.append(
            f"{period} | {field} | {raw_display} | {rule} | {reason} | {csv_written} | {db_inserted}"
        )
    return "\n".join(lines)


def validate_bus_headcount_save_rows(rows, valid_cc_codes) -> list[dict]:
    errors = []
    seen_cc = set()
    for row_number, row in enumerate(rows, start=2):
        cc_code = str(row.get("cc_code", "") or "").strip()
        expat_count = str(row.get("bus_expat_count", "") or "").strip()
        vietnamese_count = str(row.get("bus_vietnamese_count", "") or "").strip()
        description = str(row.get("description", "") or "").strip()
        if not any([cc_code, expat_count, vietnamese_count, description]):
            continue
        if not cc_code or cc_code not in valid_cc_codes:
            error = _headcount_save_error("bus", "cc_code", cc_code, "VALID_CC", t("hc_err_bus_invalid_cc"))
            error["csv_row"] = row_number
            errors.append(error)
            continue
        if cc_code in seen_cc:
            error = _headcount_save_error("bus", "cc_code", cc_code, "UNIQUE_CC", t("hc_err_bus_duplicate_cc"))
            error["csv_row"] = row_number
            errors.append(error)
            continue
        if not expat_count.isdecimal():
            error = _headcount_save_error(
                "bus",
                "bus_expat_count",
                expat_count,
                "INTEGER_GTE_0",
                t("hc_err_bus_expat_int"),
            )
            error["csv_row"] = row_number
            errors.append(error)
            continue
        if not vietnamese_count.isdecimal():
            error = _headcount_save_error(
                "bus",
                "bus_vietnamese_count",
                vietnamese_count,
                "INTEGER_GTE_0",
                t("hc_err_bus_vn_int"),
            )
            error["csv_row"] = row_number
            errors.append(error)
            continue
        seen_cc.add(cc_code)
    return errors
