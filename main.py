import os, re, html, time, hashlib, secrets
from contextlib import asynccontextmanager
import asyncpg, httpx
from fastapi import FastAPI, Request, Form
from fastapi.responses import HTMLResponse, RedirectResponse
from starlette.middleware.sessions import SessionMiddleware

E = os.environ
TOKEN, CHAT, WH = E["BOT_TOKEN"], int(E["CHAT_ID"]), E["WEBHOOK_SECRET"]
BASE, OWNER_PW = E["BASE_URL"].rstrip("/"), E["OWNER_PASSWORD"]
db = None

SCHEMA = """
create table if not exists admins(id serial primary key, nick text unique, pw text, token text unique);
create table if not exists reports(id serial primary key, target_id bigint, target_name text, msg_id bigint,
 msg_text text, reason text, reporter text, admin_id int, status text default 'new', result text,
 handled_by text, created timestamptz default now());
create table if not exists warns(id serial primary key, user_id bigint, reason text, expires timestamptz);
"""

def h(s): return html.escape(str(s if s is not None else ""))
def hp(pw, salt): return hashlib.scrypt(pw.encode(), salt=salt.encode(), n=2**14, r=8, p=1).hex()

async def tg(method, **kw):
    async with httpx.AsyncClient(timeout=15) as c:
        return (await c.post(f"https://api.telegram.org/bot{TOKEN}/{method}", json=kw)).json()

@asynccontextmanager
async def life(app):
    global db
    db = await asyncpg.create_pool(E["DATABASE_URL"])
    await db.execute(SCHEMA)
    await tg("setWebhook", url=f"{BASE}/tg/{WH}", allowed_updates=["message"])
    yield

app = FastAPI(lifespan=life)
app.add_middleware(SessionMiddleware, secret_key=E["SECRET_KEY"], same_site="strict", https_only=True)

# ---------------- Telegram ----------------
@app.post("/tg/{s}")
async def hook(s: str, req: Request):
    if s != WH: return {}
    try: await on_msg((await req.json()).get("message"))
    except Exception as e: print("ERR", e)
    return {}

async def on_msg(m):
    if not m: return
    c, u = m["chat"], m["from"]
    if c["type"] != "private":
        if c["id"] != CHAT: await tg("leaveChat", chat_id=c["id"]); return
    else:
        st = (await tg("getChatMember", chat_id=CHAT, user_id=u["id"])).get("result", {}).get("status")
        if st not in ("creator", "administrator", "member", "restricted"): return  # только участники клана
    t = (m.get("text") or "").strip()
    if not re.match(r"(?i)^!репорт\b", t): return
    body = t[7:].strip()
    say = lambda x: tg("sendMessage", chat_id=c["id"], text=x, reply_parameters={"message_id": m["message_id"]})
    r = m.get("reply_to_message")
    if not r: return await say("Ответь на нарушающее сообщение так:\n!репорт\nПричина\n\nВ лс: перешли сообщение боту и ответь на него. Админа можно выбрать строкой «админ: ник».")
    am = re.search(r"(?i)админ[:\s]+@?(\S+)", body)
    adm = None
    if am:
        adm = await db.fetchval("select id from admins where lower(nick)=lower($1)", am.group(1))
        body = (body[:am.start()] + body[am.end():]).strip()
    if not body: return await say("Укажи причину, например:\n!репорт\nПорнографический контент")
    tid, name, mid = None, "скрыт", None
    if c["type"] == "private":
        fo = r.get("forward_origin") or {}
        su = fo.get("sender_user")
        if su: tid, name = su["id"], su.get("username") or su.get("first_name")
        else: name = fo.get("sender_user_name", "скрыт")
    else:
        tid, name, mid = r["from"]["id"], r["from"].get("username") or r["from"].get("first_name"), r["message_id"]
    txt = (r.get("text") or r.get("caption") or "[медиа]")[:500]
    await db.execute("insert into reports(target_id,target_name,msg_id,msg_text,reason,reporter,admin_id) values($1,$2,$3,$4,$5,$6,$7)",
                     tid, name, mid, txt, body[:300], u.get("username") or u.get("first_name"), adm)
    await say("✅ Репорт отправлен администраторам")

