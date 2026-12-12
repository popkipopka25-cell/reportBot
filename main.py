import os, re, html, time, hashlib, secrets, traceback
from contextlib import asynccontextmanager
import asyncpg, httpx
from fastapi import FastAPI, Request, Form
from fastapi.responses import HTMLResponse, RedirectResponse
from starlette.middleware.sessions import SessionMiddleware

E = os.environ
TOKEN, CHAT, WH = E["BOT_TOKEN"], int(E["CHAT_ID"]), E["WEBHOOK_SECRET"]
BASE, OWNER_PW = E["BASE_URL"].rstrip("/"), E["OWNER_PASSWORD"]
db = None
BOT_USER = ""

SCHEMA = """
create table if not exists admins(id serial primary key, nick text unique, pw text, token text unique);
create table if not exists reports(id serial primary key, target_id bigint, target_name text, msg_id bigint,
 msg_text text, reason text, reporter text, admin_id int, status text default 'new', result text,
 handled_by text, created timestamptz default now());
alter table admins add column if not exists tg_id bigint;
alter table reports add column if not exists msg_link text;
alter table reports add column if not exists media text;
create table if not exists meta(k text primary key, v text);
create table if not exists punish(id serial primary key, user_id bigint, name text, kind text, reason text, moder text, until timestamptz, active bool default true, created timestamptz default now());
create table if not exists warns(id serial primary key, user_id bigint, reason text, expires timestamptz);
"""

def h(s): return html.escape(str(s if s is not None else ""))
def hp(pw, salt): return hashlib.scrypt(pw.encode(), salt=salt.encode(), n=2**14, r=8, p=1).hex()

async def tg(method, **kw):
    async with httpx.AsyncClient(timeout=15) as c:
        j = (await c.post(f"https://api.telegram.org/bot{TOKEN}/{method}", json=kw)).json()
    if not j.get("ok"): print("TG FAIL", method, j.get("description"))
    return j

@asynccontextmanager
async def life(app):
    global db
    db = await asyncpg.create_pool(E["DATABASE_URL"], statement_cache_size=0, min_size=1, max_size=5)
    await db.execute(SCHEMA)
    global BOT_USER
    BOT_USER = (await tg("getMe")).get("result", {}).get("username", "")
    await tg("setWebhook", url=f"{BASE}/tg/{WH}", allowed_updates=["message", "callback_query"])
    yield

app = FastAPI(lifespan=life)
app.add_middleware(SessionMiddleware, secret_key=E["SECRET_KEY"], same_site="strict", https_only=True)

@app.exception_handler(Exception)
async def err(req: Request, e: Exception):
    traceback.print_exc()
    msg = f"{type(e).__name__}: {str(e)[:200]}" if req.scope.get("session", {}).get("owner") else "Ошибка сервера"
    return page(f"<div class=p><div class=g><h1>⚠️ Ошибка</h1><p>{h(msg)}</p><a href=/panel>← Назад</a></div></div>")

# ---------------- Общие ----------------
def owner_tok(): return hashlib.sha256((E["SECRET_KEY"] + "own").encode()).hexdigest()[:24]
def bot_link(tok): return f"https://t.me/{BOT_USER}?start={tok}"

async def make_admin(nick, pw):
    tok = secrets.token_urlsafe(16)
    ok = await db.fetchval("insert into admins(nick,pw,token) values($1,$2,$3) on conflict do nothing returning id", nick, hp(pw, nick), tok)
    return tok if ok else None

async def who_tg(uid):
    o = await db.fetchval("select v from meta where k='owner_tg'")
    if o and int(o) == uid: return "владелец"
    return await db.fetchval("select nick from admins where tg_id=$1", uid)

