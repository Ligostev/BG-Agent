"""Кабинет и API на SQLite с подставными источниками вместо сайтов ФНС."""

import asyncio

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.sources import SourceContext, SourceData

INN = "7707083893"


class FakeFns:
    name, title = "fns", "ФНС"

    def __init__(self, captcha: bool = False):
        self.captcha = captcha
        self.answers = []

    async def fetch(self, ctx: SourceContext) -> SourceData:
        if self.captcha:
            self.answers.append(await ctx.ask_captcha(b"PNG"))
        return SourceData(found=True, summary=[("Наименование", "ПАО СБЕРБАНК")],
                          data={"inn": ctx.query},
                          identity={"title": "ПАО СБЕРБАНК", "inn": INN, "ogrn": "1027700132195"})


class Broken:
    name, title = "rnp", "РНП"

    async def fetch(self, ctx: SourceContext) -> SourceData:
        assert ctx.previous["fns"].found
        raise RuntimeError("сайт недоступен")


def make_client(tmp_path, sources, **kw):
    settings = Settings(database_url=f"sqlite+aiosqlite:///{tmp_path}/t.db", redis_url="",
                        bot_api_token="bot-secret", captcha_timeout=5, **kw)
    return TestClient(create_app(settings, sources=sources))


def wait_status(client, check_id, statuses, headers=None):
    for _ in range(100):
        data = client.get(f"/api/checks/{check_id}", headers=headers).json()
        if data["status"] in statuses:
            return data
        client.portal.call(asyncio.sleep, 0.05)
    raise AssertionError(f"статус так и не стал {statuses}: {data}")


def register(client, email="a@example.com"):
    r = client.post("/register", data={"email": email, "password": "password1"})
    assert r.status_code == 200 and r.url.path == "/checks"


def test_login_required(tmp_path):
    with make_client(tmp_path, [FakeFns()]) as c:
        r = c.get("/checks")
        assert r.url.path == "/login"
        assert c.post("/api/checks", json={"query": INN}).status_code == 401


def test_register_login_and_check(tmp_path):
    with make_client(tmp_path, [FakeFns(), Broken()]) as c:
        register(c)
        c.post("/logout")
        assert c.post("/login", data={"email": "a@example.com", "password": "wrong"}).status_code == 400
        assert c.post("/login", data={"email": "A@example.com", "password": "password1"}).url.path == "/checks"

        assert c.post("/checks", data={"query": "123"}).status_code == 400
        r = c.post("/checks", data={"query": f" {INN} "})
        check_id = int(r.url.path.rsplit("/", 1)[1])
        data = wait_status(c, check_id, {"done", "error"})
        assert data["status"] == "done" and data["title"] == "ПАО СБЕРБАНК"
        assert [(x["source"], x["status"]) for x in data["results"]] == [("fns", "found"), ("rnp", "error")]
        assert "сайт недоступен" in data["results"][1]["error"]

        page = c.get(f"/checks/{check_id}").text
        assert "ПАО СБЕРБАНК" in page and "сайт недоступен" in page
        assert "ПАО СБЕРБАНК" in c.get("/checks").text
        assert c.get(f"/api/checks/{check_id}/data/fns").json() == {"inn": INN}


def test_checks_are_private(tmp_path):
    with make_client(tmp_path, [FakeFns()]) as c:
        register(c)
        check_id = c.post("/api/checks", json={"query": INN}).json()["id"]
        c.post("/logout")
        register(c, "b@example.com")
        assert c.get(f"/api/checks/{check_id}").status_code == 404
        assert c.get(f"/checks/{check_id}").status_code == 404


def test_bot_api_with_captcha(tmp_path):
    fns = FakeFns(captcha=True)
    bot = {"X-Bot-Token": "bot-secret", "X-Telegram-Id": "42"}
    with make_client(tmp_path, [fns]) as c:
        assert c.post("/api/checks", json={"query": INN},
                      headers={**bot, "X-Bot-Token": "wrong"}).status_code == 401
        check_id = c.post("/api/checks", json={"query": INN}, headers=bot).json()["id"]
        wait_status(c, check_id, {"captcha"}, bot)
        assert c.get(f"/api/checks/{check_id}/captcha", headers=bot).content == b"PNG"
        assert c.post(f"/api/checks/{check_id}/captcha", json={"answer": " 123456 "}, headers=bot).json() == {"ok": True}
        assert wait_status(c, check_id, {"done"}, bot)["title"] == "ПАО СБЕРБАНК"
        assert fns.answers == ["123456"]
        assert c.post(f"/api/checks/{check_id}/captcha", json={"answer": "1"}, headers=bot).status_code == 409
        # тот же telegram_id видит свою историю, другой нет
        assert [x["id"] for x in c.get("/api/checks", headers=bot).json()] == [check_id]
        assert c.get("/api/checks", headers={**bot, "X-Telegram-Id": "43"}).json() == []