# ---------------- Web ----------------
CSS = """<meta name=viewport content="width=device-width,initial-scale=1"><style>
body{margin:0;font:16px system-ui;background:#111;color:#eee}a{color:#7ab7ff}
.p{max-width:900px;margin:auto;padding:16px}.row{display:block;padding:12px;margin:8px 0;background:#1c1c1c;border-radius:8px;color:#eee;text-decoration:none}
.new{border-left:4px solid #e5484d}.w{display:flex;min-height:100vh;flex-wrap:wrap}.l{flex:1 1 400px;padding:20px}
.rt{flex:0 0 300px;background:#1c1c1c;padding:20px}input,select,button{font:inherit;padding:8px;margin:4px 0;width:100%;box-sizing:border-box;border-radius:6px;border:1px solid #444;background:#222;color:#eee}
button{cursor:pointer;background:#2d5fd3;border:0}button.r{background:#c0392b}button.g{background:#444}.q{background:#222;padding:12px;border-radius:8px;white-space:pre-wrap}
</style>"""
def page(b): return HTMLResponse(f"<!doctype html><meta charset=utf-8>{CSS}{b}")
def login_form(action, title, nick=False):
    return page(f"<div class=p><h2>{h(title)}</h2><form method=post action='{action}'><input type=password name=pw placeholder=Пароль autofocus><button>Войти</button></form></div>")

def me(req):
    s = req.session
    return ("owner", None) if s.get("owner") else (("admin", s["aid"]) if s.get("aid") else (None, None))

async def can_see(req, r):
    role, aid = me(req)
    return role == "owner" or (role == "admin" and r["admin_id"] in (None, aid))

@app.get("/")
async def root(req: Request):
    return RedirectResponse("/panel" if me(req)[0] else "/owner")

@app.get("/owner")
async def owner(req: Request):
    if me(req)[0] != "owner": return login_form("/owner/login", "Вход владельца")
    rows = await db.fetch("select * from admins order by id")
    items = "".join(f"<div class=q>{h(a['nick'])}<br>Ссылка: <a href='/a/{a['token']}'>{BASE}/a/{a['token']}</a>"
                    f"<form method=post action=/owner/del><input type=hidden name=id value={a['id']}><button class=r>Удалить</button></form></div><br>" for a in rows)
    return page(f"<div class=p><h2>Владелец</h2><a href=/panel>Репорты →</a> · <a href=/logout>Выйти</a><h3>Новый админ</h3>"
                f"<form method=post action=/owner/admin><input name=nick placeholder=Ник required><input name=pw placeholder=Пароль required><button>Создать и получить ссылку</button></form><h3>Админы</h3>{items}</div>")

@app.post("/owner/login")
async def owner_login(req: Request, pw: str = Form()):
    if secrets.compare_digest(pw, OWNER_PW): req.session.clear(); req.session["owner"] = 1
    return RedirectResponse("/owner", 303)

@app.post("/owner/admin")
async def add_admin(req: Request, nick: str = Form(), pw: str = Form()):
    if me(req)[0] != "owner": return RedirectResponse("/owner", 303)
    await db.execute("insert into admins(nick,pw,token) values($1,$2,$3) on conflict do nothing", nick.strip(), hp(pw, nick.strip()), secrets.token_urlsafe(16))
    return RedirectResponse("/owner", 303)

@app.post("/owner/del")
async def del_admin(req: Request, id: int = Form()):
    if me(req)[0] == "owner": await db.execute("delete from admins where id=$1", id)
    return RedirectResponse("/owner", 303)

@app.get("/a/{token}")
async def admin_login_page(token: str):
    a = await db.fetchrow("select nick from admins where token=$1", token)
    return login_form(f"/a/{token}", f"Вход: {a['nick']}") if a else page("<div class=p>Ссылка недействительна</div>")

@app.post("/a/{token}")
async def admin_login(req: Request, token: str, pw: str = Form()):
    a = await db.fetchrow("select * from admins where token=$1", token)
    if a and secrets.compare_digest(a["pw"], hp(pw, a["nick"])):
        req.session.clear(); req.session["aid"] = a["id"]; return RedirectResponse("/panel", 303)
    return RedirectResponse(f"/a/{token}", 303)

@app.get("/logout")
async def logout(req: Request):
    req.session.clear(); return RedirectResponse("/owner", 303)

