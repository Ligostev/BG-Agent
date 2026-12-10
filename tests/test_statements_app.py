"""Раздел «Выписки» в CRM: загрузка, отчёт, Excel, доступ и привязка к клиенту."""

import io
import re
from pathlib import Path

from openpyxl import load_workbook

from app.roles import set_role

from test_app import FakeFns, make_client, register
from test_crm import ADMIN, login

FIX = Path(__file__).parent / "fixtures" / "statements"


def test_statement_upload_report_and_access(tmp_path):
    with make_client(tmp_path, [FakeFns()], admin_emails=(ADMIN,)) as c:
        register(c)                                            # клиент кабинета
        assert c.get("/crm/statements").status_code == 403
        c.post("/logout")
        c.post("/register", data={"email": ADMIN, "password": "password1"})
        assert 'href="/crm/statements"' in c.get("/crm/deals").text

        r = c.post("/crm/clients", data={"inn": "7701234560", "title": "ООО Тест"})
        client_id = int(r.url.path.rsplit("/", 1)[1])

        # Без выбора клиента выписка сама находит его по ИНН владельца.
        r = c.post("/crm/statements", files={"files": ("kl_to_1c.txt", (FIX / "onec.txt").read_bytes())})
        assert r.status_code == 200 and re.fullmatch(r"/crm/statements/\d+", r.url.path)
        page = r.text
        assert "9 800 000 ₽" in page and "Списания по взысканиям" in page and 'ПОКУПАТЕЛЬ' in page
        assert f'/crm/clients/{client_id}"' in page
        report_id = int(r.url.path.rsplit("/", 1)[1])

        card = c.get(f"/crm/clients/{client_id}").text
        assert f"/crm/statements/{report_id}" in card and "Анализ выписки «kl_to_1c.txt»" in card

        x = c.get(f"/crm/statements/{report_id}/excel")
        wb = load_workbook(io.BytesIO(x.content))
        assert wb.sheetnames == ["Сводка", "По месяцам", "Статьи", "Покупатели", "Поставщики", "Риски", "Операции"]
        assert wb["Операции"].max_row == 47

        # Две пересекающиеся выгрузки: повторы считаются один раз.
        two = c.post("/crm/statements", data={"client_id": str(client_id)},
                     files=[("files", ("a.txt", (FIX / "onec.txt").read_bytes())),
                            ("files", ("b.txt", (FIX / "onec.txt").read_bytes()))])
        assert "9 800 000 ₽" in two.text and "повторов из разных файлов пропущено: 46" in two.text
        c.post(f"/crm/statements/{two.url.path.rsplit('/', 1)[1]}/delete")

        bad = c.post("/crm/statements", files={"files": ("x.csv", "a;b\n1;2\n".encode())})
        assert bad.status_code == 400 and "Не нашли в файле таблицу" in bad.text

        # Менеджер не видит выписку клиента, закреплённого за другим сотрудником (за администратором, id 2).
        c.post(f"/crm/clients/{client_id}", data={"title": "ООО Тест", "inn": "7701234560", "manager_id": "2"})
        c.post("/register", data={"email": "m@example.com", "password": "password1"})
        assert c.portal.call(set_role, c.app.state.sessionmaker, "m@example.com", "manager")
        login(c, "m@example.com")
        assert c.get(f"/crm/statements/{report_id}").status_code == 404
        assert "kl_to_1c.txt" not in c.get("/crm/statements").text
        login(c, ADMIN)

        assert c.post(f"/crm/statements/{report_id}/delete").url.path == "/crm/statements"
        assert c.get(f"/crm/statements/{report_id}").status_code == 404
