"""Разметка операций по смыслу: выручка, налоги, зарплата, кредиты, наличные, взыскания…

Только правила по назначению платежа, счёту и ИНН контрагента — без нейросетей, чтобы выписки
не покидали сервер (152-ФЗ). Позже правила можно дополнить своей моделью на сервере.
"""

from __future__ import annotations

import re

from .model import Statement, Txn

SALES = "sales"
ACQUIRING = "acquiring"
CASH_IN = "cash_in"
LOAN_IN = "loan_in"
LOAN_BACK = "loan_back"
REFUND = "refund"
DEPOSIT = "deposit"
OWN = "own"
SUPPLIERS = "suppliers"
TAX = "tax"
SALARY = "salary"
LOAN_OUT = "loan_out"
LOAN_GIVEN = "loan_given"
CASH_OUT = "cash_out"
PERSON = "person"
FEE = "fee"
ENFORCE = "enforce"

TITLES = {
    SALES: "Выручка от покупателей", ACQUIRING: "Эквайринг (оплата картами)", CASH_IN: "Взнос наличных",
    LOAN_IN: "Получены кредиты и займы", LOAN_BACK: "Возврат выданных займов", REFUND: "Возвраты",
    DEPOSIT: "Депозиты и проценты", OWN: "Между своими счетами", SUPPLIERS: "Поставщики и прочие платежи",
    TAX: "Налоги и взносы", SALARY: "Зарплата", LOAN_OUT: "Погашение кредитов и займов",
    LOAN_GIVEN: "Выданы займы", CASH_OUT: "Снятие наличных", PERSON: "Переводы физлицам и подотчёт",
    FEE: "Комиссии банка", ENFORCE: "Взыскания, инкассо, исполнительные листы",
}
# Что считаем «чистой» выручкой: деньги от покупателей, без кредитов, своих переводов и возвратов.
REVENUE = (SALES, ACQUIRING)

_TREASURY_ACC = ("03100", "03212", "03221", "40101", "40102", "40302")


def _has(text: str, *words: str) -> bool:
    return any(w in text for w in words)


def _person_account(acc: str) -> bool:
    return acc.startswith(("40817", "40820", "423", "426", "30232"))


def classify(t: Txn, owner_inn: str = "", owner_name: str = "") -> str:
    p = t.purpose.lower().replace("ё", "е")
    party = t.party.lower()
    if (owner_inn and t.party_inn == owner_inn) or _has(p, "между своими счетами", "перевод собственных средств",
                                                         "перевод средств между счетами"):
        return OWN
    if _has(p, "инкассов", "исполнительн", "фссп", "судебн пристав", "взыскани", "картотек"):
        return ENFORCE if not t.incoming else REFUND
    if t.incoming:
        if _has(p, "эквайринг", "операциям с картами", "операций с использованием карт", "по операциям с пк",
                "возмещение по операциям", "сбп", "торговому эквайрингу"):
            return ACQUIRING
        if _has(p, "депозит", "неснижаемого остатка", "процентов на остаток", "проценты на остаток",
                "возврат размещенных"):
            return DEPOSIT
        if re.search(r"возврат\w*\s+(по\s+договору\s+)?займ", p) or _has(p, "погашение займа", "возврат займа"):
            return LOAN_BACK
        if _has(p, "кредит", "займ", "заем", "транш", "овердрафт") and _has(
                p, "выдач", "предоставлен", "зачислен", "по договору займа", "транш", "кредитн", "овердрафт"):
            return LOAN_IN
        if _has(p, "выручк", "инкассированн") and _has(p, "налич", "инкасс", "выручк"):
            return SALES if _has(p, "выручк") else CASH_IN
        if _has(p, "взнос наличн", "внесение наличн", "взнос собственных", "через банкомат", "через атм"):
            return CASH_IN
        if _has(p, "возврат", "ошибочно") or t.party_account.startswith(_TREASURY_ACC):
            return REFUND
        return SALES
    # Списания
    if t.party_account.startswith(_TREASURY_ACC) or _has(party, "уфк ", "уфк по", "казначейств") or _has(
            p, "единый налоговый", "ндфл", "страховые взносы", "налог на ", "налога на ", "взносы на обязательное",
            "госпошлин", "государственная пошлина") or re.search(r"\b(енп|сфр|фсс|пфр)\b", p):
        return TAX
    if _has(p, "заработн", "зарплат", "з/п", "з\\п", "оплата труда", "отпускн", "больничн", "премия сотрудн",
            "аванс за ", "заработок"):
        return SALARY
    if _has(p, "кредит", "ссуд", "овердрафт", "займ", "заем") and _has(
            p, "погашен", "процент", "возврат", "уплата"):
        return LOAN_OUT
    if _has(p, "займ", "заем") and _has(p, "предоставлен", "выдача", "по договору"):
        return LOAN_GIVEN
    if _has(p, "депозит", "неснижаем", "размещение средств"):
        return DEPOSIT
    if _has(p, "комисси", "плата за обслуживание", "за ведение счета", "за обслуживание счета", "по тарифу",
            "абонентская плата за") and (not t.party or _has(party, "банк")) or (
            _has(party, "банк") and _has(p, "комисси")):
        return FEE
    if _has(p, "выдача наличн", "снятие наличн", "получение наличн", "наличных денежных средств",
            "через банкомат", "через атм", "чек №", "по чеку"):
        return CASH_OUT
    if _has(p, "подотчет", "под отчет", "хоз нужды", "хозяйственные нужды", "перевод на карту",
            "перевод с карты на карту", "перевод денежных средств физ", "по договору гпх"):
        return PERSON
    if _person_account(t.party_account) and not _has(p, "счет №", "сч №", "счету №", "за товар", "по договору поставки"):
        return PERSON
    return SUPPLIERS


def classify_all(st: Statement) -> Statement:
    for t in st.txns:
        t.category = classify(t, st.owner_inn, st.owner_name)
    return st