def card(r): return f"🌸 Репорт #{r['id']}\n👤 {r['target_name']}\n📌 {r['reason']}\n💬 {(r['msg_text'] or '')[:300]}{' [' + r['media'] + ']' if r['media'] else ''}\nот {r['reporter']}{chr(10) + '🔗 ' + r['msg_link'] if r['msg_link'] else ''}"
def kb(i, link=None):
    b = lambda t, k, n: {"text": t, "callback_data": f"{k}:{i}:{n}"}
    return {"inline_keyboard": [[b("🔇 Мут 1ч", "m", 60), b("🔇 Мут 1д", "m", 1440)], [b("⚠️ Варн 7д", "w", 7), b("⛔ Бан", "b", 0)], [b("✖ Отклонить", "d", 0)]] + ([[{"text": "🔗 Открыть сообщение", "url": link}]] if link else [])}

async def notify(rid):
    r = await db.fetchrow("select * from reports where id=$1", rid)
    ids = set()
    o = await db.fetchval("select v from meta where k='owner_tg'")
    if o: ids.add(int(o))
    for x in await db.fetch("select tg_id from admins where tg_id is not null and ($1::int is null or id=$1)", r["admin_id"]): ids.add(x["tg_id"])
    for i in ids:
        if r["msg_id"]: await tg("copyMessage", chat_id=i, from_chat_id=CHAT, message_id=r["msg_id"])
        await tg("sendMessage", chat_id=i, text=card(r), reply_markup=kb(rid, r["msg_link"]))

FULL = {k: True for k in ("can_send_messages", "can_send_audios", "can_send_documents", "can_send_photos", "can_send_videos", "can_send_video_notes", "can_send_voice_notes", "can_send_polls", "can_send_other_messages", "can_add_web_page_previews", "can_invite_users")}
NAMES = {"mute": "мут", "warn": "варн", "ban": "бан"}
ICON = {"mute": "🔇", "warn": "⚠️", "ban": "⛔"}
ACTIVE = "select * from punish where active and (until is null or until>now()) order by id desc limit 100"
def ptext(p): return f"{ICON[p['kind']]} {NAMES[p['kind']].capitalize()} — {p['name']}\n📌 {p['reason']}\n⏳ {('до ' + format(p['until'], '%d.%m %H:%M')) if p['until'] else 'бессрочно'} · выдал: {p['moder']}"

async def add_pun(uid, nm, kind, why, who, secs=None):
    await db.execute("insert into punish(user_id,name,kind,reason,moder,until) values($1,$2,$3,$4,$5,case when $6::float8 is null then null else now()+make_interval(secs=>$6::float8) end)",
                     uid, nm, kind, why, who, None if secs is None else float(secs))

async def revoke(pid):
    p = await db.fetchrow("select * from punish where id=$1 and active", pid)
    if not p: return None
    if p["kind"] == "mute": await tg("restrictChatMember", chat_id=CHAT, user_id=p["user_id"], permissions=FULL)
    elif p["kind"] == "ban": await tg("unbanChatMember", chat_id=CHAT, user_id=p["user_id"], only_if_banned=True)
    await db.execute("update punish set active=false where id=$1", pid)
    await tg("sendMessage", chat_id=CHAT, text=f"✅ С {p['name']} снят {NAMES[p['kind']]}")
    return p

async def do_action(r, action, mins, days, delmsg, who):
    uid, nm, why = r["target_id"], r["target_name"], r["reason"]
    if action != "dismiss" and not uid: return None
    if delmsg and r["msg_id"] and action != "dismiss": await tg("deleteMessage", chat_id=CHAT, message_id=r["msg_id"])
    msg = None
    if action == "mute":
        await tg("restrictChatMember", chat_id=CHAT, user_id=uid, permissions={"can_send_messages": False}, until_date=int(time.time()) + mins * 60)
        await add_pun(uid, nm, "mute", why, who, mins * 60)
        res, msg = f"мут {mins} мин", f"🔇 {nm} получает мут на {mins} мин. Причина: {why}"
    elif action == "ban":
        await tg("banChatMember", chat_id=CHAT, user_id=uid)
        await add_pun(uid, nm, "ban", why, who)
        res, msg = "бан", f"⛔ {nm} забанен. Причина: {why}"
    elif action == "warn":
        await add_pun(uid, nm, "warn", why, who, days * 86400)
        n = await db.fetchval("select count(*) from punish where user_id=$1 and kind='warn' and active and until>now()", uid)
        res, msg = f"варн {days} дн ({n}/5)", f"⚠️ {nm} получает варн на {days} дн ({n}/5). Причина: {why}"
        if n >= 5:
            await tg("banChatMember", chat_id=CHAT, user_id=uid)
            await db.execute("update punish set active=false where user_id=$1 and kind='warn'", uid)
            await add_pun(uid, nm, "ban", "5 варнов (авто)", "бот")
            res += " → авто-бан"; msg += f"\n⛔ {nm} набрал 5 варнов — автоматический бан."
    else: res = "отклонён"
    await db.execute("update reports set status='done', result=$2, handled_by=$3 where id=$1", r["id"], res, who)
    if msg: await tg("sendMessage", chat_id=CHAT, text=msg)
    return res

