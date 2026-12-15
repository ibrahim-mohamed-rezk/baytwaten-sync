"""Talks to our Laravel dashboard as a logged-in user — no backend changes needed.

- Search:  GET  /{locale}/dashboard/land_plots?q=<plot>&per_page=500   (full HTML page)
- Reserve: POST /{locale}/dashboard/land_plots/{id}/update-status      {"status": "reserved"}  (AJAX, JSON)
"""
import asyncio
import logging
import os
import re
from time import monotonic
from urllib.parse import unquote

import httpx
from bs4 import BeautifulSoup

from .parser import normalize


class NotConfigured(Exception):
    pass


class AuthError(Exception):
    pass


def _env(key: str, default: str = "") -> str:
    return os.environ.get(key, default).strip()


def is_configured() -> bool:
    return bool(_env("DASHBOARD_BASE_URL") and (
        (_env("DASHBOARD_EMAIL") and _env("DASHBOARD_PASSWORD")) or _env("DASHBOARD_COOKIE")))


def _prefix() -> str:
    return f"/{_env('DASHBOARD_LOCALE', 'ar')}/dashboard"


_client: httpx.AsyncClient | None = None
_csrf: str | None = None
_zones: list[dict] | None = None
_zones_at = 0.0


def _get_client() -> httpx.AsyncClient:
    global _client
    if not is_configured():
        raise NotConfigured("بيانات الدخول على الداشبورد مش متظبطة في .env")
    if _client is None:
        headers = {"User-Agent": "Mozilla/5.0 (baytwaten-sync)"}
        if cookie := _env("DASHBOARD_COOKIE"):
            headers["Cookie"] = cookie
        _client = httpx.AsyncClient(base_url=_env("DASHBOARD_BASE_URL"), headers=headers,
                                    follow_redirects=True, timeout=30)
    return _client


def _is_login_page(resp: httpx.Response) -> bool:
    return resp.status_code in (401, 419) or "login" in resp.url.path


def _extract_csrf(html: str) -> str | None:
    soup = BeautifulSoup(html, "html.parser")
    meta = soup.find("meta", attrs={"name": "csrf-token"})
    if meta and meta.get("content"):
        return meta["content"]
    inp = soup.find("input", attrs={"name": "_token"})
    return inp.get("value") if inp else None


async def login() -> None:
    """Log in with email/password (Laravel form login). Skipped when using a pasted cookie."""
    global _csrf
    email, password = _env("DASHBOARD_EMAIL"), _env("DASHBOARD_PASSWORD")
    if not (email and password):
        raise AuthError("الكوكي انتهت. حدّث DASHBOARD_COOKIE في .env، أو حط الإيميل والباسورد")
    c = _get_client()
    login_path = _env("DASHBOARD_LOGIN_PATH", "/dashboard/login")
    page = await c.get(login_path)
    token = _extract_csrf(page.text)
    if not token:
        raise AuthError(f"مش لاقي فورم تسجيل الدخول على {login_path}")
    resp = await c.post(login_path, data={
        "_token": token, _env("DASHBOARD_LOGIN_FIELD", "email"): email,
        "password": password, "remember": "on",
    })
    if _is_login_page(resp):
        raise AuthError("تسجيل الدخول على الداشبورد فشل. اتأكد من الإيميل والباسورد")
    _csrf = _extract_csrf(resp.text)


async def _request(method: str, url: str, **kw) -> httpx.Response:
    """Send a request; if the session expired, log in again and retry once."""
    c = _get_client()
    resp = await c.request(method, url, **kw)
    if _is_login_page(resp):
        await login()
        if "headers" in kw:
            kw["headers"] = {**kw["headers"], **_ajax_headers()}
        resp = await c.request(method, url, **kw)
        if _is_login_page(resp):
            raise AuthError("الداشبورد رافض الدخول حتى بعد تسجيل الدخول")
    resp.raise_for_status()
    return resp


# ---------- search (HTML page) ----------

