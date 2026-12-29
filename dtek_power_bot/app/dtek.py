"""Клієнт сайтів ДТЕК через справжній браузер (Playwright Chromium).

Сайти ДТЕК стоять за антибот-захистом, тому прямі HTTP-запити блокуються.
Ми відкриваємо сторінку /ua/shutdowns у headless Chromium і робимо ті самі
AJAX-запити (/ua/ajax), що й сама сторінка: з її cookies та CSRF-токеном.
"""
from __future__ import annotations

import asyncio
import html
import json
import logging
import os
import re
import signal
import time

from playwright.async_api import Browser, BrowserContext, Page, async_playwright

log = logging.getLogger("dtek")

REGIONS = {
    # Сайт КЕМ (місто Київ) не має населених пунктів: лише список вулиць, і будинки шукаються за вулицею
    "kem": {"name": "Київ", "full": "ДТЕК Київські електромережі", "url": "https://www.dtek-kem.com.ua",
            "city": "м. Київ"},
    "krem": {"name": "Київська область", "full": "ДТЕК Київські регіональні електромережі", "url": "https://www.dtek-krem.com.ua",
             "example": "Бровари"},
    "dnem": {"name": "Дніпропетровська область", "full": "ДТЕК Дніпровські електромережі", "url": "https://www.dtek-dnem.com.ua",
             "example": "Павлоград"},
    "oem": {"name": "Одеська область", "full": "ДТЕК Одеські електромережі", "url": "https://www.dtek-oem.com.ua",
            "example": "Чорноморськ"},
}

# Повний перезапуск сторінки раз на стільки секунд (оновлює cookies і CSRF)
PAGE_MAX_AGE = 30 * 60
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36")
# Межа на одну спробу запиту разом із можливим перезавантаженням сторінки (goto 90 с + очікування 90 с + запит).
# Без неї завислий Chromium тримав замок регіону вічно, і з ним зависали перевірки, /now і розсилки.
ATTEMPT_TIMEOUT = 240
# Chromium за довгу роботу поступово роздувається (до ~1 ГБ за добу на сервері з 4 ГБ RAM — своп 100 %, HA зависав),
# тож раз на стільки секунд браузер перезапускається повністю, коли жоден інший регіон не робить запит.
BROWSER_MAX_AGE = 3 * 60 * 60
# Пауза між запитами до одного сайту: пачка з ~20 запитів за кілька секунд (аварійні роботи для всіх адрес)
# отримувала від антибота HTTP 403, після чого й сторінка не відкривалась
REQUEST_GAP = 1.5
# після HTTP 403 не повторювати одразу — антибот ще якийсь час відмовляє
BLOCKED_PAUSE = 30
# Оголошення у вікні на сторінці (#modal-attention), яке вважаємо оголошенням про екстрені відключення
NOTICE_RE = re.compile(r"(екстрен|аварійн)\w*\s+відключен", re.I)
NO_ANIMATIONS_CSS = "*, *::before, *::after { animation: none !important; transition: none !important; }"


class DtekError(Exception):
    pass