# ---------------- Telegram ----------------
@app.post("/tg/{s}")
async def hook(s: str, req: Request):
    if s != WH: return {}
    try:
        j = await req.json()
        if j.get("callback_query"): await on_cb(j["callback_query"])
        else: await on_msg(j.get("message"))
    except Exception as e:
        traceback.print_exc()
        try:
            q, m = j.get("callback_query"), j.get("message") or {}
            if q: await tg("answerCallbackQuery", callback_query_id=q["id"], text="⚠️ Ошибка бота: " + str(e)[:150], show_alert=True)
            elif (m.get("text") or "").lower().startswith("!репорт"): await tg("sendMessage", chat_id=m["chat"]["id"], text="⚠️ Ошибка бота: " + str(e)[:150])
        except Exception: pass
    return {}

async def on_cb(q):
    who = await who_tg(q["from"]["id"])
    ans = lambda t: tg("answerCallbackQuery", callback_query_id=q["id"], text=t, show_alert=True)
    if not who: return await ans("Нет доступа")
    k, rid, n = q["data"].split(":")
    if k == "u":
        p = await revoke(int(rid))
        if not p: return await ans("Уже снято")
        await tg("editMessageText", chat_id=q["message"]["chat"]["id"], message_id=q["message"]["message_id"], text=f"✅ Снят {NAMES[p['kind']]} с {p['name']} — {who}")
        return await ans("Готово")
    r = await db.fetchrow("select * from reports where id=$1", int(rid))
    if not r or r["status"] != "new": return await ans("Уже обработан")
    res = await do_action(r, {"m": "mute", "w": "warn", "b": "ban", "d": "dismiss"}[k], int(n), int(n), True, who)
    if res is None: return await ans("Автор скрыт — мут/бан недоступны")
    await tg("editMessageText", chat_id=q["message"]["chat"]["id"], message_id=q["message"]["message_id"], text=card(r) + f"\n\n✅ {res} — {who}")
    await ans("Готово")