COLUMNS = {  # normalized header text -> field
    "#": "row_id", "رقم القطعه": "plot", "المرحله": "phase", "الموقع": "city",
    "المنطقه": "region", "المجاوره": "neighborhood", "المساحه": "area", "الحاله": "status",
    "تاريخ الحجز": "reserved_at",
}
PLOT_URL = re.compile(r"land_plots/(\d+)(?:/|\b)")


def _number(s: str) -> float | None:
    m = re.search(r"\d+(?:\.\d+)?", s.replace(",", ""))
    return float(m.group()) if m else None


def _status_of(cell) -> str:
    """The status cell is a dropdown — read the current value, not every option's text."""
    opt = cell.select_one("option[selected]")
    if opt:
        return opt.get("value") or opt.get_text(" ", strip=True)
    for el in cell.select("[data-status]"):
        return el["data-status"]
    btn = cell.select_one(".dropdown-toggle, button")
    return (btn or cell).get_text(" ", strip=True)


def classify_status(raw: str) -> str:
    s = normalize(raw)
    if "reserved" in s or "محجوز" in s:
        return "reserved"
    if "available" in s or "متاح" in s:
        return "available"
    return raw.strip() or "unknown"


def parse_plots_page(html: str) -> list[dict]:
    soup = BeautifulSoup(html, "html.parser")
    out = []
    for table in soup.find_all("table"):
        heads = [normalize(th.get_text(" ", strip=True)) for th in table.select("thead th")]
        idx = {}
        for i, h in enumerate(heads):  # "المساحة (م²)" -> "المساحه م²" still counts as المساحه
            key = next((k for k in COLUMNS if h == k or h.startswith(k + " ")), None)
            if key and COLUMNS[key] not in idx:
                idx[COLUMNS[key]] = i
        if "plot" not in idx:
            continue
        for tr in table.select("tbody tr"):
            tds = tr.find_all("td", recursive=False)
            if len(tds) < len(heads):
                continue
            cell = lambda f: tds[idx[f]] if f in idx else None  # noqa: E731
            text = lambda f: cell(f).get_text(" ", strip=True) if cell(f) else ""  # noqa: E731
            m = PLOT_URL.search(str(tr))
            plot_id = m.group(1) if m else (re.sub(r"\D", "", text("row_id")) or None)
            if not plot_id:
                continue
            out.append({
                "id": plot_id, "plot": text("plot"), "phase": text("phase"), "city": text("city"),
                "region": text("region"), "neighborhood": text("neighborhood"),
                "area": _number(text("area")),
                "status": classify_status(_status_of(cell("status"))) if cell("status") else "unknown",
                "reserved_at": text("reserved_at").strip("—- ") or None,  # "2026-10-28 02:03 PM"
            })
    return out


PER_PAGE = 500  # the dashboard accepts up to 1000; anything above silently falls back to 50
MAX_PAGES = 20


async def _get_page(q: str, page: int, per_page: int, **filters) -> list[dict]:
    global _csrf
    resp = await _request("GET", f"{_prefix()}/land_plots",
                          params={"q": q, "per_page": per_page, "page": page, **filters})
    _csrf = _extract_csrf(resp.text) or _csrf
    return parse_plots_page(resp.text)


async def _all_pages(q: str, **filters) -> list[dict]:
    return (await _all_pages_info(q, **filters))[0]


async def _all_pages_info(q: str, **filters) -> tuple[list[dict], bool]:
    """Every page of a list, and whether it stopped at MAX_PAGES with more left (the result is cut off)."""
    out: dict[str, dict] = {}
    for page in range(1, MAX_PAGES + 1):
        rows = await _get_page(q, page, PER_PAGE, **filters)
        new = {r["id"]: r for r in rows if r["id"] not in out}
        out.update(new)
        if len(rows) < PER_PAGE or not new:
            return list(out.values()), False
    logging.getLogger("dashboard").warning("list %r %s: stopped after %d pages", q, filters, MAX_PAGES)
    return list(out.values()), True