@app.get("/panel")
async def panel(req: Request):
    role, aid = me(req)
    if not role: return RedirectResponse("/owner", 303)
    q = "select * from reports {} order by (status='new') desc, id desc limit 100"
    rows = await db.fetch(q.format("") if role == "owner" else q.format("where admin_id is null or admin_id=$1"), *([] if role == "owner" else [aid]))
    items = "".join(f"<a class='row {'new' if r['status']=='new' else ''}' href=/r/{r['id']}><b>{h(r['target_name'])}</b> — {h(r['reason'])}"
                    f"<br><small>от {h(r['reporter'])} · {r['created']:%d.%m %H:%M} · {h(r['result'] or 'новый')}</small></a>" for r in rows)
    return page(f"<div class=p><h2>Репорты</h2>{'<a href=/owner>Админы</a> · ' if role=='owner' else ''}<a href=/logout>Выйти</a>{items or '<p>Пусто</p>'}</div>")

@app.get("/r/{rid}")
async def view(req: Request, rid: int):
    r = await db.fetchrow("select * from reports where id=$1", rid)
    if not r or not await can_see(req, r): return RedirectResponse("/panel", 303)
    dis = "disabled" if r["status"] != "new" else ""
    opt = lambda l, d: "".join(f"<option value={v} {'selected' if v==d else ''}>{t}</option>" for v, t in l)
    mins = [(15, "15 мин"), (60, "1 час"), (360, "6 часов"), (1440, "1 день"), (10080, "7 дней"), (43200, "30 дней")]
    days = [(1, "1 день"), (7, "7 дней"), (30, "30 дней")]
    nouid = "" if r["target_id"] else "<small>Автор скрыт — мут/бан недоступны</small>"
    return page(f"""<div class=w><div class=l><a href=/panel>← Назад</a><h2>Репорт #{r['id']}</h2>
<p>Нарушитель: <b>{h(r['target_name'])}</b><br>Причина: <b>{h(r['reason'])}</b><br>Пожаловался: {h(r['reporter'])}</p>
<div class=q>{h(r['msg_text'])}</div><p>{h('Решение: '+r['result']+' ('+(r['handled_by'] or '')+')') if r['status']!='new' else ''}</p></div>
<form class=rt method=post action=/r/{rid}/act>{nouid}
<b>Мут</b><select name=mmins {dis}>{opt(mins,60)}</select><button name=action value=mute {dis}>Выдать мут</button><hr>
<b>Варн</b><select name=wdays {dis}>{opt(days,7)}</select><button name=action value=warn {dis}>Выдать варн</button><hr>
<b>Бан</b><button class=r name=action value=ban {dis}>Забанить</button><hr>
<label><input type=checkbox name=delmsg value=1 checked style="width:auto"> Удалить сообщение</label>
<button class=g name=action value=dismiss {dis}>Отклонить</button></form></div>""")

@app.post("/r/{rid}/act")
async def act(req: Request, rid: int, action: str = Form(), mmins: int = Form(60), wdays: int = Form(7), delmsg: str = Form("")):
    r = await db.fetchrow("select * from reports where id=$1", rid)
    if not r or r["status"] != "new" or not await can_see(req, r): return RedirectResponse("/panel", 303)
    role, aid = me(req)
    who = "владелец" if role == "owner" else await db.fetchval("select nick from admins where id=$1", aid)
    uid, nm, why = r["target_id"], r["target_name"], r["reason"]
    if action in ("mute", "ban", "warn") and not uid: return RedirectResponse(f"/r/{rid}", 303)
    if delmsg and r["msg_id"] and action != "dismiss": await tg("deleteMessage", chat_id=CHAT, message_id=r["msg_id"])
    if action == "mute":
        await tg("restrictChatMember", chat_id=CHAT, user_id=uid, permissions={"can_send_messages": False}, until_date=int(time.time()) + mmins * 60)
        res, msg = f"мут {mmins} мин", f"🔇 {nm} получает мут на {mmins} мин. Причина: {why}"
    elif action == "ban":
        await tg("banChatMember", chat_id=CHAT, user_id=uid)
        res, msg = "бан", f"⛔ {nm} забанен. Причина: {why}"
    elif action == "warn":
        await db.execute("insert into warns(user_id,reason,expires) values($1,$2,now()+make_interval(days=>$3))", uid, why, wdays)
        n = await db.fetchval("select count(*) from warns where user_id=$1 and expires>now()", uid)
        res, msg = f"варн {wdays} дн ({n}/3)", f"⚠️ {nm} получает варн на {wdays} дн ({n}/3). Причина: {why}" + ("\n❗ 3 варна — админам стоит решить вопрос о бане." if n >= 3 else "")
    else:
        res, msg = "отклонён", None
    await db.execute("update reports set status='done', result=$2, handled_by=$3 where id=$1", rid, res, who)
    if msg: await tg("sendMessage", chat_id=CHAT, text=msg)
    return RedirectResponse("/panel", 303)