async def on_cmd(m):
    uid, cid = m["from"]["id"], m["chat"]["id"]
    p = m["text"].split(); cmd, arg = p[0].split("@")[0].lower(), p[1:]
    say = lambda x: tg("sendMessage", chat_id=cid, text=x)
    if cmd == "/start" and arg:
        if arg[0] == owner_tok():
            await db.execute("insert into meta values('owner_tg',$1) on conflict(k) do update set v=$1", str(uid))
            return await say("👑 Ты привязан как владелец. Репорты будут приходить сюда с кнопками.\n\n/addadmin ник пароль — добавить админа\n/deladmin ник — удалить\n/reports — новые репорты\n/punish — наказания (снять мут/варн/бан)")
        a = await db.fetchval("update admins set tg_id=$1 where token=$2 returning nick", uid, arg[0])
        return await say(f"🌸 {a}, ты привязан как админ. Репорты будут приходить сюда." if a else "Ссылка недействительна")
    role = await who_tg(uid)
    if cmd == "/reports" and role:
        aid = await db.fetchval("select id from admins where tg_id=$1", uid)
        rows = await db.fetch("select * from reports where status='new' and ($1::int is null or admin_id is null or admin_id=$1) order by id desc limit 10", aid)
        for r in rows: await tg("sendMessage", chat_id=cid, text=card(r), reply_markup=kb(r["id"], r["msg_link"]))
        if not rows: await say("Новых репортов нет 🌸")
    elif cmd == "/punish" and role:
        rows = await db.fetch(ACTIVE)
        for p in rows[:15]: await tg("sendMessage", chat_id=cid, text=ptext(p), reply_markup={"inline_keyboard": [[{"text": "↩️ Снять", "callback_data": f"u:{p['id']}:0"}]]})
        if not rows: await say("Активных наказаний нет 🌸")
    elif cmd == "/addadmin" and role == "владелец":
        await tg("deleteMessage", chat_id=cid, message_id=m["message_id"])
        if len(arg) < 2: return await say("Формат: /addadmin ник пароль")
        tok = await make_admin(arg[0], arg[1])
        await say(f"✅ Админ {arg[0]} создан (сообщение с паролем удалено).\nСайт: {BASE}/a/{tok}\nTelegram: {bot_link(tok)}" if tok else "Такой ник уже есть")
    elif cmd == "/deladmin" and role == "владелец" and arg:
        await db.execute("delete from admins where lower(nick)=lower($1)", arg[0]); await say("Удалён")
    elif cmd == "/start":
        await say("Чтобы пожаловаться на нарушителя в клан-чате, ответь на его сообщение:\n!репорт\nПричина")

async def on_msg(m):
    if not m: return
    c, u = m["chat"], m["from"]
    if c["type"] == "private" and (m.get("text") or "").startswith("/"): return await on_cmd(m)
    if c["type"] != "private":
        if c["id"] != CHAT: await tg("leaveChat", chat_id=c["id"]); return
    else:
        st = (await tg("getChatMember", chat_id=CHAT, user_id=u["id"])).get("result", {}).get("status")
        if st not in ("creator", "administrator", "member", "restricted"): return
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
    media = next((k for k in ("photo", "video", "animation", "document", "sticker", "voice", "audio", "video_note") if k in r), None)
    txt = (r.get("text") or r.get("caption") or "")[:3500] or "[без текста]"
    link = None
    if mid: link = f"https://t.me/{c['username']}/{mid}" if c.get("username") else (f"https://t.me/c/{str(CHAT)[4:]}/{mid}" if str(CHAT).startswith("-100") else None)
    rid = await db.fetchval("insert into reports(target_id,target_name,msg_id,msg_text,reason,reporter,admin_id,msg_link,media) values($1,$2,$3,$4,$5,$6,$7,$8,$9) returning id",
                            tid, name, mid, txt, body[:300], u.get("username") or u.get("first_name"), adm, link, media)
    await say("✅ Репорт отправлен администраторам")
    await notify(rid)

