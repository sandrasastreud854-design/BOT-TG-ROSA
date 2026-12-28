import os
import asyncio
import uuid
import qrcode
from dotenv import load_dotenv
from telethon import TelegramClient
from telethon.sessions import StringSession
from supabase_db import supabase, link_account_to_channel
import random
from telethon.errors import RPCError, FloodWaitError
from telethon.tl.functions.account import CheckUsernameRequest, UpdateUsernameRequest
from telethon.tl.functions.contacts import UnblockRequest
from telethon.errors import YouBlockedUserError
from pathlib import Path
from telethon.errors import SessionPasswordNeededError
import secrets
from telethon.errors import SessionPasswordNeededError, PasswordHashInvalidError

load_dotenv()

API_ID = int(os.getenv("TELEGRAM_API_ID"))
API_HASH = os.getenv("TELEGRAM_API_HASH")

login_clients = {}
pending_channels = {}


def normalize_phone(phone):
    return "".join(ch for ch in str(phone) if ch.isdigit())


def make_session_name(owner_user_id, phone):
    clean_phone = normalize_phone(phone)
    return f"telegram_{owner_user_id}_{clean_phone}"


QR_DIR = Path("qr_codes")
QR_DIR.mkdir(exist_ok=True)


def make_session_name_from_me(owner_user_id, me):
    phone = normalize_phone(getattr(me, "phone", None) or "")

    if phone:
        return f"telegram_{owner_user_id}_{phone}"

    return f"telegram_{owner_user_id}_{me.id}"


async def start_qr_login(owner_user_id, ad_name=None, pc_name=None, operator_name=None, replace_session=None):
    if owner_user_id in login_clients:
        old_client = login_clients[owner_user_id].get("client")

        try:
            await old_client.disconnect()
        except Exception:
            pass

        del login_clients[owner_user_id]

    client = TelegramClient(StringSession(), API_ID, API_HASH)

    try:
        await client.connect()

        qr_login = await client.qr_login()

        qr_path = QR_DIR / f"telegram_qr_{owner_user_id}_{uuid.uuid4().hex}.png"

        img = qrcode.make(qr_login.url)
        img.save(qr_path)

        login_clients[owner_user_id] = {
            "client": client,
            "qr_login": qr_login,
            "login_type": "qr",
            "qr_path": str(qr_path),
            "ad_name": ad_name,
            "pc_name": pc_name,
            "operator_name": operator_name,
            "replace_session": replace_session,
        }

        print("✅ TELEGRAM QR LOGIN CREATED", flush=True)
        print("QR PATH:", qr_path, flush=True)

        return {
            "ok": True,
            "qr_path": str(qr_path),
            "message": "✅ QR-код создан. Отсканируй его через Telegram."
        }

    except Exception as e:
        print("❌ QR LOGIN START ERROR:", repr(e), flush=True)

        try:
            await client.disconnect()
        except Exception:
            pass

        if owner_user_id in login_clients:
            del login_clients[owner_user_id]

        return {
            "ok": False,
            "message": f"❌ Не смог создать QR-вход: {e}"
        }