async def zones() -> list[dict]:
    global _zones, _zones_at
    if _zones is None or monotonic() - _zones_at >= 3600:
        resp = await _request("GET", f"{_prefix()}/land_plots",
                              params={"q": "0", "per_page": 1, "page": 1})
        soup = BeautifulSoup(resp.text, "html.parser")
        _zones = [{"id": opt["value"], "label": opt.get_text(" ", strip=True)}
                  for opt in soup.select('select[name="zone_id"] option') if opt.get("value")]
        _zones_at = monotonic()
    return _zones


async def plot_ref(dashboard_id: str) -> tuple[str, str | None] | None:
    try:
        resp = await _request("GET", f"{_prefix()}/land_plots/{dashboard_id}/edit")
    except httpx.HTTPStatusError as e:
        if e.response.status_code == 404:
            return None
        raise
    soup = BeautifulSoup(resp.text, "html.parser")
    inp = soup.select_one('input[name="plot_number"]')
    if inp is None:
        return None
    zone = soup.select_one('select[name="land_zone_id"] option[selected]')
    return inp.get("value", ""), (zone.get("value") or None) if zone else None


async def get_plot(dashboard_id: str) -> dict | None:
    ref = await plot_ref(dashboard_id)
    if ref is None:
        return None
    number, zone_id = ref
    return next((c for c in await search(number, zone_id=zone_id) if c["id"] == dashboard_id), None)


async def search(plot_number: str, zone_id: str | None = None) -> list[dict]:
    """All rows whose plot number contains `plot_number`, across every page.

    q is a substring search over all cities, so a short number has many hits (q=10 -> 655 rows). One page
    of 500 used to drop السادات "C10" and report it as not found.
    """
    return await _all_pages(plot_number, **({"zone_id": zone_id} if zone_id else {}))


_ZONE_CITY = re.compile(r"\(([^()]*)\)\s*$")  # zone labels are "region (city)"


SHORT_NUMBER = 3  # a number this short matches thousands of plots in a global search: go to the city's zones first


async def search_in_city(plot_number: str, city: str) -> list[dict]:
    """search(), but a short number (q=1 matches >10000 plots across every city) gets cut off at MAX_PAGES and can
    miss the very plot we want (2026-12-15: 248 old rows, numbers of 1-3 digits). Those read the city's zones one by
    one instead, each a small list; a longer number does so only when its global search was cut off.
    Rows of other cities are left out in that case; a city with no known zone, or none of its zones holding the
    number, keeps the global search."""
    key = normalize(city or "")
    city_zones = [z for z in await zones() if (m := _ZONE_CITY.search(z["label"])) and normalize(m[1]) == key] \
        if key else []
    if not (city_zones and len(plot_number.strip()) <= SHORT_NUMBER):
        rows, cut = await _all_pages_info(plot_number)
        if not (cut and city_zones):
            return rows
    merged: dict[str, dict] = {}
    for z in city_zones:
        merged.update({r["id"]: r for r in await search(plot_number, zone_id=z["id"])})
    if not merged and len(plot_number.strip()) <= SHORT_NUMBER:  # nothing in the city's zones: the global search,
        return await search(plot_number)                          # in case a plot has no zone
    return list(merged.values())


async def reserved_on(day: str) -> list[dict]:
    """Every plot the dashboard says was reserved on `day` (YYYY-MM-DD), by anyone: its own date filter."""
    return await _all_pages("", status="reserved", reserved_from=day, reserved_to=day)


ZONE_CONCURRENCY = 3


async def all_plots() -> list[dict]:
    """Read up to three zones at a time, deduplicating by plot id."""
    semaphore = asyncio.Semaphore(ZONE_CONCURRENCY)

    async def read(zone):
        async with semaphore:
            for attempt in range(3):
                try:
                    return await _all_pages("", zone_id=zone['id'])
                except (httpx.TransportError, httpx.HTTPStatusError):
                    if attempt == 2:
                        raise
                    await asyncio.sleep(3 * (attempt + 1))

    batches = await asyncio.gather(*(read(zone) for zone in await zones()))
    return list({row['id']: row for rows in batches for row in rows}.values())