# ---------------- Web ----------------
CSS = """<meta name=viewport content="width=device-width,initial-scale=1"><style>
*{box-sizing:border-box}body{margin:0;font:16px system-ui;color:#fbe9f1;min-height:100vh;background:radial-gradient(circle at 15% 0,#5a2147,#1c0b1f 55%,#0e0610)}
a{color:#ff9cc4;text-decoration:none}#s{position:fixed;inset:0;pointer-events:none;z-index:0}
.p{position:relative;z-index:1;max-width:820px;margin:auto;padding:18px}h1,h2,h3{font-weight:700}h1{margin:6px 0 14px;font-size:26px}
.g{background:rgba(255,255,255,.07);border:1px solid rgba(255,170,205,.22);border-radius:18px;padding:14px 16px;margin:10px 0;backdrop-filter:blur(10px);-webkit-backdrop-filter:blur(10px);box-shadow:0 6px 24px rgba(0,0,0,.25)}
nav{position:sticky;top:8px;z-index:5;display:grid;grid-auto-flow:column;grid-auto-columns:1fr;gap:4px;padding:6px;margin-bottom:14px;background:rgba(30,10,32,.72);border:1px solid rgba(255,170,205,.25);border-radius:22px;backdrop-filter:blur(14px);-webkit-backdrop-filter:blur(14px);box-shadow:0 8px 28px rgba(0,0,0,.35)}
nav a{position:relative;display:flex;flex-direction:column;align-items:center;gap:2px;padding:8px 2px;border-radius:16px;color:#d9b3c6;font-size:11.5px;transition:.2s}
nav a i{font-style:normal;font-size:20px;line-height:1}
nav a.on{background:linear-gradient(135deg,#ff7eb3,#c64b8c);color:#fff;font-weight:600;box-shadow:0 4px 14px rgba(255,126,179,.45)}
nav a b{position:absolute;top:1px;right:6px;min-width:17px;height:17px;border-radius:9px;background:#e5484d;color:#fff;font-size:10px;display:grid;place-items:center;padding:0 4px}
a.row{display:flex;gap:12px;align-items:center;color:#fbe9f1;transition:.2s}a.row:hover{transform:translateY(-2px);border-color:#ff9cc4}
.av{flex:0 0 42px;height:42px;border-radius:50%;background:linear-gradient(135deg,#ff7eb3,#c64b8c);display:grid;place-items:center;font-weight:700}
.tag{display:inline-block;padding:2px 10px;border-radius:999px;background:rgba(255,126,179,.2);color:#ffb6d3;font-size:13px}small,.m{color:#c9a2b6}
input,select,button{font:inherit;padding:11px;margin:5px 0;width:100%;border-radius:12px;border:1px solid rgba(255,170,205,.3);background:rgba(0,0,0,.3);color:#fbe9f1}
button{cursor:pointer;border:0;background:linear-gradient(135deg,#ff7eb3,#c64b8c);font-weight:600}button.r{background:linear-gradient(135deg,#e5484d,#8e1d3a)}button.d{background:rgba(255,255,255,.12)}button:disabled{opacity:.4}
.w{position:relative;z-index:1;display:flex;min-height:100vh;flex-wrap:wrap}.l{flex:1 1 380px;padding:22px}.rt{flex:0 0 310px;padding:22px;background:rgba(20,6,22,.55);backdrop-filter:blur(14px);-webkit-backdrop-filter:blur(14px);border-left:1px solid rgba(255,170,205,.22)}
.q{background:rgba(0,0,0,.3);padding:14px;border-radius:12px;white-space:pre-wrap;border-left:3px solid #ff7eb3}
</style><canvas id=s></canvas>"""
JS = """<script>const c=document.getElementById('s'),x=c.getContext('2d');let W,H;function R(){W=c.width=innerWidth;H=c.height=innerHeight}R();onresize=R;
const P=Array.from({length:34},()=>({x:Math.random()*W,y:Math.random()*H,s:5+Math.random()*9,v:.4+Math.random()*.9,d:Math.random()*6,r:Math.random()*6,w:.01+Math.random()*.02}));
(function f(){x.clearRect(0,0,W,H);for(const p of P){p.y+=p.v;p.d+=p.w;p.x+=Math.sin(p.d)*.8+.3;p.r+=.02;if(p.y>H+20){p.y=-20;p.x=Math.random()*W}if(p.x>W+20)p.x=-20;
x.save();x.translate(p.x,p.y);x.rotate(p.r);x.fillStyle='rgba(255,'+(150+p.s*4|0)+',200,.8)';x.beginPath();x.ellipse(0,0,p.s,p.s*.55,0,0,7);x.fill();x.restore()}requestAnimationFrame(f)})();</script>"""
def page(b): return HTMLResponse("<!doctype html><meta charset=utf-8>" + CSS + b + JS)
def nav(role, cur, n=0):
    t = [("new", "🌸", "Новые", "/panel"), ("done", "✅", "Решённые", "/panel?t=done"), ("pun", "🚫", "Наказания", "/punish")]
    if role == "owner": t.append(("adm", "👑", "Админы", "/owner"))
    t.append(("out", "🚪", "Выйти", "/logout"))
    out = ""
    for k, e, l, u in t:
        badge = "<b>%d</b>" % n if (k == "new" and n) else ""
        out += "<a class='%s' href='%s'><i>%s</i>%s%s</a>" % ("on" if k == cur else "", u, e, l, badge)
    return "<nav>" + out + "</nav>"