async def wait_qr_login(owner_user_id, timeout=90):
    data = login_clients.get(owner_user_id)

    if not data:
        return {
            "ok": False,
            "message": "❌ QR-вход не найден. Нажми кнопку QR ещё раз."
        }

    client = data.get("client")
    qr_login = data.get("qr_login")

    if not client or not qr_login:
        return {
            "ok": False,
            "message": "❌ QR-сессия повреждена. Попробуй заново."
        }

    try:
        await qr_login.wait(timeout=timeout)

        return await save_authorized_account(owner_user_id, client, data)

    except SessionPasswordNeededError:
        token = secrets.token_urlsafe(32)

        data["needs_2fa"] = True
        data["twofa_token"] = token

        return {
            "ok": False,
            "needs_2fa": True,
            "twofa_token": token,
            "message": (
                "⚠️ QR отсканирован, но на аккаунте включена двухэтапная защита.\n\n"
                "Нужно ввести пароль 2FA."
            )
        }

    except asyncio.TimeoutError:
        try:
            await client.disconnect()
        except Exception:
            pass

        if owner_user_id in login_clients:
            del login_clients[owner_user_id]

        return {
            "ok": False,
            "message": "⌛ QR-код устарел. Нажми кнопку QR ещё раз."
        }

    except Exception as e:
        print("❌ QR LOGIN WAIT ERROR:", repr(e), flush=True)

        try:
            await client.disconnect()
        except Exception:
            pass

        if owner_user_id in login_clients:
            del login_clients[owner_user_id]

        return {
            "ok": False,
            "message": f"❌ Ошибка QR-входа: {e}"
        }


async def start_login(owner_user_id, phone, ad_name=None, pc_name=None, operator_name=None, replace_session=None):
    phone = str(phone).strip().replace(" ", "")

    if not phone.startswith("+"):
        return {
            "ok": False,
            "message": "❌ Номер должен быть в международном формате, например: +380..."
        }

    if owner_user_id in login_clients:
        old_client = login_clients[owner_user_id].get("client")

        try:
            await old_client.disconnect()
        except Exception:
            pass

        del login_clients[owner_user_id]

    session_name = make_session_name(owner_user_id, phone)

    client = TelegramClient(StringSession(), API_ID, API_HASH)

    try:
        await client.connect()

        sent = await client.send_code_request(phone)

        code_type = type(sent.type).__name__ if sent and sent.type else "unknown"
        next_type = type(sent.next_type).__name__ if getattr(sent, "next_type", None) else "none"

        print("✅ TELEGRAM CODE REQUEST SENT", flush=True)
        print("PHONE:", phone, flush=True)
        print("CODE TYPE:", code_type, flush=True)
        print("NEXT TYPE:", next_type, flush=True)
        print("PHONE CODE HASH:", sent.phone_code_hash, flush=True)

        login_clients[owner_user_id] = {
            "client": client,
            "phone": phone,
            "session_name": session_name,
            "phone_code_hash": sent.phone_code_hash,
            "ad_name": ad_name,
            "pc_name": pc_name,
            "operator_name": operator_name,
            "replace_session": replace_session,
        }

        if "App" in code_type:
            where = (
                "📲 Telegram отправил код в приложение Telegram.\n\n"
                "Открой Telegram на этом номере и проверь официальный чат Telegram / 777000."
            )
        elif "Sms" in code_type:
            where = "📩 Telegram отправил код по SMS."
        elif "Call" in code_type:
            where = "📞 Telegram отправит код через звонок."
        else:
            where = f"📩 Telegram принял запрос кода. Тип отправки: {code_type}"

        return {
            "ok": True,
            "message": (
                "✅ Запрос кода отправлен.\n\n"
                f"{where}\n\n"
                "Теперь пришли код сюда."
            )
        }

    except Exception as e:
        print("❌ SEND CODE REQUEST ERROR:", repr(e), flush=True)

        try:
            await client.disconnect()
        except Exception:
            pass

        if owner_user_id in login_clients:
            del login_clients[owner_user_id]

        return {
            "ok": False,
            "message": f"❌ Telegram не отправил код.\n\nОшибка: {e}"
        }


def apply_replacement(old_session, new_session):
    if not old_session or old_session == new_session:
        return ""
    try:
        supabase.table("telegram_accounts").update({
            "status": "replaced", "active": False, "session_string": None,
        }).eq("session_name", old_session).execute()
        supabase.table("report_channels").update({"session_name": new_session}).eq("session_name", old_session).execute()
        supabase.table("telegram_messages").delete().eq("account_session_name", old_session).execute()
        supabase.table("lead_registry").delete().eq("account_session_name", old_session).execute()
        return "\n\n♻️ Старый аккаунт заменён и отключён."
    except Exception as e:
        print("❌ APPLY REPLACEMENT ERROR:", repr(e), flush=True)
        return f"\n\n⚠️ Новый подключён, но замена старого прошла не полностью: {e}"


