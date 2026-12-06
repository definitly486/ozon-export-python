from __future__ import annotations

import csv
import hashlib
import io
import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any


class NovikomStatementError(ValueError):
    """Raised when a Novikom OCR CSV statement cannot be parsed safely."""


REQUIRED_COLUMNS = {
    "Дата проводки", "Номер документа", "Счет", "Дебет", "Кредит", "Содержание документа"
}


def _amount(value: str) -> Decimal:
    cleaned = str(value or "").replace("\u00a0", "").replace(" ", "").replace(",", ".").strip()
    if not cleaned:
        return Decimal("0")
    try:
        return Decimal(cleaned)
    except InvalidOperation:
        raise NovikomStatementError(f"Некорректная сумма в выписке Новикомбанка: {value!r}") from None


def parse_novikom_csv(content: bytes) -> list[dict[str, Any]]:
    """Parse the semicolon-delimited OCR CSV exported from a Novikom PDF statement.

    OCR continuation/noise rows are ignored: a transaction must have a valid
    posting date, document number, account and at least one non-zero debit/credit.
    """
    if not content:
        raise NovikomStatementError("Файл выписки Новикомбанка пуст.")
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError:
        try:
            text = content.decode("cp1251")
        except UnicodeDecodeError:
            raise NovikomStatementError("Не удалось определить кодировку CSV Новикомбанка.") from None

    reader = csv.DictReader(io.StringIO(text, newline=""), delimiter=";")
    if not reader.fieldnames or not REQUIRED_COLUMNS.issubset(set(reader.fieldnames)):
        missing = sorted(REQUIRED_COLUMNS - set(reader.fieldnames or []))
        raise NovikomStatementError(
            "Неизвестный формат CSV Новикомбанка. Не найдены колонки: " + ", ".join(missing)
        )

    operations: list[dict[str, Any]] = []
    skipped = 0
    for row in reader:
        try:
            raw_date = str(row.get("Дата проводки") or "").strip()
            dt = datetime.strptime(raw_date, "%d/%m/%Y")
            if dt.date() > date.today():
                skipped += 1
                continue
            document = str(row.get("Номер документа") or "").strip()
            account = re.sub(r"\s+", "", str(row.get("Счет") or ""))
            debit = _amount(row.get("Дебет", ""))
            credit = _amount(row.get("Кредит", ""))
            if not document or not account or (debit == 0 and credit == 0):
                skipped += 1
                continue
            if debit < 0 or credit < 0:
                raise NovikomStatementError("В колонках Дебет/Кредит обнаружена отрицательная сумма.")
            description = re.sub(r"\s+", " ", str(row.get("Содержание документа") or "")).strip()
            if not description:
                skipped += 1
                continue

            identity = "\x1f".join((
                dt.date().isoformat(), document, account, str(debit), str(credit), description
            ))
            operation_id = hashlib.sha256(identity.encode("utf-8")).hexdigest()
            amount = credit - debit
            operations.append({
                "operation_id": operation_id,
                "time": dt.strftime("%Y-%m-%d"),
                "date_local": dt.strftime("%Y-%m-%d"),
                "document_number": document,
                "account": account,
                "debit": str(debit),
                "credit": str(credit),
                "amount": str(amount),
                "description": description,
                "page": str(row.get("Страница PDF") or "").strip(),
                "currency": "RUB",
            })
        except (ValueError, InvalidOperation):
            skipped += 1
            continue

    if not operations:
        raise NovikomStatementError(
            "В CSV не найдено корректных операций. Проверьте, что загружена OCR-выписка Новикомбанка."
        )
    # Return parser diagnostics without treating OCR continuation lines as transactions.
    for item in operations:
        item["source"] = "Новиком"
        item["status"] = "GROUP_OPERATION_CONFIRMED"
    return operations


def convert_novikom_operations(operations: list[dict[str, Any]], start_date, end_date) -> list[dict[str, Any]]:
    transactions = []
    for item in operations:
        try:
            dt = datetime.fromisoformat(str(item["time"]))
            debit = Decimal(str(item.get("debit") or "0"))
            credit = Decimal(str(item.get("credit") or "0"))
        except (KeyError, ValueError, InvalidOperation):
            continue
        if not start_date <= dt.date() <= end_date:
            continue
        description = str(item.get("description") or "").strip()
        transactions.append({
            "time": dt.isoformat(timespec="minutes") if dt.hour or dt.minute else dt.strftime("%Y-%m-%dT00:00"),
            "date_local": dt.strftime("%Y-%m-%d"),
            "name": description,
            "category": "Новиком",
            "purpose": description,
            "debit": float(debit),
            "credit": float(credit),
            "amount": float(credit - debit),
            "status": "GROUP_OPERATION_CONFIRMED",
            "operation_type": "NOVIKOM",
            "operation_id": item.get("operation_id", ""),
            "source": "Новиком",
            "account": item.get("account", ""),
            "document_number": item.get("document_number", ""),
        })
    transactions.sort(key=lambda row: row["time"], reverse=True)
    return transactions