def login_form(action, title):
    return page(f"<div class=p><div class=g><h1>🌸 {h(title)}</h1><form method=post action='{action}'><input type=password name=pw placeholder=Пароль autofocus><button>Войти</button></form></div></div>")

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
    n = await db.fetchval("select count(*) from reports where status='new'")
    items = "".join(f"<div class=g><b>{h(a['nick'])}</b> <span class=tag>{'Telegram ✓' if a['tg_id'] else 'Telegram не привязан'}</span><br>"
                    f"<small>Сайт: <a href='/a/{a['token']}'>{BASE}/a/{a['token']}</a></small><br><small>Бот: <a href='{bot_link(a['token'])}'>{bot_link(a['token'])}</a></small>"
                    f"<form method=post action=/owner/del><input type=hidden name=id value={a['id']}><button class=r>Удалить</button></form></div>" for a in rows)
    return page(f"<div class=p>{nav('owner', 'adm', n)}<h1>👑 Админы</h1><div class=g><b>Твой Telegram</b><br><small>Привяжи, чтобы репорты приходили в бота:</small><br><a href='{bot_link(owner_tok())}'>Привязать Telegram</a></div>"
                f"<div class=g><h3>Новый админ</h3><form method=post action=/owner/admin><input name=nick placeholder=Ник required><input name=pw placeholder=Пароль required><button>Создать</button></form><small>Или в боте: /addadmin ник пароль</small></div>{items}</div>")

@app.post("/owner/login")
async def owner_login(req: Request, pw: str = Form()):
    if secrets.compare_digest(pw, OWNER_PW): req.session.clear(); req.session["owner"] = 1
    return RedirectResponse("/owner", 303)

@app.post("/owner/admin")
async def add_admin(req: Request, nick: str = Form(), pw: str = Form()):
    if me(req)[0] == "owner": await make_admin(nick.strip(), pw)
    return RedirectResponse("/owner", 303)

@app.post("/owner/del")
async def del_admin(req: Request, id: int = Form()):
    if me(req)[0] == "owner": await db.execute("delete from admins where id=$1", id)
    return RedirectResponse("/owner", 303)

@app.get("/a/{token}")
async def admin_login_page(token: str):
    a = await db.fetchrow("select nick from admins where token=$1", token)
    return login_form(f"/a/{token}", f"Вход: {a['nick']}") if a else page("<div class=p><div class=g>Ссылка недействительна</div></div>")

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
async def panel(req: Request, t: str = "new"):
    role, aid = me(req)
    if not role: return RedirectResponse("/owner", 303)
    st = "done" if t == "done" else "new"
    rows = await db.fetch("select * from reports where status=$1 and ($2::int is null or admin_id is null or admin_id=$2) order by id desc limit 100", st, aid)
    n = await db.fetchval("select count(*) from reports where status='new' and ($1::int is null or admin_id is null or admin_id=$1)", aid)
    items = ""
    for r in rows:
        who = (r["target_name"] or "?")[:1].upper()
        extra = " · " + h(r["result"]) if r["result"] else ""
        items += (f"<a class='g row' href=/r/{r['id']}><div class=av>{h(who)}</div><div><b>{h(r['target_name'])}</b> <span class=tag>{h(r['reason'])}</span>"
                  f"<br><small>от {h(r['reporter'])} · {r['created']:%d.%m %H:%M}{extra}</small></div></a>")
    title = "🌸 Новые репорты" if st == "new" else "✅ Решённые"
    return page(f"<div class=p>{nav(role, st, n)}<h1>{title}</h1>{items or '<div class=g>Пока пусто 🌸</div>'}</div>")