class DtekSite:
    def __init__(self, key: str, owner: "Dtek"):
        self.key = key
        self.base = REGIONS[key]["url"]
        self.owner = owner
        self.page: Page | None = None
        self.loaded_at = 0.0
        self.lock = asyncio.Lock()
        self.streets: dict[str, list[str]] = {}
        self.has_cities = key != "kem"
        self.names: dict[str, str] = {}
        self.csrf = ""
        self.blank = False
        self.last_request = 0.0
        # оголошення про екстрені відключення: текст ('' — немає) і коли перевірено (time.time(), 0 — ще ні)
        self.notice = ""
        self.notice_at = 0.0

    @property
    def ctx(self) -> BrowserContext:
        return self.owner.ctx

    def reset(self):
        """Після перезапуску браузера стара сторінка недійсна."""
        self.page = None
        self.loaded_at = 0.0
        self.blank = False

    async def _load(self):
        if self.page:
            try:
                await asyncio.wait_for(self.page.close(), 10)
            except Exception:  # noqa: BLE001
                pass
        self.page = await self.ctx.new_page()
        url = self.base + "/ua/shutdowns"
        log.info("[%s] відкриваю %s", self.key, url)
        await self.page.goto(url, wait_until="domcontentloaded", timeout=90_000)
        # антибот-перевірка може кілька секунд перенаправляти — чекаємо справжню сторінку (з CSRF-токеном).
        # Чекати DisconSchedule не можна: під час екстрених відключень (29.12.2026) ДТЕК прибирає зі сторінки
        # блок графіків разом із DisconSchedule, а /ua/ajax працює далі — бот щоразу впирався в 90 с.
        await self.page.wait_for_function(
            "() => !!document.querySelector('meta[name=\"csrf-token\"]') && document.readyState !== 'loading'",
            timeout=90_000,
        )
        # сторінка має нескінченні CSS-анімації: headless Chromium малює їх безперервно (~70 % CPU на сервері)
        await self.page.add_style_tag(content=NO_ANIMATIONS_CSS)
        info = await self.page.evaluate(
            "() => typeof DisconSchedule === 'undefined' ? null :"
            " ({streets: DisconSchedule.streets, names: (DisconSchedule.preset||{}).sch_names || {}})"
        )
        streets = (info or {}).get("streets") or {}
        if streets:
            self._set_streets(streets)
            self._save_streets()
        elif not self.streets:
            self._read_streets()
        if info and info.get("names"):
            self.names = info["names"]
        self.csrf = await self.page.evaluate(
            "() => (document.querySelector('meta[name=\"csrf-token\"]') || {}).content || ''")
        if not self.csrf:
            raise DtekError("на сторінці немає CSRF-токена")
        self._set_notice(await self.page.evaluate(
            "() => { const m = document.querySelector('#modal-attention'); return m ? m.textContent : ''; }"))
        if not info:
            log.info("[%s] на сторінці немає блоку графіків (екстрені відключення?), вулиці — зі збереженого списку",
                     self.key)
        self.blank = False
        self.loaded_at = time.monotonic()
        log.info("[%s] сторінка готова: %d населених пунктів", self.key, len(self.streets))

    def _set_notice(self, text: str):
        text = re.sub(r"\s+", " ", text or "").strip()
        text = re.sub(r"^Шановні клієнти!\s*", "", text)
        self.notice = text if NOTICE_RE.search(text) else ""
        self.notice_at = time.time()

    async def get_notice(self) -> str:
        """Оголошення про екстрені відключення з вікна на сторінці ('' — немає). Сторінка не відкривається в браузері:
        HTML береться HTTP-клієнтом браузера з cookie антибота (як запити /ua/ajax)."""
        async with self.lock:
            gen = await self.owner.alive()
            try:
                await asyncio.wait_for(self._fetch_notice(), ATTEMPT_TIMEOUT)
            except Exception as e:  # noqa: BLE001
                self.loaded_at = 0
                if isinstance(e, asyncio.TimeoutError) or not self.owner.connected():
                    await self.owner.restart(f"[{self.key}] браузер не відповідає", gen)
                raise DtekError(str(e) or "немає відповіді") from e
        return self.notice

    async def _fetch_notice(self):
        if self.stale():
            await self._load()  # заодно прочитає й оголошення
            return
        wait = self.last_request + REQUEST_GAP - time.monotonic()
        if wait > 0:
            await asyncio.sleep(wait)
        self.last_request = time.monotonic()
        r = await self.ctx.request.get(self.base + "/ua/shutdowns", timeout=60_000,
                                       headers={"Referer": self.base + "/ua"})
        if r.status != 200:
            raise DtekError(f"HTTP {r.status}")
        page = await r.text()
        if 'name="csrf-token"' not in page:
            raise DtekError("антибот віддав іншу сторінку")
        i = page.find('id="modal-attention"')
        chunk = ""
        if i >= 0:
            chunk = page[i:i + 20000]
            ends = [e for e in (chunk.find("modal__footerDecor"), chunk.find("<section")) if e > 0]
            chunk = re.sub(r"<[^>]*$", "", chunk[:min(ends)] if ends else chunk)
            chunk = re.sub(r"<(script|style|svg)\b.*?</\1>", " ", chunk, flags=re.S | re.I)
            chunk = html.unescape(re.sub(r"<[^>]+>", " ", chunk.split(">", 1)[-1]))
        self._set_notice(chunk)

    def _set_streets(self, streets):
        if isinstance(streets, list):
            # Київ: замість {населений пункт: [вулиці]} сайт віддає просто [вулиці]
            self.has_cities = False
            self.streets = {REGIONS[self.key].get("city", "—"): streets}
        else:
            self.has_cities = True
            self.streets = streets

    def _cache_file(self):
        return os.path.join(self.owner.cache_dir, f"streets_{self.key}.json") if self.owner.cache_dir else None

    def _save_streets(self):
        """Список вулиць зберігається на диск: коли ДТЕК прибирає блок графіків зі сторінки, беремо його звідси."""
        path = self._cache_file()
        if not path:
            return
        try:
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"has_cities": self.has_cities, "streets": self.streets, "names": self.names},
                          f, ensure_ascii=False)
            os.replace(tmp, path)
        except OSError as e:
            log.warning("[%s] не вдалося зберегти список вулиць: %s", self.key, e)

    def _read_streets(self):
        path = self._cache_file()
        if not path or not os.path.exists(path):
            return
        try:
            with open(path, encoding="utf-8") as f:
                d = json.load(f)
            self.has_cities = d.get("has_cities", self.key != "kem")
            self.streets = d.get("streets") or {}
            self.names = self.names or d.get("names") or {}
        except (OSError, ValueError) as e:
            log.warning("[%s] не вдалося прочитати збережений список вулиць: %s", self.key, e)

    def stale(self) -> bool:
        """Сторінку треба (пере)завантажити. loaded_at = 0 — «завантажити заново» окремою перевіркою:
        time.monotonic() рахується від увімкнення сервера, і перші 30 хв після його перезавантаження
        умова «monotonic − 0 > PAGE_MAX_AGE» не спрацьовувала — бот слав запити з порожнім CSRF і отримував HTTP 400."""
        return (not self.page or self.page.is_closed() or not self.loaded_at
                or time.monotonic() - self.loaded_at > PAGE_MAX_AGE)

    async def _ensure(self):
        if self.stale():
            await self._load()

    async def _attempt(self, params: list[tuple[str, str]]) -> dict:
        await self._ensure()
        data = await self._request(params)
        if not self.blank:
            # cookie антибота й CSRF уже є — відкрита сторінка ДТЕК лише марно вантажить процесор
            # (~50 % ядра навіть без анімацій), тож запити далі йдуть без неї, а сторінка — about:blank
            try:
                await self.page.goto("about:blank", timeout=15_000)
                self.blank = True
            except Exception as e:  # noqa: BLE001 — дані вже є, сторінку прибере наступне перезавантаження
                log.warning("[%s] не вдалося закрити сторінку ДТЕК: %s", self.key, e)
        return data

    async def _ajax(self, params: list[tuple[str, str]]) -> dict:
        async with self.lock:
            for attempt in (1, 2):
                gen = await self.owner.alive()
                try:
                    return await asyncio.wait_for(self._attempt(params), ATTEMPT_TIMEOUT)
                except Exception as e:  # noqa: BLE001
                    hung = isinstance(e, asyncio.TimeoutError)
                    log.warning("[%s] запит не вдався (спроба %d): %s", self.key, attempt,
                                f"немає відповіді {ATTEMPT_TIMEOUT} с" if hung else e)
                    self.loaded_at = 0  # наступна спроба перезавантажить сторінку
                    if hung or not self.owner.connected():
                        await self.owner.restart(f"[{self.key}] браузер не відповідає", gen)
                    if attempt == 2:
                        raise DtekError(f"немає відповіді {ATTEMPT_TIMEOUT} с" if hung else str(e)) from e
                    await asyncio.sleep(BLOCKED_PAUSE if "HTTP 403" in str(e) else 3)

    async def _request(self, params: list[tuple[str, str]]) -> dict:
        """Той самий POST /ua/ajax, що робить сторінка, але через HTTP-клієнт браузера (cookie контексту)."""
        wait = self.last_request + REQUEST_GAP - time.monotonic()
        if wait > 0:
            await asyncio.sleep(wait)
        self.last_request = time.monotonic()
        r = await self.ctx.request.post(
            self.base + "/ua/ajax", form=dict(params), timeout=30_000,
            headers={"X-Requested-With": "XMLHttpRequest", "X-CSRF-Token": self.csrf,
                     "Referer": self.base + "/ua/shutdowns", "Origin": self.base})
        if r.status != 200:
            raise DtekError(f"HTTP {r.status}")
        try:
            data = json.loads(await r.text())
        except ValueError as e:  # антибот віддав HTML замість JSON
            raise DtekError("не JSON") from e
        if not data.get("result"):
            raise DtekError("result=false")
        return data

    async def get_fact(self) -> dict:
        """Актуальний графік (fact) для всіх черг. Стара дата змушує сайт віддати повні дані."""
        data = await self._ajax([("method", "checkDisconUpdate"), ("update", "01.01.2000 00:00")])
        fact = data.get("fact") or {}
        preset = data.get("preset") or {}
        if preset.get("sch_names"):
            self.names = preset["sch_names"]
        return fact

    async def get_streets(self, required: bool = True) -> dict[str, list[str]]:
        async with self.lock:
            gen = await self.owner.alive()
            if self.stale():
                try:
                    await asyncio.wait_for(self._load(), ATTEMPT_TIMEOUT)
                except Exception as e:  # noqa: BLE001
                    self.loaded_at = 0
                    if isinstance(e, asyncio.TimeoutError) or not self.owner.connected():
                        await self.owner.restart(f"[{self.key}] браузер не відповідає", gen)
                    if not self.streets and required:
                        raise DtekError(str(e) or "немає відповіді") from e
                    log.warning("[%s] сторінку не оновлено, беру збережені вулиці: %s", self.key, e)
        if not self.streets and required:
            raise DtekError("сайт ДТЕК зараз не показує список вулиць")
        return self.streets

    async def get_houses(self, city: str, street: str) -> dict:
        """Будинки вулиці: {номер: {sub_type_reason: [черги], sub_type, start_date, end_date, ...}}."""
        # вулиці тут не потрібні (has_cities відомий і без них), тож порожній список не заважає
        await self.get_streets(required=False)  # сторінка має бути завантажена, щоб знати, чи є на сайті поле «населений пункт»
        fields = ([("city", city)] if self.has_cities else []) + [("street", street), ("updateFact", "01.01.2000 00:00")]
        params = [("method", "getHomeNum")]
        for i, (n, v) in enumerate(fields):
            params += [(f"data[{i}][name]", n), (f"data[{i}][value]", v)]
        data = await self._ajax(params)
        houses = data.get("data") or {}
        return houses if isinstance(houses, dict) else {}