async def save_authorized_account(owner_user_id, client, data):
    me = await client.get_me()
    session_string = client.session.save()

    phone = getattr(me, "phone", None)

    if phone:
        phone = str(phone)
        if not phone.startswith("+"):
            phone = "+" + phone
    else:
        phone = data.get("phone")

    session_name = data.get("session_name")

    if not session_name:
        clean_phone = normalize_phone(phone or me.id)
        session_name = f"telegram_{owner_user_id}_{clean_phone}"

    supabase.table("telegram_accounts").upsert({
        "owner_user_id": str(owner_user_id),
        "owner_id": str(os.getenv("REPORT_CHAT_ID", "default_owner")),
        "session_name": session_name,
        "session_string": session_string,
        "phone": phone,
        "username": me.username,
        "first_name": me.first_name,
        "ad_name": data.get("ad_name"),
        "pc_name": data.get("pc_name"),
        "operator_name": data.get("operator_name"),
        "status": "active",
        "active": True,
    }, on_conflict="session_name").execute()

    channel = pending_channels.pop(owner_user_id, None)
    if channel and channel[0]:
        try:
            link_account_to_channel(str(owner_user_id), session_name, channel[0], channel[1])
        except Exception as e:
            print("❌ LINK CHANNEL ERROR:", repr(e), flush=True)

    await client.disconnect()

    replace_msg = apply_replacement(data.get("replace_session"), session_name)

    if owner_user_id in login_clients:
        del login_clients[owner_user_id]

    return {
        "ok": True,
        "message": f"✅ Telegram подключен: {me.first_name} / @{me.username}" + replace_msg
    }


async def confirm_code(owner_user_id, code):
    data = login_clients.get(owner_user_id)

    if not data:
        return {
            "ok": False,
            "message": "Сначала напиши: подключить тг"
        }

    client = data["client"]

    try:
        await client.sign_in(
            phone=data["phone"],
            code=code,
            phone_code_hash=data["phone_code_hash"],
        )

        return await save_authorized_account(owner_user_id, client, data)

    except SessionPasswordNeededError:
        token = secrets.token_urlsafe(32)

        data["needs_2fa"] = True
        data["twofa_token"] = token

        return {
            "ok": False,
            "needs_2fa": True,
            "twofa_token": token,
            "message": "🔐 Telegram просит пароль двухэтапной проверки."
        }

    except Exception as e:
        try:
            await client.disconnect()
        except Exception:
            pass

        if owner_user_id in login_clients:
            del login_clients[owner_user_id]

        return {
            "ok": False,
            "message": f"❌ Ошибка входа: {e}"
        }

async def confirm_2fa(owner_user_id, password):
    data = login_clients.get(owner_user_id)

    if not data:
        return {
            "ok": False,
            "message": "❌ Сессия входа не найдена. Начни заново: подключить тг"
        }

    client = data.get("client")

    if not client:
        return {
            "ok": False,
            "message": "❌ Клиент Telegram не найден. Начни заново."
        }

    try:
        await client.sign_in(password=password)

        return await save_authorized_account(owner_user_id, client, data)

    except PasswordHashInvalidError:
        return {
            "ok": False,
            "wrong_password": True,
            "message": "❌ Неверный пароль 2FA. Попробуй ещё раз."
        }

    except Exception as e:
        print("❌ CONFIRM 2FA ERROR:", repr(e), flush=True)

        return {
            "ok": False,
            "message": f"❌ Ошибка 2FA: {e}"
        }