class TwoCaptchas:
    """Первые цифры «неверные»: источник просит капчу второй раз, как pb.nalog.ru."""
    name, title = "fns", "ФНС"

    def __init__(self):
        self.answers = []

    async def fetch(self, ctx: SourceContext) -> SourceData:
        self.answers.append(await ctx.ask_captcha(b"PNG1"))
        self.answers.append(await ctx.ask_captcha(b"PNG2"))
        return SourceData(found=True, identity={"title": "ПАО СБЕРБАНК", "inn": INN})


def test_second_captcha_after_wrong_answer(tmp_path):
    src = TwoCaptchas()
    with make_client(tmp_path, [src]) as c:
        register(c)
        check_id = c.post("/api/checks", json={"query": INN}).json()["id"]
        wait_status(c, check_id, {"captcha"})
        body = c.get(f"/checks/{check_id}/body").text
        assert 'name="answer"' in body and "hx-get" not in body   # ждём ввода, опрос стоит
        assert c.post(f"/checks/{check_id}/captcha", data={"answer": "111"}).status_code == 200
        for _ in range(100):
            if c.get(f"/api/checks/{check_id}/captcha").status_code == 200:
                break
            c.portal.call(asyncio.sleep, 0.05)
        assert c.get(f"/api/checks/{check_id}/captcha").content == b"PNG2"
        assert c.get(f"/api/checks/{check_id}").json()["status"] == "captcha"
        assert 'name="answer"' in c.get(f"/checks/{check_id}").text
        assert c.post(f"/api/checks/{check_id}/captcha", json={"answer": "222"}).json() == {"ok": True}
        assert wait_status(c, check_id, {"done"})["title"] == "ПАО СБЕРБАНК"
        assert src.answers == ["111", "222"]


def test_body_polls_while_captcha_answer_is_checked(tmp_path):
    from app.captcha import MemoryCaptchaBroker

    class NoImage(MemoryCaptchaBroker):
        async def image(self, check_id):
            return None

    settings = Settings(database_url=f"sqlite+aiosqlite:///{tmp_path}/t.db", redis_url="", captcha_timeout=5)
    with TestClient(create_app(settings, sources=[FakeFns(captcha=True)], captcha=NoImage())) as c:
        register(c)
        check_id = c.post("/api/checks", json={"query": INN}).json()["id"]
        wait_status(c, check_id, {"captcha"})
        body = c.get(f"/checks/{check_id}/body").text
        assert "Проверяем ответ" in body and "hx-get" in body and 'name="answer"' not in body


class BadSummary:
    name, title = "fns", "ФНС"

    async def fetch(self, ctx: SourceContext) -> SourceData:
        return SourceData(found=True, summary=[1])   # сломанный источник: ошибка вне try


def test_unexpected_runner_error_finishes_check(tmp_path):
    with make_client(tmp_path, [BadSummary()]) as c:
        register(c)
        check_id = c.post("/api/checks", json={"query": INN}).json()["id"]
        data = wait_status(c, check_id, {"done", "error"})
        assert data["status"] == "error" and "Сбой проверки" in data["error"]


def test_unfinished_checks_fail_after_restart(tmp_path):
    with make_client(tmp_path, [FakeFns(captcha=True)]) as c:
        register(c)
        check_id = c.post("/api/checks", json={"query": INN}).json()["id"]
        wait_status(c, check_id, {"captcha"})
    with make_client(tmp_path, [FakeFns()]) as c:
        c.post("/login", data={"email": "a@example.com", "password": "password1"})
        data = c.get(f"/api/checks/{check_id}").json()
        assert data["status"] == "error" and "перезапуском" in data["error"]


def test_default_secret_key_refused_with_secure_cookie(tmp_path):
    with pytest.raises(RuntimeError):
        create_app(Settings(database_url=f"sqlite+aiosqlite:///{tmp_path}/t.db", secret_key="dev-secret",
                            cookie_secure=True), sources=[])


def test_load_env_file(tmp_path, monkeypatch):
    from app.config import load_env_file
    env = tmp_path / ".env"
    env.write_text('# комментарий\nBGT_A=1\nexport BGT_B="два"\nBGT_C=\nBGT_D=old\n', encoding="utf-8")
    monkeypatch.setenv("BGT_D", "keep")
    for k in ("BGT_A", "BGT_B", "BGT_C"):
        monkeypatch.delenv(k, raising=False)
    assert load_env_file(env) == 2
    import os
    assert (os.environ["BGT_A"], os.environ["BGT_B"], os.environ["BGT_D"]) == ("1", "два", "keep")
    assert "BGT_C" not in os.environ
    for k in ("BGT_A", "BGT_B"):
        monkeypatch.delenv(k)


def test_memory_broker_takes_one_answer():
    from app.captcha import MemoryCaptchaBroker

    async def scenario():
        broker = MemoryCaptchaBroker()
        task = asyncio.create_task(broker.ask(1, b"PNG", 5))
        await asyncio.sleep(0)
        assert await broker.image(1) == b"PNG"
        assert await broker.answer(1, "111") is True
        assert await broker.image(1) is None          # кабинет больше не покажет эту картинку
        assert await broker.answer(1, "222") is False  # второй ответ на ту же капчу не принят
        assert await task == "111"

    asyncio.run(scenario())
