"""Анализ банковских выписок клиента в CRM: загрузка файла, отчёт, Excel.

Разбор и аналитика — пакет statements, всё считается на нашем сервере. Файл выписки
не сохраняется; отчёт удаляется через STATEMENTS_KEEP_DAYS дней.
"""

from __future__ import annotations

import asyncio
from datetime import date, timedelta

from fastapi import APIRouter, Depends, Form, HTTPException, Request, UploadFile
from sqlalchemy import delete, or_, select, true
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from statements import CATEGORY_TITLES, StatementError, analyze, load, merge
from statements.excel import LEVELS, export

from .crm import client_title, log
from .crm_web import can_see, ctx, is_admin, visible_clients, xlsx
from .deps import get_db, normalize_query, staff_user
from .models import Client, StatementReport, User, utcnow
from .tenders_web import money
from .web import go, render

router = APIRouter(prefix="/crm/statements", include_in_schema=False)

MAX_UPLOAD = 20 * 1024 * 1024
MAX_FILES = 12


def visible_reports(user: User):
    """Свои загрузки видны всегда; администратору все; менеджеру — по его и общим клиентам."""
    if is_admin(user):
        return true()
    return or_(StatementReport.user_id == user.id,
               StatementReport.client_id.in_(select(Client.id).where(visible_clients(user))))


async def purge(request: Request, db: AsyncSession) -> None:
    days = request.app.state.settings.statements_keep_days
    if days > 0:
        await db.execute(delete(StatementReport).where(StatementReport.created_at < utcnow() - timedelta(days=days)))
        await db.commit()


async def get_report(db: AsyncSession, user: User, report_id: int) -> StatementReport:
    row = (await db.execute(select(StatementReport).options(selectinload(StatementReport.client))
                            .where(StatementReport.id == report_id, visible_reports(user)))).scalar_one_or_none()
    if row is None:
        raise HTTPException(404, "Анализ выписки не найден")
    return row


async def list_page(request: Request, db: AsyncSession, user: User, client_id: int | None = None,
                    status_code: int = 200, **kw):
    await purge(request, db)
    q = (select(StatementReport).options(selectinload(StatementReport.client))
         .where(visible_reports(user)).order_by(StatementReport.id.desc()).limit(100))
    client = None
    if client_id:
        client = await db.get(Client, client_id)
        if client is None or not can_see(user, client):
            raise HTTPException(404, "Клиент не найден")
        q = q.where(StatementReport.client_id == client_id)
    clients = list((await db.execute(select(Client).where(visible_clients(user)).order_by(Client.title)
                                     .limit(500))).scalars())
    return render(request, "statements.html", status_code, **ctx(
        user=user, reports=list((await db.execute(q)).scalars()), client=client, clients=clients,
        keep_days=request.app.state.settings.statements_keep_days, **kw))


@router.get("")
async def statements_page(request: Request, client_id: int | None = None, user: User = Depends(staff_user),
                          db: AsyncSession = Depends(get_db)):
    return await list_page(request, db, user, client_id)


@router.post("")
async def upload(request: Request, files: list[UploadFile], client_id: str = Form(""), owner_inn: str = Form(""),
                 user: User = Depends(staff_user), db: AsyncSession = Depends(get_db)):
    cid = int(client_id) if client_id.strip().isdigit() else None
    blobs, size = [], 0
    for f in files[:MAX_FILES]:
        data = await f.read(MAX_UPLOAD + 1)
        size += len(data)
        if size > MAX_UPLOAD:
            return await list_page(request, db, user, cid, 400, error="Файлы вместе больше 20 МБ")
        blobs.append((data, f.filename or "выписка"))
    client = None
    if cid:
        client = await db.get(Client, cid)
        if client is None or not can_see(user, client):
            raise HTTPException(404, "Клиент не найден")
    inn = normalize_query(owner_inn) or (client.inn if client else None) or ""
    try:
        parts = []
        for data, name in blobs:
            try:
                parts.append(await asyncio.to_thread(load, data, name, inn))
            except StatementError as e:
                raise StatementError(f"{name}: {e}" if len(blobs) > 1 else str(e)) from e
        st = merge(parts)
        report = await asyncio.to_thread(analyze, st)
    except StatementError as e:
        return await list_page(request, db, user, cid, 400, error=str(e))
    except Exception as e:      # битый файл: zip без xlsx, повреждённый PDF и т.п.
        return await list_page(request, db, user, cid, 400, error=f"Не получилось прочитать файл: {e}")
    if client is None and st.owner_inn:
        found = (await db.execute(select(Client).where(Client.inn == st.owner_inn))).scalar_one_or_none()
        client = found if found is not None and can_see(user, found) else None
    p = report["period"]
    row = StatementReport(
        client_id=client.id if client else None, user_id=user.id, filename=", ".join(n for _, n in blobs)[:255],
        fmt=st.fmt, owner_inn=st.owner_inn or None, owner_name=(st.owner_name or None) and st.owner_name[:500],
        date_from=date.fromisoformat(p["from"]) if p["from"] else None,
        date_to=date.fromisoformat(p["to"]) if p["to"] else None,
        revenue=report["metrics"]["revenue"], data=report)
    db.add(row)
    await db.flush()
    if client:
        log(db, client.id, user, f"Анализ выписки «{row.filename}»: выручка {money(row.revenue)}, "
                                 f"признаков риска {sum(1 for f in report['flags'] if f['level'] != 'info')}")
    await db.commit()
    return go(f"/crm/statements/{row.id}")


@router.get("/{report_id}")
async def report_page(report_id: int, request: Request, user: User = Depends(staff_user),
                      db: AsyncSession = Depends(get_db)):
    row = await get_report(db, user, report_id)
    r = row.data
    peak = max([max(m["in"], m["out"]) for m in r["monthly"]] or [0]) or 1
    return render(request, "statement.html", **ctx(
        user=user, row=row, r=r, peak=peak, levels=LEVELS, cat_titles=CATEGORY_TITLES,
        title=client_title(row.client) if row.client else (row.owner_name or row.filename)))


@router.get("/{report_id}/excel")
async def report_excel(report_id: int, user: User = Depends(staff_user), db: AsyncSession = Depends(get_db)):
    row = await get_report(db, user, report_id)
    title = client_title(row.client) if row.client else (row.owner_name or "")
    return xlsx(await asyncio.to_thread(export, row.data, title), f"vypiska-{row.id}.xlsx")


@router.post("/{report_id}/delete")
async def report_delete(report_id: int, user: User = Depends(staff_user), db: AsyncSession = Depends(get_db)):
    row = await get_report(db, user, report_id)
    back = f"/crm/statements?client_id={row.client_id}" if row.client_id else "/crm/statements"
    if row.client_id:
        log(db, row.client_id, user, f"Удалён анализ выписки «{row.filename}»")
    await db.delete(row)
    await db.commit()
    return go(back)
