"""Загрузка XML-наборов открытых данных ФНС в локальную базу и налоговый профиль по ИНН.

Сайт ФНС из облака недоступен, поэтому архивы собраны по опубликованной структуре XSD.
"""

import asyncio
import io
import zipfile

import httpx
import pytest

from app.sources import SourceContext, SourceData
from app.sources.fns_opendata import TaxProfileSource
from fnsdata.__main__ import main as cli
from fnsdata.store import OpenDataStore, iter_archive, url_dates
from fnsdata.sync import DATASETS, Syncer, enabled_keys

SUBJ = "7707083893"
OTHER = "7736050003"
IP = "500100732259"


def doc(inn, body, date="31.12.2025", name="ООО РОМАШКА"):
    return (f'<Документ ИдДок="{inn}-1" ДатаДок="01.06.2026" ДатаСост="{date}">'
            f'<СведНП НаимОрг="{name}" ИННЮЛ="{inn}"/>{body}</Документ>')


def xml(*docs, typ="X"):
    return ('<?xml version="1.0" encoding="windows-1251"?>'
            f'<Файл ИдФайл="VO_{typ}" ВерсФорм="4.01" ТипИнф="{typ}" КолДок="{len(docs)}">'
            '<ИдОтпр><ФИООтв Фамилия="Иванов" Имя="Иван"/></ИдОтпр>' + "".join(docs) + "</Файл>"
            ).encode("cp1251")


def archive(*files) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for i, content in enumerate(files):
            z.writestr(f"VO_OTKRDAN_{i}.xml", content)
    return buf.getvalue()


ARCHIVES = {
    "debtam": archive(
        xml(doc(SUBJ, '<СведНедоим НаимНалог="Налог на прибыль" СумНедНалог="1000.50" СумПени="20" '
                      'СумШтраф="0" ОбщСумНедоим="1020.50"/>'
                      '<СведНедоим НаимНалог="НДС" СумНедНалог="0" СумПени="5,5" СумШтраф="100"/>')),
        xml(doc(OTHER, '<СведНедоим НаимНалог="НДС" СумНедНалог="0" СумПени="0" СумШтраф="0" '
                       'ОбщСумНедоим="0"/>', name="ООО ДРУГОЕ"))),
    "paytax": archive(xml(
        doc(SUBJ, '<СвУплСумНал НаимНалог="НДС" СумУплНал="500000"/>'
                  '<СвУплСумНал НаимНалог="Налог на прибыль" СумУплНал="250000.25"/>'),
        doc(SUBJ, '<СвУплСумНал НаимНалог="НДС" СумУплНал="1"/>', date="31.12.2024"))),
    "sshr": archive(xml(doc(SUBJ, '<СведССЧР КолРаб="42"/>'))),
    "snr": archive(xml(doc(SUBJ, '<СведСНР ПризнЕСХН="0" ПризнУСН="1" ПризнЕНВД="0" ПризнСРП="0"/>'),
                       doc(OTHER, '<СведСНР ПризнЕСХН="0" ПризнУСН="0" ПризнЕНВД="0" ПризнСРП="0"/>'))),
    "revexp": archive(xml(doc(SUBJ, '<СведДохРасх СумДоход="9000000" СумРасход="8000000"/>'))),
    "taxoffence": archive(xml(doc(SUBJ, '<СведНаруш СумШтраф="300"/>'))),
    "rsmp": archive(xml(
        '<Документ ИдДок="1" ДатаСост="10.11.2026" ДатаВклМСП="10.08.2016" ВидСубМСП="2" '
        f'КатСубМСП="1" ПризНовМСП="2" ССЧР="1"><ИПВклМСП ИННФЛ="{IP}"><ФИОИП Фамилия="Петров" '
        'Имя="Пётр"/></ИПВклМСП><СведМН КодРегион="50"/></Документ>')),
}


def url(key, date="20261101"):
    return f"https://file.nalog.ru/opendata/{DATASETS[key].code}/data-{date}-structure-20230101.zip"


class FakeNalog:
    def __init__(self, date="20261101", fail=()):
        self.date, self.fail = date, set(fail)
        self.downloads: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        for key, spec in DATASETS.items():
            if path == f"/opendata/{spec.code}/meta.csv":
                if key in self.fail:
                    return httpx.Response(503)
                return httpx.Response(200, text=(
                    "property,value\n"
                    f"data-20250101-structure-20230101,{url(key, '20250101')}\n"
                    f"data-{self.date}-structure-20230101,{url(key, self.date)}\n"))
            if path.startswith(f"/opendata/{spec.code}/data-{self.date}"):
                self.downloads.append(key)
                body = ARCHIVES[key]
                return httpx.Response(200, content=body, headers={"content-length": str(len(body))})
        return httpx.Response(404)


def syncer(tmp_path, site):
    return Syncer(OpenDataStore(tmp_path), http=httpx.Client(transport=httpx.MockTransport(site)),
                  min_free_gb=0)


def test_url_dates_and_streaming_parse(tmp_path):
    assert url_dates(url("debtam")) == ("2026-11-01", "2023-01-01")
    p = tmp_path / "a.zip"
    p.write_bytes(ARCHIVES["debtam"])
    recs = list(iter_archive(p))
    assert [r.inn for r in recs] == [SUBJ, OTHER]
    assert recs[0].date == "2025-12-31" and recs[0].name == "ООО РОМАШКА"
    assert [i["НаимНалог"] for i in recs[0].of("СведНедоим")] == ["Налог на прибыль", "НДС"]
    p.write_bytes(ARCHIVES["rsmp"])
    (ip,) = list(iter_archive(p))  # ИНН ИП во вложенном элементе
    assert ip.inn == IP and ip.of("Документ")[0]["КатСубМСП"] == "1"