# ---------- reserve (AJAX) ----------

def _ajax_headers() -> dict:
    h = {"Accept": "application/json", "X-Requested-With": "XMLHttpRequest",
         "Referer": f"{_env('DASHBOARD_BASE_URL')}{_prefix()}/land_plots"}
    if _csrf:
        h["X-CSRF-TOKEN"] = _csrf
    if _client and (xsrf := _client.cookies.get("XSRF-TOKEN")):
        h["X-XSRF-TOKEN"] = unquote(xsrf)
    return h


async def reserve(dashboard_id) -> dict:
    return await set_status(dashboard_id, "reserved")


async def set_status(dashboard_id, status: str) -> dict:
    if status not in {"available", "reserved"}:
        raise ValueError("Unsupported dashboard status")
    if not _csrf:
        await _get_page("0", 1, 1)  # any page load gives us the CSRF token
    resp = await _request(_env("DASHBOARD_UPDATE_METHOD", "POST"),
                          f"{_prefix()}/land_plots/{dashboard_id}/update-status",
                          json={"status": status}, headers=_ajax_headers())
    body = resp.json()
    if not body.get("success") or (body.get("plot") or {}).get("status") != status:
        raise RuntimeError("الداشبورد مأكدتش الحجز: " + str(body.get("message") or body)[:200])
    return body["plot"]


# ---------- matching ----------

# "163" | "163 5" (from "163-5") | "163a" | "ca23" (letters first, العاشر من رمضان) | "35 1 1" (السادات
# الحى المتميز: number, المجاورة, then a sub-plot nobody names; the area tells those apart).
# A digit suffix needs a separator, so "1635" stays one number. Letters on both sides don't parse.
PLOT_NO = re.compile(r"^(?:([^\W\d_]+)\s*)?(\d+)(?:\s*([^\W\d_]+)|\s+(\d+)(?:\s+\d+)?)?$")


def _split_plot(s: str | None) -> tuple[str, str | None] | None:
    m = PLOT_NO.match(normalize(s))  # no space-stripping: "163 5" must not become "1635"
    if not m or (m.group(1) and (m.group(3) or m.group(4))):
        return None
    return str(int(m.group(2))), m.group(1) or m.group(3) or m.group(4)


# Neighborhood codes in a block/region/المجاورة: Latin letters or digits after منطقة/المجاورة.
# Spaces are dropped, so "منطقة ( T I)" -> "ti", "الحى 24 -منطقة TJ" -> "tj", "المجاورة ٥" -> "5",
# "منطقة (CC) فيلات" -> "cc". A block can name two: "المجاورة 1- منطقة B" -> ["1", "b"].
# A number followed by فدان is a size, not a code: المنيا الجديدة "منطقة 1360 فدان بالامتداد", أسوان "منطقة 350 فدان".
CODE = re.compile(r"(?:منطقه|مجاوره)\s+([a-z0-9]+(?:\s+[a-z0-9]+)*)\b(?!\s*فدان)")

# أسيوط الجديدة: Telegram writes the neighborhood as a word ("المجاورة الرابعة") and the district as
# "الحى السادس مجاورة (4-5)"; madinty has "37-4" in "الحى السادس - المجاورة 4 - 5".
_ORDINALS = {"اول": "1", "اولي": "1", "ثاني": "2", "ثانيه": "2", "ثالث": "3", "ثالثه": "3", "رابع": "4",
             "رابعه": "4", "خامس": "5", "خامسه": "5", "سادس": "6", "سادسه": "6", "سابع": "7", "سابعه": "7",
             "ثامن": "8", "ثامنه": "8", "تاسع": "9", "تاسعه": "9", "عاشر": "10", "عاشره": "10"}
_AREA_WORD = re.compile(r"(?<!\S)(?:ال)?(منطقه|مجاوره)(?:\s+ال(\S+))?")