@app.get("/r/{rid}")
async def view(req: Request, rid: int):
    r = await db.fetchrow("select * from reports where id=$1", rid)
    if not r or not await can_see(req, r): return RedirectResponse("/panel", 303)
    dis = "disabled" if r["status"] != "new" else ""
    opt = lambda l, d: "".join(f"<option value={v} {'selected' if v == d else ''}>{t}</option>" for v, t in l)
    mins = [(15, "15 мин"), (60, "1 час"), (360, "6 часов"), (1440, "1 день"), (10080, "7 дней"), (43200, "30 дней")]
    days = [(1, "1 день"), (7, "7 дней"), (30, "30 дней")]
    nouid = "" if r["target_id"] else "<small>Автор скрыт — мут/бан недоступны</small>"
    done = f"<p class=tag>Решение: {h(r['result'])} ({h(r['handled_by'])})</p>" if r["status"] != "new" else ""
    return page(f"""<div class=w><div class=l><a href=/panel>← Назад</a><h1>🌸 Репорт #{r['id']}</h1>
<div class=g><b>{h(r['target_name'])}</b> <span class=tag>{h(r['reason'])}</span><br><small>Пожаловался: {h(r['reporter'])} · {r['created']:%d.%m %H:%M}</small></div>
<div class=q>{h(r['msg_text'])}{' <span class=tag>' + h(r['media']) + '</span>' if r['media'] else ''}</div>
{'<a class=g href=' + chr(34) + h(r['msg_link']) + chr(34) + ' target=_blank style=display:block>🔗 Открыть сообщение в Telegram</a>' if r['msg_link'] else ''}{done}</div>
<form class=rt method=post action=/r/{rid}/act><h3>Действие</h3>{nouid}
<b>🔇 Мут</b><select name=mmins {dis}>{opt(mins, 60)}</select><button name=action value=mute {dis}>Выдать мут</button><br><br>
<b>⚠️ Варн</b><select name=wdays {dis}>{opt(days, 7)}</select><button name=action value=warn {dis}>Выдать варн</button><br><br>
<b>⛔ Бан</b><button class=r name=action value=ban {dis}>Забанить</button><br><br>
<label><input type=checkbox name=delmsg value=1 checked style="width:auto"> Удалить сообщение</label>
<button class=d name=action value=dismiss {dis}>Отклонить</button></form></div>""")

@app.post("/r/{rid}/act")
async def act(req: Request, rid: int, action: str = Form(), mmins: int = Form(60), wdays: int = Form(7), delmsg: str = Form("")):
    r = await db.fetchrow("select * from reports where id=$1", rid)
    if not r or r["status"] != "new" or not await can_see(req, r): return RedirectResponse("/panel", 303)
    role, aid = me(req)
    who = "владелец" if role == "owner" else await db.fetchval("select nick from admins where id=$1", aid)
    if await do_action(r, action, mmins, wdays, bool(delmsg), who) is None: return RedirectResponse(f"/r/{rid}", 303)
    return RedirectResponse("/panel", 303)

@app.get("/punish")
async def punish(req: Request):
    role, aid = me(req)
    if not role: return RedirectResponse("/owner", 303)
    n = await db.fetchval("select count(*) from reports where status='new'")
    rows = await db.fetch(ACTIVE)
    items = "".join(f"<div class=g><b>{ICON[p['kind']]} {h(p['name'])}</b> <span class=tag>{NAMES[p['kind']]}</span><br><small>{h(p['reason'])}<br>"
                    f"{'до ' + format(p['until'], '%d.%m %H:%M') if p['until'] else 'бессрочно'} · выдал: {h(p['moder'])}</small>"
                    f"<form method=post action=/punish/{p['id']}/revoke><button class=d>↩️ Снять {NAMES[p['kind']]}</button></form></div>" for p in rows)
    return page(f"<div class=p>{nav(role, 'pun', n)}<h1>🚫 Активные наказания</h1>{items or '<div class=g>Нет активных наказаний 🌸</div>'}</div>")

@app.post("/punish/{pid}/revoke")
async def punish_revoke(req: Request, pid: int):
    if me(req)[0]: await revoke(pid)
    return RedirectResponse("/punish", 303)