def test_sync_downloads_once_and_records_versions(tmp_path):
    site = FakeNalog()
    s = syncer(tmp_path, site)
    first = s.sync_all(list(DATASETS))
    assert {r.status for r in first} == {"updated"}
    assert not list(tmp_path.glob("*.zip")) and not list(tmp_path.glob("*.part"))  # архивы удалены
    again = s.sync_all(list(DATASETS))
    assert {r.status for r in again} == {"current"}
    assert len(site.downloads) == len(DATASETS)
    v = s.store.version("debtam")
    assert (v.data_date, v.rows, v.code) == ("2026-11-01", 2, "7707329152-debtam")

    site.date = "20261201"  # ФНС выложила новую версию
    assert s.sync("debtam").status == "updated"
    assert s.store.version("debtam").data_date == "2026-12-01"
    hist = s.store.history("debtam")
    assert [h["status"] for h in hist] == ["updated", "updated"]
    assert s.sync("debtam", force=True).status == "updated"


def test_failed_sync_keeps_previous_version(tmp_path):
    s = syncer(tmp_path, FakeNalog())
    s.sync("debtam")
    s.http = httpx.Client(transport=httpx.MockTransport(FakeNalog(fail={"debtam"})))
    r = s.sync("debtam")
    assert r.status == "error" and "503" in r.error
    assert s.store.find("debtam", SUBJ)  # прошлая версия на месте
    assert s.store.last_attempt("debtam")["status"] == "error"


def test_sync_refuses_when_disk_is_full(tmp_path):
    s = syncer(tmp_path, FakeNalog())
    s.min_free = 10 ** 18
    r = s.sync("sshr")
    assert r.status == "error" and "мало места" in r.error
    assert s.store.version("sshr") is None


def test_broken_archive_does_not_replace_version(tmp_path):
    store = OpenDataStore(tmp_path)
    good, bad = tmp_path / "g.zip", tmp_path / "b.xml"
    good.write_bytes(ARCHIVES["sshr"])
    bad.write_bytes(b"<\xd4\xe0\xe9\xeb><broken")
    store.build("sshr", "c", good, url("sshr"))
    with pytest.raises(Exception):
        store.build("sshr", "c", bad, url("sshr", "20261201"))
    assert store.version("sshr").data_date == "2026-11-01"
    assert not list(tmp_path.glob("*.tmp"))


def profile(tmp_path, query, keys=None):
    s = syncer(tmp_path, FakeNalog())
    s.sync_all(list(DATASETS))
    src = TaxProfileSource(OpenDataStore(tmp_path), keys=keys or list(DATASETS))
    fns = SourceData(found=True, identity={"inn": query})
    return asyncio.run(src.fetch(SourceContext(query=query, ask_captcha=None, previous={"dadata": fns})))


def test_tax_profile_for_company(tmp_path):
    out = profile(tmp_path, SUBJ)
    rows = dict(out.summary)
    assert out.data["flagged"]
    assert out.data["verdict"] == "Задолженность по налогам: 1 126 ₽"  # 1020,50 + 5,50 + 100
    assert rows["  Налог на прибыль"] == "1 020,50 ₽"
    assert rows["Уплачено налогов и сборов за год"] == "750 000,25 ₽"  # только последний год
    assert rows["Среднесписочная численность"] == "42"
    assert rows["Специальный налоговый режим"] == "УСН"
    assert rows["Доходы за год"] == "9 000 000 ₽"
    assert rows["Сведения на"] == "31.12.2025"
    assert out.data["parts"]["sshr"]["employees"] == 42


def test_tax_profile_clean_company_and_ip(tmp_path):
    out = profile(tmp_path, OTHER)
    rows = dict(out.summary)
    assert not out.data["flagged"]
    assert out.data["verdict"] == "Задолженности по налогам в сведениях ФНС нет"
    assert rows["Специальный налоговый режим"] == "нет (общая система)"
    assert rows["Среднесписочная численность"] == "сведений нет"
    ip = profile(tmp_path / "ip", IP)
    assert dict(ip.summary)["Реестр МСП"] == "микропредприятие, с 10.08.2016"


def test_tax_profile_not_loaded(tmp_path):
    src = TaxProfileSource(OpenDataStore(tmp_path), keys=["debtam", "sshr"])
    with pytest.raises(Exception, match="не загружены"):
        asyncio.run(src.fetch(SourceContext(query=SUBJ, ask_captcha=None)))
    s = syncer(tmp_path, FakeNalog())
    s.sync("sshr")
    out = asyncio.run(src.fetch(SourceContext(query=SUBJ, ask_captcha=None)))
    assert out.data["missing"] == ["debtam"]
    assert "Недоимка" in dict(out.summary)["Не загружены наборы"]


def test_enabled_keys_from_env(monkeypatch):
    monkeypatch.delenv("FNS_OPENDATA_SETS", raising=False)
    assert "rsmp" not in enabled_keys() and "debtam" in enabled_keys()
    monkeypatch.setenv("FNS_OPENDATA_SETS", "all")
    assert "rsmp" in enabled_keys()
    monkeypatch.setenv("FNS_OPENDATA_SETS", "debtam, nope")
    with pytest.raises(ValueError):
        enabled_keys()
    monkeypatch.setenv("FNS_OPENDATA_CODE_SSHR", "7707329152-sshr2020")
    assert DATASETS["sshr"].effective_code == "7707329152-sshr2020"


def test_status_cli(tmp_path, capsys):
    syncer(tmp_path, FakeNalog()).sync("sshr")
    assert cli(["--dir", str(tmp_path), "status"]) == 0
    out = capsys.readouterr().out
    assert "данные на 2026-11-01, 1 строк" in out and "debtam" in out and "не загружен" in out