async def confirm_2fa_by_token(token, password):
    for owner_user_id, data in list(login_clients.items()):
        if data.get("twofa_token") == token:
            return owner_user_id, await confirm_2fa(owner_user_id, password)

    return None, {
        "ok": False,
        "message": "❌ QR/2FA-сессия устарела. Начни вход заново."
    }

def list_accounts(owner_user_id):
    result = (
        supabase.table("telegram_accounts")
        .select("*")
        .eq("owner_user_id", str(owner_user_id))
        .eq("status", "active")
        .eq("active", True)
        .execute()
    )

    return result.data or []


def delete_account_by_phone(owner_user_id, phone):
    target_phone = normalize_phone(phone)

    result = (
        supabase.table("telegram_accounts")
        .select("*")
        .execute()
    )

    accounts = result.data or []
    found_accounts = []

    for acc in accounts:
        db_phone = normalize_phone(acc.get("phone"))

        if db_phone == target_phone:
            found_accounts.append(acc)

    if not found_accounts:
        return {
            "ok": False,
            "message": f"❌ Не нашёл сессию по номеру: {phone}"
        }

    deleted_count = 0

    for acc in found_accounts:
        session_name = acc.get("session_name")

        if not session_name:
            continue

        supabase.table("telegram_messages").delete().eq(
            "account_session_name", session_name
        ).execute()

        supabase.table("telegram_accounts").update({
            "status": "deleted",
            "active": False,
            "session_string": None,
        }).eq("session_name", session_name).execute()

        deleted_count += 1

    return {
        "ok": True,
        "message": (
            f"✅ Сессия удалена по номеру: {phone}\n"
            f"🧹 Очищены сообщения из отчётов.\n"
            f"Удалено аккаунтов: {deleted_count}"
        )
    }

WORDS_A = [
    "soft", "honey", "peach", "sugar", "snow", "warm", "cocoa", "pure", "dusk",
    "mango", "cozy", "mauve", "ocean", "cream", "tender", "dream", "cosmo",
    "powder", "vapor", "meadow", "sunset", "dance", "velvet", "amber", "rose",
    "pearl", "misty", "coral", "lunar", "berry", "cherry", "maple", "frost",
    "silk", "sunny", "golden", "hazel", "ivory", "mint", "ruby", "sage",
    "autumn", "winter", "spring", "summer", "angel", "lovely", "sweet", "candy",
    "foggy", "breezy", "cloudy", "dewy", "glossy", "shy", "calm", "bloom",
]
WORDS_B = [
    "dew", "sky", "muse", "star", "dream", "wave", "bay", "day", "tea",
    "gem", "song", "heart", "dove", "moon", "sun", "rain", "mist", "glow",
    "petal", "flower", "cloud", "storm", "flame", "spark", "charm", "grace",
    "echo", "aura", "bliss", "pearl", "cat", "fox", "deer", "swan", "lark",
    "harbor", "shore", "river", "forest", "garden", "haze", "light", "shade",
]
ENDINGS = ["va", "na", "sa", "ve", "ne", "ly", "lyn", "ra", "ia", "elle", "ette", "ka", "sha", "ya"]


def generate_username():
    while True:
        r = random.random()
        if r < 0.35:
            name = random.choice(WORDS_A) + random.choice(WORDS_B)
        elif r < 0.55:
            name = random.choice(WORDS_A) + random.choice(ENDINGS)
        elif r < 0.70:
            name = random.choice(WORDS_A) + "_" + random.choice(WORDS_B)
        elif r < 0.82:
            name = random.choice(WORDS_A) + random.choice(WORDS_B) + str(random.randint(1, 99))
        elif r < 0.92:
            name = random.choice(WORDS_A) + str(random.randint(10, 999))
        else:
            name = random.choice(WORDS_A) + "_" + random.choice(ENDINGS) + str(random.randint(1, 9))

        # Telegram: 5-32 символа, без __ подряд, не начинается/кончается на _
        if "__" in name or name.startswith("_") or name.endswith("_"):
            continue

        no_triples = all(not (a == b == c) for a, b, c in zip(name, name[1:], name[2:]))

        if 5 <= len(name) <= 20 and no_triples:
            return name


