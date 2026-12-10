"""Разбор выписок (1С, Excel, CSV, PDF) и аналитика по ним."""

import io
from datetime import date
from pathlib import Path

import pytest
from openpyxl import Workbook

from statements import StatementError, Statement, Txn, analyze, load
from statements.classify import classify

FIX = Path(__file__).parent / "fixtures" / "statements"


def test_onec_parse_and_analyze():
    st = load((FIX / "onec.txt").read_bytes(), "kl_to_1c.txt")
    assert st.fmt == "1c" and st.owner_inn == "7701234560" and st.owner_name == 'ООО "ТЕСТ"'
    assert st.accounts == ["40702810900000000001"]
    assert (st.date_from, st.date_to) == (date(2026, 1, 1), date(2026, 7, 31))
    assert (st.opening, st.closing) == (100000.0, 250000.0)

    r = analyze(st)
    cats = {c["code"]: c["sum"] for c in r["categories"]}
    # Кредит, возврат и свои счета не попадают в выручку.
    assert r["metrics"]["revenue"] == 9_800_000 == cats["sales"]
    assert cats["loan_in"] == 500_000 and cats["refund"] == 10_000 and cats["own"] == 300_000
    assert cats["tax"] == 1_050_000 and cats["salary"] == 1_400_000 and cats["loan_out"] == 350_000
    assert cats["enforce"] == 120_000 and cats["suppliers"] == 4_200_000
    assert len(r["monthly"]) == 7 and r["monthly"][2]["in"] == 1_900_000
    assert r["metrics"]["avg_month_revenue"] == 1_400_000
    assert r["buyers"][0]["inn"] == "7702000001" and r["buyers"][0]["share"] == pytest.approx(0.7143)
    titles = [f["title"] for f in r["flags"]]
    assert titles[0] == "Списания по взысканиям"
    assert "Зависимость от одного покупателя" in titles
    assert "Низкая налоговая нагрузка" not in titles and "Похоже на транзит" not in titles
    assert r["limit"]["overdraft"] == 560_000 and r["limit"]["credit"] == 1_800_000


def _sber_xlsx() -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.append(["ПАО Сбербанк"])
    ws.append(["Выписка операций по лицевому счету 40702810900000000001"])
    ws.append(['ООО "ТЕСТ" ИНН 7701234560'])
    ws.append(["Дата проводки", "Счет", None, "Сумма по дебету", "Сумма по кредиту", "№ документа",
               "Назначение платежа"])
    ws.append([None, "Дебет", "Кредит", None, None, None, None])
    ws.append([date(2026, 2, 3), "40702810000000000101\n7702000001\nООО ПОКУПАТЕЛЬ",
               "40702810900000000001\n7701234560\nООО ТЕСТ", None, 500000, "11", "Оплата по счету 7"])
    ws.append([date(2026, 2, 4), "40702810900000000001\n7701234560\nООО ТЕСТ",
               "40817810000000000005\n770512345678\nСидоров С.С.", 70000, None, "12", "Перевод на карту, под отчет"])
    ws.append([None, None, None, None, None, None, "Итого обороты"])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_xlsx_two_row_header_and_party_cells():
    st = load(_sber_xlsx(), "vypiska.xlsx")
    assert st.fmt == "xlsx" and st.owner_inn == "7701234560"
    assert st.accounts == ["40702810900000000001"]
    a, b = st.txns
    assert (a.incoming, a.amount, a.party_inn, a.party) == (True, 500000, "7702000001", "ООО ПОКУПАТЕЛЬ")
    assert (b.incoming, b.party_inn, b.party_account) == (False, "770512345678", "40817810000000000005")
    assert analyze(st)["categories"][1]["code"] == "person"


def test_csv_signed_amount():
    text = ("Дата операции;Сумма операции;Контрагент;ИНН контрагента;Назначение платежа\n"
            "01.03.2026;1 200 000,00;ООО Альфа;7702000001;Оплата по договору\n"
            "01.03.2026;-1 150 000,00;ООО Бета;7704000003;Оплата по счету 5\n"
            "02.03.2026;-30 000,00;ООО Гамма;7704000004;Оплата по счету 6\n")
    st = load(text.encode("cp1251"), "op.csv", owner_inn="7701234560")
    assert st.fmt == "csv" and st.owner_inn == "7701234560"
    assert [(t.incoming, t.amount) for t in st.txns] == [(True, 1_200_000), (False, 1_150_000), (False, 30_000)]
    flags = {f["title"] for f in analyze(st)["flags"]}
    assert {"Похоже на транзит", "Низкая налоговая нагрузка", "Короткий период"} <= flags