class Dtek:
    """Один браузер на всі регіони, по сторінці на регіон (відкривається, лише коли потрібна)."""

    def __init__(self, cache_dir=None):
        self.cache_dir = str(cache_dir) if cache_dir else None
        self._pw = None
        self.browser: Browser | None = None
        self.ctx: BrowserContext | None = None
        self.sites: dict[str, DtekSite] = {}
        self._restart_lock = asyncio.Lock()
        self.restarts = 0
        self.started_at = 0.0

    def connected(self) -> bool:
        return bool(self.browser and self.browser.is_connected())

    async def start(self):
        if not self._pw:
            self._pw = await async_playwright().start()
        self.browser = await self._pw.chromium.launch(
            headless=True,
            args=["--disable-dev-shm-usage", "--disable-blink-features=AutomationControlled"],
        )
        self.ctx = await self.browser.new_context(
            user_agent=UA, locale="uk-UA", timezone_id="Europe/Kyiv",
            viewport={"width": 1280, "height": 900},
        )
        # картинки, шрифти й відео не потрібні — менше навантаження на сервер
        await self.ctx.route(
            "**/*",
            lambda route: route.abort() if route.request.resource_type in ("image", "font", "media")
            else route.continue_(),
        )
        self.started_at = time.monotonic()

    async def alive(self) -> int:
        """Перед запитом: якщо браузер упав — запустити. Повертає номер запуску (для restart)."""
        if not self.connected():
            await self.restart("браузер закрито", self.restarts)
        elif (time.monotonic() - self.started_at > BROWSER_MAX_AGE
              and sum(s.lock.locked() for s in self.sites.values()) <= 1):
            # викликається під замком свого регіону: «<= 1» — інші регіони зараз нічого не запитують
            await self.restart(f"планово (працював понад {BROWSER_MAX_AGE // 3600} год, "
                               f"Chromium займав {_chromium_rss_mb()} МБ)", self.restarts)
        return self.restarts

    async def restart(self, why: str, seen: int | None = None):
        """Завислий або впалий Chromium: закрити й запустити заново (сторінки всіх регіонів відкриються наново).
        seen — номер запуску, з яким працював запит; якщо інший регіон уже перезапустив браузер, вдруге не треба."""
        async with self._restart_lock:
            if seen is not None and seen != self.restarts and self.connected():
                return
            log.warning("перезапускаю браузер: %s", why)
            old = self.browser
            self.browser = self.ctx = None
            for site in self.sites.values():
                site.reset()
            if old:
                try:
                    await asyncio.wait_for(old.close(), 15)
                except Exception:  # noqa: BLE001
                    pass
            # якщо старий Chromium не закрився, його процеси лишаються й тримають пам'ять — добиваємо
            killed = _kill_chromium()
            if killed:
                log.warning("примусово завершено %d процесів старого Chromium", killed)
            try:
                await asyncio.wait_for(self.start(), 60)
            except Exception as e:  # noqa: BLE001 — наступний запит спробує ще раз
                log.error("браузер не запустився: %s", e)
                self.browser = self.ctx = None
            self.restarts += 1

    def site(self, key: str) -> DtekSite:
        if key not in self.sites:
            self.sites[key] = DtekSite(key, self)
        return self.sites[key]

    async def stop(self):
        try:
            if self.browser:
                await self.browser.close()
        finally:
            if self._pw:
                await self._pw.stop()


def _chromium_pids() -> list[int]:
    """Процеси Chromium у контейнері бота (інших браузерів тут немає)."""
    pids = []
    for d in os.listdir("/proc"):
        if not d.isdigit() or int(d) == os.getpid():
            continue
        try:
            with open(f"/proc/{d}/cmdline", "rb") as f:
                cmd = f.read().split(bytes(1), 1)[0]
        except OSError:
            continue
        name = os.path.basename(cmd).lower()
        if b"chrom" in name or b"headless_shell" in name:
            pids.append(int(d))
    return pids


def _chromium_rss_mb() -> int:
    total = 0
    for pid in _chromium_pids():
        try:
            with open(f"/proc/{pid}/status") as f:
                for line in f:
                    if line.startswith("VmRSS:"):
                        total += int(line.split()[1])
                        break
        except OSError:
            pass
    return total // 1024


def _kill_chromium() -> int:
    n = 0
    for pid in _chromium_pids():
        try:
            os.kill(pid, signal.SIGKILL)
            n += 1
        except OSError:
            pass
    return n