async def change_username(owner_user_id, session_name):
    acc = next((a for a in list_accounts(owner_user_id) if a.get("session_name") == session_name), None)

    if not acc or not acc.get("session_string"):
        return {"ok": False, "message": "❌ Аккаунт не найден."}

    client = TelegramClient(StringSession(acc["session_string"]), API_ID, API_HASH)
    last_error = "все варианты заняты"

    try:
        await client.connect()

        if not await client.is_user_authorized():
            return {"ok": False, "message": "❌ Аккаунт не авторизован."}

        for _ in range(20):
            await asyncio.sleep(1)
            name = generate_username()

            try:
                if not await client(CheckUsernameRequest(name)):
                    continue
                await client(UpdateUsernameRequest(name))
            except FloodWaitError as e:
                return {"ok": False, "message": f"⏳ Telegram просит подождать {e.seconds} сек."}
            except RPCError as e:
                last_error = str(e)
                continue

            supabase.table("telegram_accounts").update({"username": name}).eq("session_name", session_name).execute()
            supabase.table("telegram_messages").update({"account_username": name}).eq("account_session_name", session_name).execute()

            return {"ok": True, "message": f"✅ Юзер изменён: @{acc.get('username') or '-'} → @{name}"}

        return {"ok": False, "message": f"❌ Не получилось: {last_error}"}

    except Exception as e:
        return {"ok": False, "message": f"❌ Ошибка: {e}"}

    finally:
        await client.disconnect()

import re
from datetime import datetime, timezone


async def check_spam(owner_user_id, session_name):
    acc = next((a for a in list_accounts(owner_user_id) if a.get("session_name") == session_name), None)

    if not acc or not acc.get("session_string"):
        return "❌ Аккаунт не найден."

    name = f"@{acc.get('username') or '-'} ({acc.get('pc_name') or '-'})"
    client = TelegramClient(StringSession(acc["session_string"]), API_ID, API_HASH)

    try:
        await client.connect()

        if not await client.is_user_authorized():
            return f"❌ {name}: не авторизован."

        try:
            sent = await client.send_message("SpamBot", "/start")
        except YouBlockedUserError:
            await client(UnblockRequest("SpamBot"))
            await asyncio.sleep(1)
            sent = await client.send_message("SpamBot", "/start")
        text = ""

        for _ in range(15):
            await asyncio.sleep(1)
            msgs = await client.get_messages("SpamBot", limit=1, min_id=sent.id)
            if msgs:
                text = msgs[0].raw_text or ""
                break

        if not text:
            return f"⚠️ {name}: @SpamBot не ответил, попробуй позже."

        low = text.lower()
        if "no limits" in low or "свободен от" in low:
            return f"✅ {name}: спам-блока нет."

        m = re.search(r"(\d{1,2} [A-Za-z]{3}) ?[a-z]* (\d{4}),? (\d{1,2}:\d{2})", text)
        if m:
            try:
                until = datetime.strptime(" ".join(m.groups()), "%d %b %Y %H:%M").replace(tzinfo=timezone.utc)
                left = until - datetime.now(timezone.utc)
                if left.total_seconds() > 0:
                    return (f"🚫 {name}: спам-блок до {until:%d.%m.%Y %H:%M} UTC\n"
                            f"⏳ Осталось: {left.days} дн. {left.seconds // 3600} ч.")
            except ValueError:
                pass

        return f"⚠️ {name}: срок не распознан. Ответ @SpamBot:\n\n{text[:1500]}"

    except FloodWaitError as e:
        return f"⏳ {name}: Telegram просит подождать {e.seconds} сек."
    except Exception as e:
        return f"❌ {name}: {e}"
    finally:
        await client.disconnect()