def test_pdf_with_text_layer():
    st = load((FIX / "table.pdf").read_bytes(), "statement.pdf")
    assert st.fmt == "pdf" and st.owner_inn == "7701234560" and st.owner_name == 'ООО "ТЕСТ"'
    assert [t["category"] for t in analyze(st)["txns"]] == ["sales", "suppliers", "tax", "sales", "cash_out"]


def test_not_a_statement():
    with pytest.raises(StatementError, match="Не нашли"):
        load("просто;таблица\n1;2\n".encode(), "x.csv")
    with pytest.raises(StatementError, match="пустой"):
        load(b"", "x.txt")


@pytest.mark.parametrize("incoming,purpose,party,acc,expected", [
    (False, "Оплата по счету 5 за товар, в т.ч. НДС 20% - 1000.00", "ООО Поставщик", "40702810000000000001", "suppliers"),
    (False, "Оплата по договору, НДС не облагается в связи с применением упрощенной системы", "ИП Ким", "40802810000000000001", "suppliers"),
    (False, "Страховые взносы на ОПС", "УФК по МО", "03100643000000018500", "tax"),
    (False, "Комиссия за ведение счета", "ПАО Банк", "70601810000000000001", "fee"),
    (False, "Погашение процентов по кредиту", "ПАО Банк", "47427810000000000001", "loan_out"),
    (False, "Предоставление займа по договору 3", "ООО Друг", "40702810000000000002", "loan_given"),
    (True, "Возмещение по операциям эквайринга", "ПАО Банк", "30233810000000000001", "acquiring"),
    (True, "Предоставление кредита по договору 5", "ПАО Банк", "45207810000000000001", "loan_in"),
    (True, "Взнос наличных учредителем", "Петров П.П.", "", "cash_in"),
])
def test_classify(incoming, purpose, party, acc, expected):
    t = Txn(date=date(2026, 1, 1), amount=1, incoming=incoming, party=party, party_account=acc, purpose=purpose)
    assert classify(t, "7701234560") == expected


def test_months_without_revenue_and_drop():
    txns = [Txn(date(2026, m, 15), 1_000_000 if m <= 4 else 300_000, True, "ООО А", "7702000001",
                purpose="Оплата") for m in (1, 2, 3, 4, 6, 7)]
    txns.append(Txn(date(2026, 7, 31), 10, False, "УФК", purpose="ЕНП", party_account="03100643000000018500"))
    r = analyze(Statement(txns=txns, date_from=date(2026, 1, 1), date_to=date(2026, 7, 31)))
    flags = {f["title"]: f["detail"] for f in r["flags"]}
    assert flags["Месяцы без выручки"] == "2026-05"
    assert "Выручка падает" in flags


def test_merge_overlapping_files_and_acquiring():
    from statements import merge
    one = load((FIX / "onec.txt").read_bytes(), "a.txt")
    two = load((FIX / "onec.txt").read_bytes(), "b.txt")
    st = merge([one, two])
    assert len(st.txns) == 46 and st.duplicates == 46
    r = analyze(st)
    assert r["totals"]["duplicates"] == 46 and r["metrics"]["revenue"] == 9_800_000
    assert "Пропущены повторы" in {f["title"] for f in r["flags"]}

    other = load((FIX / "table.pdf").read_bytes(), "c.pdf")
    other.owner_inn = "7707083893"
    with pytest.raises(StatementError, match="разных владельцев"):
        merge([one, other])

    txns = [Txn(date(2026, 1, 5), 900_000, True, 'АО "АЛЬФА-БАНК"', "7728168971",
                purpose="Возмещение по операциям эквайринга"),
            Txn(date(2026, 1, 6), 100_000, True, "ООО Б", "7702000001", purpose="Оплата по счету 3")]
    r = analyze(Statement(txns=txns))
    assert [b["inn"] for b in r["buyers"]] == ["7702000001"]
    titles = {f["title"] for f in r["flags"]}
    assert "Есть выручка через эквайринг" in titles and "Зависимость от одного покупателя" not in titles