def _key(s: str | None) -> str:
    """normalize(), plus "المجاورة الرابعة" == "مجاورة 4": drops ال before مجاورة/منطقة and turns an ordinal
    word right after them into its digit. Other words ("الحى السادس") stay as they are."""
    def sub(m):
        word = _ORDINALS.get(m.group(2) or "")
        return m.group(1) + (" " + word if word else (" ال" + m.group(2) if m.group(2) else ""))
    return _AREA_WORD.sub(sub, normalize(s))


def _codes(s: str | None) -> list[str]:
    return [c.replace(" ", "") for c in CODE.findall(_key(s))]


# Blocks that stand for a neighborhood code Telegram never writes. أكتوبر الجديدة منطقة عمرانى 2: madinty has
# 131A and 131B with the same area and region (المجاورة A / B). The channel writes A's block as
# "منطقة عمرانى 2 - الحى الثانى" and B's as "منطقة عمرانى 2 جنوب طريق الواحات". On 2026-12-14 all 788 matches
# the area decided agreed; only manual picks disagreed, and 10 of those linked two messages to one plot.
_BLOCK_CODES = {
    ("أكتوبر الجديدة", "منطقة عمرانى 2 - الحى الثانى"): "a",
    ("أكتوبر الجديدة", "منطقة عمرانى 2 جنوب طريق الواحات"): "b",
}
BLOCK_CODES = {(normalize(city), _key(block)): code for (city, block), code in _BLOCK_CODES.items()}


def block_codes(plot: dict) -> set[str]:
    """The neighborhood codes Telegram's block names, written out or implied (BLOCK_CODES)."""
    hint = BLOCK_CODES.get((normalize(plot.get("city")), _key(plot.get("block"))))
    codes = set(_codes(plot.get("block"))) or ({hint} if hint else set())
    # أسيوط الجديدة "المجاورة الرابعة A" = "مجاوره 4 a": neighborhood 4, sub-area A (madinty 151A, المجاورة A, region
    # "... المجاورة الرابعة ..."). A digit followed by letters names both; spaced letters ("( T I)") stay one code.
    for c in CODE.findall(_key(plot.get("block"))):
        m = re.fullmatch(r"(\d+)\s+([a-z]+)", c)
        if m:
            codes |= set(m.groups())
    return codes


def _code(s: str | None) -> str | None:
    codes = _codes(s)
    return codes[-1] if codes else None


def same_plot_number(dash_plot: str, tg_plot: str, tg_block: str | None = None) -> bool:
    """Some cities keep the neighborhood in the plot number ("163-5", "163A", "TI38") while Telegram sends
    the bare number and puts the neighborhood in المربع ("المجاورة 5", "منطقة ( T I)"). The dashboard
    suffix must then equal the block's last token or one of its neighborhood codes; a different neighborhood never
    matches."""
    a, b = _split_plot(dash_plot), _split_plot(tg_plot)
    if not (a and b):
        return normalize(dash_plot) == normalize(tg_plot)
    if a[0] != b[0]:
        return False
    if a[1] == b[1]:
        return True
    block = _key(tg_block).split()
    return b[1] is None and a[1] in {block[-1] if block else None, *_codes(tg_block)} - {None}


def _neighborhood(c: dict) -> str | None:
    """A dashboard row's neighborhood code: from the plot number, else المجاورة, else the region."""
    split = _split_plot(c["plot"])
    return (split and split[1]) or _code(c.get("neighborhood")) or _code(c.get("region"))

def area_matches(c: dict, plot: dict) -> bool:
    """Telegram rounds the area (594 vs 594.20), so < 1 m². Unknown on either side doesn't count against it."""
    return not (c.get("area") and plot.get("area")) or abs(c["area"] - plot["area"]) < 1


