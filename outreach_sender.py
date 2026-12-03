import asyncio, random
from datetime import timedelta
PEER_FLOOD_COOLDOWN_HRS = 2    # часов паузы после PEER_FLOOD

def _cooldown_active_until(username):
    """ISO-время конца паузы, если аккаунт сейчас во флуде; иначе None."""
    if not username:
        return None
    try:
        r = (supabase.table("sender_cooldown").select("until_ts")
             .eq("username", username).limit(1).execute())
        if r.data:
            u = str(r.data[0]["until_ts"]).replace("Z", "+00:00")
            if datetime.fromisoformat(u) > datetime.now(timezone.utc):
                return r.data[0]["until_ts"]
    except Exception:
        pass
    return None


_rr_index = 0

def _pick_rotating_account():
    """Следующий активный аккаунт по кругу, пропуская тех, кто во флуде."""
    global _rr_index
    accs = (supabase.table("telegram_accounts")
            .select("session_name, session_string, username")
            .eq("status", "active").eq("active", True)
            .not_.is_("session_string", "null").execute().data or [])
    free = [a for a in accs
            if not _cooldown_active_until((a.get("username") or "").lower())]
    if not free:
        return None
    sess = free[_rr_index % len(free)]
    _rr_index += 1
    return sess
from datetime import datetime, timezone
from telethon import TelegramClient
from telethon.sessions import StringSession
from telethon.errors import PeerFloodError, FloodWaitError, UsernameInvalidError, UsernameNotOccupiedError
from supabase_db import supabase
from telegram_connect import API_ID, API_HASH

SOURCE_HUMAN = {"mamba": "мамбы", "lovelaz": "аморуса", "badanga": "баданги", "twinby": "твинби", "vznakomstve": "взнакомстве", "soderganki": "содержанок"}

_intc_cfg_cache = {"v": None, "ts": 0.0}
def _intcity_cfg() -> dict:
    import time
    if time.time() - _intc_cfg_cache["ts"] > 15:
        try:
            r = supabase.table("intcity_settings").select("*").eq("key", "global").limit(1).execute()
            _intc_cfg_cache["v"] = (r.data or [None])[0]
        except Exception as e:
            print(f"[OUTREACH] intcity_settings: {e}", flush=True)
        _intc_cfg_cache["ts"] = time.time()
    return _intc_cfg_cache["v"] or {}

def _opener(source: str) -> str:
    s = (source or "").lower()
    if s == "soderganki":
        return "Приветик с содержанки, встретимся ?"
    if s == "intimcity":
        _msg = (_intcity_cfg().get("message") or "").strip()
        if _msg:
            return _msg
        hello = random.choice(["привет", "приветик", "хай", "привет)"])
        return f"{hello}) увидел твою анкету, встретимся?"
    place = SOURCE_HUMAN.get(s, "сайта")
    hello = random.choice(["привет", "приветик", "хай", "привет)"])
    return f"{hello}, с {place} 🙂"

def _mark(row, status, error=None, session=None):
    upd = {"status": status, "error": error}
    if status == "sent":
        upd["sent_at"] = datetime.now(timezone.utc).isoformat()
        if session:
            upd["assigned_session"] = session
    try:
        supabase.table("tg_outreach").update(upd).eq("id", row["id"]).execute()
    except Exception as e:
        print(f"[OUTREACH] mark error: {e}", flush=True)

