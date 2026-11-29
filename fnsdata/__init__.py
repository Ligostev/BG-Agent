"""Открытые данные ФНС (nalog.gov.ru/opendata).

Небольшие наборы (дисквалифицированные лица) скачиваются целиком и ищутся в памяти
(OpenDataset). Большие XML-наборы, на которых держится pb.nalog.ru (недоимки,
уплаченные налоги, численность, режимы, доходы и расходы, налоговые правонарушения),
раз в сутки загружаются в локальную базу (fnsdata.sync -> fnsdata.store), и
проверка по ИНН читает только её.
"""

from .disqualified import DisqualifiedRegistry, Disqualification, parse_disqualified
from .opendata import OpenDataError, OpenDataset, find_data_url
from .store import OpenDataStore, Record

__all__ = ["Disqualification", "DisqualifiedRegistry", "OpenDataError", "OpenDataStore",
           "OpenDataset", "Record", "find_data_url", "parse_disqualified"]
