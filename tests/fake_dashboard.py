"""Mock of our Laravel dashboard for local testing (form login, HTML search page, AJAX update-status).

Run:  python -m uvicorn tests.fake_dashboard:app --port 9900
Then in .env: DASHBOARD_BASE_URL=http://127.0.0.1:9900  DASHBOARD_LOGIN_PATH=/login  DASHBOARD_EMAIL=any  DASHBOARD_PASSWORD=pw
"""
from datetime import datetime, timezone
from html import escape

from fastapi import FastAPI, Request, Form
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse
app = FastAPI()
PLOTS = {
  "9700": dict(plot="964", phase="1", city="السادات", region="المحور المركزى", nb="", area=500, status="reserved"),
  "9414": dict(zone="1", plot="163", phase="المرحلة الحادية عشر", city="القاهره الجديده", region="الامتداد الجنوبى بالقرب من ديستركت 5", nb="", area=594.20, status="available"),
  "8905": dict(zone="2", plot="271", phase="المرحلة الأولى", city="العبور الجديدة", region="الحى 24 -منطقة TJ", nb="", area=500, status="available"),
  "7001": dict(zone="3", plot="38", phase="1", city="العبور الجديدة", region="الحى الرابع والعشرون منطقة TF", nb="", area=629, status="available"),
  "7002": dict(zone="4", plot="38", phase="1", city="السادات", region="المحور المركزى", nb="", area=500, status="reserved"),
  # two identical candidates -> ambiguous; one reserved plot only reachable through a region alias
  "8906": dict(zone="5", plot="500", phase="1", city="العبور الجديدة", region="الحى الخامس", nb="", area=400, status="reserved"),
  "8907": dict(zone="5", plot="500", phase="1", city="العبور الجديدة", region="الحى الخامس", nb="", area=400, status="reserved"),
  "8909": dict(zone="2", plot="777", phase="1", city="العبور الجديدة", region="الحى 24 -منطقة TJ", nb="", area=583.3, status="available"),
  "9500": dict(plot="880", phase="1", city="الشيخ زايد", region="الحى الأول", nb="", area=400, status="available"),
  "8908": dict(zone="2", plot="612", phase="1", city="العبور الجديدة", region="الحى 24 -منطقة TJ", nb="", area=500, status="reserved"),
}
SESS = "s3cret"; CSRF = "tok123"
POSTS: list[str] = []  # ids that received update-status, so tests can prove a check stayed read-only
def authed(req): return req.cookies.get("laravel_session") == SESS
@app.get("/login", response_class=HTMLResponse)
def login_page(): return f'<form method=post><input name="_token" value="{CSRF}"><input name=email><input name=password></form>'
@app.post("/login")
async def do_login(req: Request):
    f = await req.form(); password = f.get("password")
    if f.get("_token") != CSRF or password != "pw": return RedirectResponse("/login", 302)
    r = RedirectResponse("/ar/dashboard", 302); r.set_cookie("laravel_session", SESS); r.set_cookie("XSRF-TOKEN", "x%3Dy"); return r
@app.get("/ar/dashboard", response_class=HTMLResponse)
def home(req: Request): return "home" if authed(req) else RedirectResponse("/login", 302)
STATUS_AR = {"available": "متاح", "reserved": "محجوز"}
@app.get("/ar/dashboard/land_plots", response_class=HTMLResponse)
def plots(req: Request, q: str = "", per_page: int = 50, page: int = 1, status: str = "",
          reserved_from: str = "", reserved_to: str = "", zone_id: str = ""):
    if not authed(req): return RedirectResponse("/login", 302)
    day = lambda p: (p.get("at") or "")[:10]  # noqa: E731
    hits = [(i, p) for i, p in PLOTS.items() if q in p["plot"] and (not status or p["status"] == status)
            and (not zone_id or p.get("zone") == zone_id)
            and (not reserved_from or day(p) >= reserved_from) and (not reserved_to or day(p) <= reserved_to)]
    hits = hits[(page - 1) * per_page:page * per_page]
    zones = {p["zone"]: f'{p["region"]} ({p["city"]})' for p in PLOTS.values() if p.get("zone")}
    options = "".join(f'<option value="{i}">{escape(label)}</option>' for i, label in zones.items())
    rows = "".join(f'''<tr><td><input type=checkbox value="{i}"></td><td>{i}</td><td>{p["plot"]}</td><td><span>{p["phase"]}</span></td>
      <td>{p["city"]}</td><td>{p["region"]}</td><td>{p["nb"] or "—"}</td><td>m² {p["area"]:.2f}</td>
      <td><div class="dropdown"><button class="dropdown-toggle">{STATUS_AR[p["status"]]}</button><ul><li>متاح</li><li>محجوز</li><li>مباع</li></ul></div></td>
      <td>{p.get("at") or "—"}</td><td><a href="/ar/dashboard/land_plots/{i}/edit">تعديل</a></td></tr>''' for i, p in hits)
    return f'''<html><head><meta name="csrf-token" content="{CSRF}"></head><body><select name="zone_id"><option value="">All</option>{options}</select><table><thead><tr><th></th><th>#</th><th>رقم<br>القطعة</th><th>المرحلة</th>
      <th>الموقع</th><th>المنطقة</th><th>المجاورة</th><th>المساحة (م²)</th><th>الحالة</th><th>تاريخ الحجز</th><th>الإجراءات</th></tr></thead><tbody>{rows}</tbody></table></body></html>'''
@app.get("/ar/dashboard/land_plots/{pid}/edit", response_class=HTMLResponse)
def edit(pid: str, req: Request):
    if not authed(req): return RedirectResponse("/login", 302)
    if pid not in PLOTS: return HTMLResponse("Not found", 404)
    p = PLOTS[pid]
    zone = f'<option value="{p["zone"]}" selected>{escape(p["region"])}</option>' if p.get("zone") else ""
    return f'<form><input name="plot_number" value="{escape(p["plot"], quote=True)}"><select name="land_zone_id">{zone}</select></form>'
@app.post("/ar/dashboard/land_plots/{pid}/update-status")
async def upd(pid: str, req: Request):
    if not authed(req): return JSONResponse({"message": "Unauthenticated."}, 401)
    if req.headers.get("x-csrf-token") != CSRF: return JSONResponse({"message": "CSRF token mismatch."}, 419)
    POSTS.append(pid)
    PLOTS[pid]["status"] = (await req.json())["status"]
    PLOTS[pid]["at"] = datetime.now(timezone.utc).strftime("%Y-%m-%d %I:%M %p")  # تاريخ الحجز, UTC like madinty
    return {"success": True, "message": "تم التحديث بنجاح", "plot": {"id": int(pid), "status": PLOTS[pid]["status"]}}