async def _send_one(row):
    lead = (row.get("lead_tg") or "").lstrip("@")
    source = row.get("source") or ""
    want = (row.get("sender_username") or "").lstrip("@")
    if (source or "").lower() == "intimcity" and not want:
        want = (_intcity_cfg().get("sender_username") or "").lstrip("@")
    if want:
        # фиксированный тг этой карточки
        acc = (supabase.table("telegram_accounts")
               .select("session_name, session_string, username")
               .eq("status", "active").eq("active", True)
               .not_.is_("session_string", "null")
               .ilike("username", want).limit(1).execute())
        if not acc.data:
            _mark(row, "failed", f"нет сессии для @{want}")
            return
        sess = acc.data[0]
        _ukey = (sess.get("username") or want or "").lower()
        if _cooldown_active_until(_ukey):
            # фикс. тг во флуде — не ждём его, берём любой свободный
            sess = _pick_rotating_account()
            if not sess:
                _mark(row, "pending", "FLOOD: все отправители на паузе")
                return   # вообще все заняты — лид ждёт освобождения
            _ukey = (sess.get("username") or "").lower()
    else:
        # ротация: следующий свободный аккаунт по кругу
        sess = _pick_rotating_account()
        if not sess:
            _mark(row, "pending", "FLOOD: все отправители на паузе")
            return   # все активные тг во флуде — лид ждёт, допишем когда освободятся
        _ukey = (sess.get("username") or "").lower()
    client = TelegramClient(StringSession(sess["session_string"]), API_ID, API_HASH)
    try:
        await asyncio.wait_for(client.connect(), timeout=30)
        if not await asyncio.wait_for(client.is_user_authorized(), timeout=20):
            _mark(row, "failed", f"сессия @{sess.get('username')} не авторизована")
            return
        try:
            entity = await asyncio.wait_for(client.get_entity(lead), timeout=30)
        except (UsernameInvalidError, UsernameNotOccupiedError, ValueError):
            _mark(row, "skipped", "ник не найден")
            return
        # не писать, если с этим лидом уже был чат в телеге
        prior = await asyncio.wait_for(client.get_messages(entity, limit=1), timeout=30)
        if prior:
            _mark(row, "skipped", "уже был чат в телеге")
            print(f"[OUTREACH] — @{lead}: уже был чат, пропускаю", flush=True)
            return
        _text = (row.get("message") or "").strip() or _opener(source)
        await asyncio.wait_for(client.send_message(entity, _text), timeout=45)
        _mark(row, "sent", None, sess["session_name"])
        print(f"[OUTREACH] ✓ @{lead} ← @{sess.get('username')} (source={source})", flush=True)
        return True
    except asyncio.TimeoutError:
        _mark(row, "failed", f"таймаут сессии @{sess.get('username')}")
        print(f"[OUTREACH] ⏱ таймаут @{sess.get('username')} → @{lead}, пропускаю", flush=True)
    except PeerFloodError:
        _ukey = (sess.get("username") or want or "").lower()
        if _ukey:
            _until = (datetime.now(timezone.utc) + timedelta(hours=PEER_FLOOD_COOLDOWN_HRS)).isoformat()
            try:
                supabase.table("sender_cooldown").upsert({
                    "username": _ukey, "until_ts": _until, "reason": "PEER_FLOOD",
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                }).execute()
            except Exception as _e:
                print(f"[OUTREACH] cooldown upsert error: {_e}", flush=True)
        _mark(row, "pending", "PEER_FLOOD — аккаунт на паузе, повтор позже")
        print(f"[OUTREACH] ⚠ PEER_FLOOD @{_ukey} — пауза {PEER_FLOOD_COOLDOWN_HRS}ч, лид в очереди", flush=True)
    except FloodWaitError as e:
        _mark(row, "pending", f"flood_wait {e.seconds}s")
    except Exception as e:
        _mark(row, "failed", str(e)[:200])
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass

async def outreach_loop():
    print("✅ outreach_sender запущен", flush=True)
    while True:
        try:
            res = (supabase.table("tg_outreach").select("*")
                   .eq("status", "pending").order("created_at").limit(300).execute())
            rows = res.data or []
            # интим-сити в приоритете: его строки идут первыми, остальные источники — после
            rows.sort(key=lambda r: 0 if (r.get("source") or "").lower() == "intimcity" else 1)
            _now = datetime.now(timezone.utc)
            def _due(r):
                sa = r.get("send_after")
                if not sa:
                    return True
                try:
                    return datetime.fromisoformat(str(sa).replace("Z", "+00:00")) <= _now
                except Exception:
                    return True
            rows = [r for r in rows if _due(r)]
            sent_any = False
            for row in rows:
                ok = await _send_one(row)
                if ok:                       # пауза ТОЛЬКО после реальной отправки
                    sent_any = True
                    if (row.get("source") or "").lower() == "intimcity":
                        _iv = int(_intcity_cfg().get("interval_sec") or 60)
                        await asyncio.sleep(max(5, _iv))
                    elif (row.get("sender_username") or "").strip():
                        await asyncio.sleep(random.uniform(40, 90))   # фикс. тг — бережно
                    else:
                        await asyncio.sleep(random.uniform(12, 25))   # ротация — можно чаще
            if not sent_any:                 # все пропущены (флуд/дубли/нет сессий) — ждём
                await asyncio.sleep(60)
        except Exception as e:
            print(f"[OUTREACH] loop error: {e}", flush=True)
            await asyncio.sleep(30)