def match(plot: dict, candidates: list[dict], region_alias: str | None = None) -> tuple[list[dict], bool]:
    """Narrow search results down to the plot from the Telegram message.

    Returns (candidates, confident). Confident = city, region, plot number (with neighborhood) and area all
    agree (Telegram 🏙 = الموقع, 🏘 = المنطقة). Area also breaks ties (Telegram rounds: 594 vs 594.20).
    The region may also equal whole " - " parts of the block: 🏘 "المحور المركزى" with block
    "المحور المركزى الثانى - منطقة D" is the dashboard's "المحور المركزى الثانى", and block
    "منطقة 350 فدان - جنوب الحى السياحى - منطقة (2)" holds "جنوب الحى السياحى - منطقة (٢)". Exact match only, no prefix guessing.
    A row whose neighborhood code contradicts Telegram's (TJ vs "منطقة ( T I)") is never a candidate,
    not even as a suggestion.
    """
    block = plot.get("block") or ""
    tg_split = _split_plot(plot["plot"])
    tg_codes = {tg_split[1]} if tg_split and tg_split[1] else block_codes(plot)
    same = [c for c in candidates
            if same_number_loose(c["plot"], plot["plot"], block)
            and normalize(c["city"]) == normalize(plot["city"])
            and not (tg_codes and _neighborhood(c) not in (None, *tg_codes))]
    by_region = [c for c in same if region_ok(c["region"], plot, region_alias)]
    pool = by_region or same
    if len(pool) > 1 and plot.get("area"):
        pool = [c for c in pool if c.get("area") and abs(c["area"] - plot["area"]) < 1] or pool
    if len(pool) != 1 or not by_region:
        return pool, False
    c = pool[0]
    if not same_plot_number(c["plot"], plot["plot"], block):  # suffix guessed: only the area can pick it
        return pool, bool(c.get("area") and plot.get("area")) and abs(c["area"] - plot["area"]) < 1
    return pool, area_matches(c, plot)


def same_number_loose(dash_plot: str, tg_plot: str, tg_block: str | None = None) -> bool:
    """same_plot_number(), or: Telegram names no neighborhood at all (bare "330", block without a code) and the
    dashboard number has a suffix ("330A", "330B"). أكتوبر الجديدة does that; match() then needs the area to pick."""
    if same_plot_number(dash_plot, tg_plot, tg_block):
        return True
    a, b = _split_plot(dash_plot), _split_plot(tg_plot)
    return bool(a and b and a[0] == b[0] and a[1] and b[1] is None and not _codes(tg_block))


def region_ok(region: str | None, plot: dict, region_alias: str | None = None) -> bool:
    """The dashboard region equals 🏘, a run of whole " - " parts of the block, or the alias; or each of its own
    " - " parts is one of those: أكتوبر الجديدة "منطقة عمرانى 2 جنوب طريق الواحات - الحي الثاني" = 🏘 + the block's
    "الحى الثانى". Exact (normalized) comparisons only, no prefix guessing."""
    parts = re.split(r"\s+[-–]\s+", plot.get("block") or "")
    wanted = {_key(plot.get("sector"))} | {_key(" ".join(parts[i:j]))
                                           for i in range(len(parts)) for j in range(i + 1, len(parts) + 1)}
    if region_alias:
        wanted.add(_key(region_alias))
    wanted -= {""}
    own = [_key(p) for p in re.split(r"\s+[-–]\s+", region or "")]
    if _key(region) in wanted or (len(own) > 1 and all(p in wanted for p in own)):
        return True
    # القاهرة الجديدة: madinty "الحى الرابع منطقة بيت وطن E" = 🏘 "الحى الرابع منطقة بيت وطن" + the block's own code
    # "الحى الرابع - منطقة (E)". Only a code the block names; a different letter is a different region.
    # دمياط الجديدة: madinty "منطقة غرب المدينة (E)" for block "غرب المدينة - منطقة ( E )": a leading منطقة may wrap them.
    head, _, tail = _key(region).rpartition(" ")
    return bool(head) and tail in block_codes(plot) and (head in wanted or head.removeprefix("منطقه ") in wanted)
