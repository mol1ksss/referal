import json
import os
import random
import re
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed

# ================= КОНФИГУРАЦИЯ =================
BOT_TOKEN = "9251355174:AAHGEhrvfUYv_qVJSDOx1NfjPb8hcRsAZ6I"
ADMIN_ID = 7905032751

REF_REWARD = 4.0
DAILY_REWARD = 1.0
MIN_SPONSORS_FOR_REF = 4

REQUIRED_CHANNEL = "@newsmolix"
REQUIRED_CHANNEL_LINK = "https://t.me/newsmolix"
REQUIRED_CHANNEL_TITLE = "Новости Molix"

PAYOUT_CHANNEL = "@platimolix"
WITHDRAW_AMOUNTS = [15, 25, 50, 100]

# Биржа заданий от пользователей
AD_PRICE_PER_SUB = 2.0      # Заказчик платит 2 звезды за 1 подписчика
AD_WORKER_REWARD = 1.0      # Исполнитель получает 1 звезду
MIN_AD_SUBS = 5             # Минимум 5 подписчиков в заказе

# API SubGram (только SubGram)
SUBGRAM_API_KEY = "fa4501f91db78fe3232343d48123cc92b91d7d140ddc70d07e35fc1f2df947e3"
SUBGRAM_API_URL = "https://api.subgram.org/get-sponsors"

DB_PATH = "bot_database.db"
BASE_URL = f"https://api.telegram.org/bot{BOT_TOKEN}"

db_lock = threading.Lock()
user_states = {}
captcha_answers = {}
task_open_times = {}

# Многопоточные пулы для мгновенной реакции (1-2 сек)
worker_pool = ThreadPoolExecutor(max_workers=25)
check_pool = ThreadPoolExecutor(max_workers=20)

# Ключевые слова антифрода от SubGram
FRAUD_KEYWORDS = (
    "высокий риск",
    "фейк",
    "fake",
    "fraud",
    "high risk",
    "suspicious",
    "подозрительн",
    "накрутк",
    "нецелев",
    "blocked",
    "заблокирован",
)

# ================= БАЗА ДАННЫХ =================
def get_db():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    with db_lock:
        conn = get_db()
        c = conn.cursor()
        c.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                first_name TEXT,
                language_code TEXT DEFAULT 'ru',
                balance REAL DEFAULT 0.0,
                referrer_id INTEGER,
                ref_count INTEGER DEFAULT 0,
                ref_rewarded INTEGER DEFAULT 0,
                captcha_passed INTEGER DEFAULT 0,
                last_daily INTEGER DEFAULT 0,
                sponsors_shown INTEGER DEFAULT 0,
                subgram_matched INTEGER DEFAULT 0,
                is_fraud INTEGER DEFAULT 0,
                fraud_reason TEXT DEFAULT '',
                created_at INTEGER
            )
        """)
        c.execute("""
            CREATE TABLE IF NOT EXISTS sponsors (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                channel_id TEXT UNIQUE,
                title TEXT,
                invite_link TEXT
            )
        """)
        c.execute("""
            CREATE TABLE IF NOT EXISTS tasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT,
                url TEXT,
                reward REAL,
                channel_id TEXT DEFAULT '',
                creator_id INTEGER DEFAULT 0,
                remaining INTEGER DEFAULT -1,
                total_count INTEGER DEFAULT -1
            )
        """)
        c.execute("""
            CREATE TABLE IF NOT EXISTS completed_tasks (
                user_id INTEGER,
                task_id INTEGER,
                PRIMARY KEY (user_id, task_id)
            )
        """)
        c.execute("""
            CREATE TABLE IF NOT EXISTS withdrawals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                target_username TEXT,
                amount REAL,
                status TEXT DEFAULT 'pending',
                channel_msg_id INTEGER,
                created_at INTEGER
            )
        """)

        # Безопасные миграции для существующей базы данных
        c.execute("PRAGMA table_info(users)")
        user_cols = [row[1] for row in c.fetchall()]
        migrations = [
            ("language_code", "TEXT DEFAULT 'ru'"),
            ("sponsors_shown", "INTEGER DEFAULT 0"),
            ("subgram_matched", "INTEGER DEFAULT 0"),
            ("is_fraud", "INTEGER DEFAULT 0"),
            ("fraud_reason", "TEXT DEFAULT ''"),
        ]
        for col_name, col_def in migrations:
            if col_name not in user_cols:
                c.execute(f"ALTER TABLE users ADD COLUMN {col_name} {col_def}")

        c.execute("PRAGMA table_info(tasks)")
        task_cols = [row[1] for row in c.fetchall()]
        task_migrations = [
            ("channel_id", "TEXT DEFAULT ''"),
            ("creator_id", "INTEGER DEFAULT 0"),
            ("remaining", "INTEGER DEFAULT -1"),
            ("total_count", "INTEGER DEFAULT -1"),
        ]
        for col_name, col_def in task_migrations:
            if col_name not in task_cols:
                c.execute(f"ALTER TABLE tasks ADD COLUMN {col_name} {col_def}")

        # Гарантируем наличие обязательного канала @newsmolix
        c.execute(
            "INSERT OR IGNORE INTO sponsors (channel_id, title, invite_link) VALUES (?, ?, ?)",
            (REQUIRED_CHANNEL, REQUIRED_CHANNEL_TITLE, REQUIRED_CHANNEL_LINK)
        )
        conn.commit()
        conn.close()

# ================= TELEGRAM API =================
def api_call(method, data=None, timeout=8, retries=2):
    url = f"{BASE_URL}/{method}"
    payload = json.dumps(data).encode("utf-8") if data else None
    headers = {"Content-Type": "application/json"} if data else {}

    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, data=payload, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            err_body = e.read().decode("utf-8", errors="ignore")
            if (
                "query is too old" not in err_body
                and "message is not modified" not in err_body
                and "модерации" not in err_body
            ):
                print(f"⚠️ HTTP {e.code} в {method}: {err_body}")
            try:
                return json.loads(err_body)
            except Exception:
                return {"ok": False, "error_code": e.code}
        except Exception as e:
            if attempt < retries - 1:
                time.sleep(0.35)
            else:
                print(f"⚠️ Сетевая ошибка в {method}: {e}")
    return {"ok": False}

def send_message(chat_id, text, reply_markup=None, disable_preview=True):
    data = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": disable_preview,
    }
    if reply_markup:
        data["reply_markup"] = reply_markup
    return api_call("sendMessage", data)

def edit_message(chat_id, message_id, text, reply_markup=None, disable_preview=True):
    data = {
        "chat_id": chat_id,
        "message_id": message_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": disable_preview,
    }
    if reply_markup:
        data["reply_markup"] = reply_markup
    return api_call("editMessageText", data)

def answer_callback(callback_id, text=None, show_alert=False):
    if not callback_id:
        return
    data = {"callback_query_id": callback_id}
    if text:
        data["text"] = text
        data["show_alert"] = show_alert
    api_call("answerCallbackQuery", data, timeout=2.5, retries=1)

# ================= ПАРАЛЛЕЛЬНАЯ ПРОВЕРКА ПОДПИСОК + АНТИФРОД SUBGRAM =================
def _check_single_channel(user_id, sponsor_row):
    ch_id = sponsor_row["channel_id"]
    res = api_call("getChatMember", {"chat_id": ch_id, "user_id": user_id}, timeout=2.5, retries=1)
    if res and res.get("ok"):
        status = res["result"].get("status", "")
        if status in ("member", "administrator", "creator"):
            return None
    return dict(sponsor_row)

def check_subgram_api(user_id, first_name="", username="", language_code="ru"):
    """
    Запрашивает спонсоров у SubGram за <= 2.5 сек и анализирует антифрод-сигналы.
    Возвращает словарь:
    {
        "unsubscribed": [...],   # Список неподписанных спонсоров для кнопок
        "matched_any": bool,     # Подобрал ли сервис спонсоров (или пользователь уже подписан на них)
        "is_fraud": bool,        # Выявлен ли высокий риск фейкового аккаунта
        "fraud_reason": str      # Причина отклонения от сервиса
    }
    """
    result_info = {
        "unsubscribed": [],
        "matched_any": False,
        "is_fraud": False,
        "fraud_reason": "",
    }

    if not SUBGRAM_API_KEY:
        return result_info

    payload = json.dumps({
        "UserId": str(user_id),
        "ChatId": str(user_id),
        "first_name": first_name or "User",
        "username": username or "",
        "language_code": language_code or "ru",
        "action": "subscribe"
    }).encode("utf-8")

    headers = {
        "Content-Type": "application/json",
        "Auth": SUBGRAM_API_KEY
    }

    try:
        req = urllib.request.Request(SUBGRAM_API_URL, data=payload, headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=2.5) as resp:
            res = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        err_body = e.read().decode("utf-8", errors="ignore")
        try:
            res = json.loads(err_body)
        except Exception:
            return result_info
    except Exception:
        return result_info

    # 1. Проверяем ответ на сообщения о высоком риске фейкового аккаунта
    raw_text = json.dumps(res, ensure_ascii=False).lower()
    msg_text = str(res.get("message") or res.get("error") or res.get("detail") or "")
    for kw in FRAUD_KEYWORDS:
        if kw in raw_text:
            result_info["is_fraud"] = True
            result_info["fraud_reason"] = msg_text or "высокий риск фейкового аккаунта"
            return result_info

    # 2. Разбираем список спонсоров от SubGram
    status = str(res.get("status", "")).lower()
    code = res.get("code")
    raw_list = []
    if isinstance(res.get("result"), dict):
        raw_list = res["result"].get("sponsors") or []
    if not raw_list and isinstance(res.get("sponsors"), list):
        raw_list = res["sponsors"]

    links_fallback = res.get("links") or []

    # Если статус warning/202 — есть спонсоры, на которых нужно подписаться
    if status == "warning" or code == 202:
        sponsors = []
        if isinstance(raw_list, list):
            for idx, item in enumerate(raw_list, 1):
                if isinstance(item, dict):
                    link = item.get("link") or item.get("url") or item.get("invite_link")
                    title = item.get("name") or item.get("title") or f"Спонсор #{idx}"
                    if link and not item.get("subscribed", False):
                        sponsors.append({"title": title, "invite_link": link})
                elif isinstance(item, str) and item.startswith("http"):
                    sponsors.append({"title": f"Спонсор #{idx}", "invite_link": item})
        if not sponsors and links_fallback:
            for idx, link in enumerate(links_fallback, 1):
                sponsors.append({"title": f"Спонсор #{idx}", "invite_link": link})

        if sponsors:
            result_info["unsubscribed"] = sponsors
            result_info["matched_any"] = True
        return result_info

    # Если статус ok/200 и в ответе переданы спонсоры (пользователь уже на них подписан)
    if status == "ok" and (raw_list or links_fallback):
        result_info["matched_any"] = True

    return result_info

def run_parallel_sponsor_check(user_id, user_row):
    """Одновременно проверяет все локальные каналы и SubGram за <= 2.5 сек."""
    with db_lock:
        conn = get_db()
        local_sponsors = conn.execute("SELECT * FROM sponsors").fetchall()
        conn.close()

    futures = {}
    for sp in local_sponsors:
        futures[check_pool.submit(_check_single_channel, user_id, sp)] = ("local", sp["channel_id"])

    subgram_future = check_pool.submit(
        check_subgram_api,
        user_id,
        user_row["first_name"] if user_row else "",
        user_row["username"] if user_row else "",
        user_row["language_code"] if user_row else "ru",
    )

    unsub_local = []
    for fut in as_completed(list(futures.keys()) + [subgram_future], timeout=3.5):
        if fut == subgram_future:
            continue
        try:
            missing = fut.result()
            if missing:
                unsub_local.append(missing)
        except Exception:
            pass

    try:
        sg_info = subgram_future.result(timeout=0.5)
    except Exception:
        sg_info = {"unsubscribed": [], "matched_any": False, "is_fraud": False, "fraud_reason": ""}

    unsub_subgram = sg_info["unsubscribed"]
    total_available = len(local_sponsors) + len(unsub_subgram)

    # Сохраняем телеметрию подбора спонсоров и антифрод-флаг в БД
    with db_lock:
        conn = get_db()
        cur_user = conn.execute(
            "SELECT sponsors_shown, subgram_matched, is_fraud FROM users WHERE user_id = ?",
            (user_id,)
        ).fetchone()
        if cur_user:
            new_shown = max(cur_user["sponsors_shown"] or 0, total_available)
            new_matched = 1 if (cur_user["subgram_matched"] or sg_info["matched_any"] or len(unsub_subgram) > 0) else 0
            new_fraud = 1 if (cur_user["is_fraud"] or sg_info["is_fraud"]) else 0
            if sg_info["is_fraud"] and sg_info["fraud_reason"]:
                conn.execute(
                    """UPDATE users
                       SET sponsors_shown = ?, subgram_matched = ?, is_fraud = ?, fraud_reason = ?
                       WHERE user_id = ?""",
                    (new_shown, new_matched, new_fraud, sg_info["fraud_reason"], user_id)
                )
            else:
                conn.execute(
                    """UPDATE users
                       SET sponsors_shown = ?, subgram_matched = ?, is_fraud = ?
                       WHERE user_id = ?""",
                    (new_shown, new_matched, new_fraud, user_id)
                )
            conn.commit()
        conn.close()

    return unsub_local, unsub_subgram, sg_info

def check_access(chat_id, user_id):
    """Проверяет обязательную подписку на спонсоров и капчу."""
    with db_lock:
        conn = get_db()
        user = conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
        conn.close()

    if not user:
        return False

    unsub_local, unsub_subgram, _ = run_parallel_sponsor_check(user_id, user)

    if unsub_local or unsub_subgram:
        buttons = []
        for sp in unsub_local:
            buttons.append([{"text": f"📢 {sp['title']}", "url": sp["invite_link"]}])
        for sp in unsub_subgram:
            buttons.append([{"text": f"💎 {sp['title']}", "url": sp["invite_link"]}])
        buttons.append([{"text": "✅ Проверить подписки", "callback_data": "check_subs"}])

        send_message(
            chat_id,
            "🔒 <b>Для доступа к боту подпишитесь на спонсоров ниже:</b>

"
            "После подписки на все каналы нажмите кнопку <b>«✅ Проверить подписки»</b>.",
            reply_markup={"inline_keyboard": buttons}
        )
        return False

    if not user["captcha_passed"]:
        send_captcha(chat_id, user_id)
        return False

    return True

def send_captcha(chat_id, user_id):
    a = random.randint(2, 15)
    b = random.randint(2, 15)
    ans = a + b
    captcha_answers[user_id] = ans

    wrongs = set()
    while len(wrongs) < 3:
        w = ans + random.choice([-6, -4, -3, -2, -1, 1, 2, 3, 4, 6])
        if w != ans and w > 0:
            wrongs.add(w)

    options = list(wrongs) + [ans]
    random.shuffle(options)

    row = [{"text": str(opt), "callback_data": f"cap_{opt}"} for opt in options]
    send_message(
        chat_id,
        f"🤖 <b>Проверка на робота</b>

Решите простой пример: сколько будет <b>{a} + {b}</b>?",
        reply_markup={"inline_keyboard": [row]}
    )

def process_referral_reward(user_id):
    """
    Начисляет награду за реферала ТОЛЬКО если:
    1. Не обнаружен высокий риск фейкового аккаунта (is_fraud == 0)
    2. Сервис SubGram успешно подобрал спонсоров (subgram_matched == 1)
    3. Пользователю было показано не меньше MIN_SPONSORS_FOR_REF (4) спонсоров
    """
    with db_lock:
        conn = get_db()
        user = conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
        if not user or user["ref_rewarded"] or not user["referrer_id"]:
            conn.close()
            return

        ref_id = user["referrer_id"]
        shown = user["sponsors_shown"] or 0
        matched = user["subgram_matched"] or 0
        is_fraud = user["is_fraud"] or 0
        fraud_reason = user["fraud_reason"] or ""

        # Фиксируем попытку начисления, чтобы не дублировать уведомления
        conn.execute("UPDATE users SET ref_rewarded = 1 WHERE user_id = ?", (user_id,))

        # Проверка 1: Высокий риск фейкового аккаунта
        if is_fraud:
            conn.commit()
            conn.close()
            reason_display = fraud_reason if fraud_reason else "высокий риск фейкового аккаунта"
            send_message(
                ref_id,
                f"⚠️ По вашей ссылке перешёл пользователь, но система защиты отклонила его "
                f"(причина: <i>{reason_display}</i>).
"
                f"Звёзды за этого реферала не начислены."
            )
            return

        # Проверка 2: Сервис не подобрал спонсоров
        if not matched:
            conn.commit()
            conn.close()
            send_message(
                ref_id,
                "⚠️ По вашей ссылке перешёл пользователь, но рекламный сервис <b>не подобрал для него спонсоров</b>.
"
                "Звёзды за этого реферала не начислены."
            )
            return

        # Проверка 3: Показано меньше 4 спонсоров
        if shown < MIN_SPONSORS_FOR_REF:
            conn.commit()
            conn.close()
            send_message(
                ref_id,
                f"⚠️ По вашей ссылке перешёл пользователь, но для него было доступно меньше "
                f"<b>{MIN_SPONSORS_FOR_REF} спонсоров</b> (показано: {shown}).
"
                f"Звёзды за этого реферала не начислены."
            )
            return

        # Все проверки пройдены — начисляем награду
        conn.execute(
            "UPDATE users SET balance = balance + ?, ref_count = ref_count + 1 WHERE user_id = ?",
            (REF_REWARD, ref_id)
        )
        conn.commit()
        conn.close()

    send_message(
        ref_id,
        f"🎉 <b>Новый засчитанный реферал!</b>
"
        f"Пользователь прошёл все проверки, на ваш баланс начислено <b>+{REF_REWARD:.1f}⭐️</b>!"
    )

# ================= МЕНЮ И РАЗДЕЛЫ =================
def get_main_keyboard(user_id):
    kb = [
        [{"text": "💰 Баланс"}, {"text": "👥 Заработать звёзды"}],
        [{"text": "📋 Задания"}, {"text": "📢 Заказать рекламу"}],
        [{"text": "🎁 Ежедневный бонус"}, {"text": "🏆 Топ рефералов"}],
        [{"text": "💸 Вывести звезды"}]
    ]
    if user_id == ADMIN_ID:
        kb.append([{"text": "⚙️ Админ-панель"}])
    return {"keyboard": kb, "resize_keyboard": True}

def send_main_menu(chat_id, user_id):
    send_message(
        chat_id,
        f"🌟 <b>Добро пожаловать в главное меню!</b>

"
        f"• Приглашайте друзей и получайте <b>+{REF_REWARD:.0f}⭐️</b> за каждого активного реферала
"
        f"• Выполняйте задания и забирайте ежедневный бонус <b>+{DAILY_REWARD:.0f}⭐️</b>
"
        f"• Продвигайте свой Telegram-канал на бирже заданий
"
        f"• Выводите звёзды от <b>{min(WITHDRAW_AMOUNTS)}⭐️</b> прямо на свой аккаунт!",
        reply_markup=get_main_keyboard(user_id)
    )

def handle_balance(chat_id, user_id):
    with db_lock:
        conn = get_db()
        user = conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
        wd_sum = conn.execute(
            "SELECT COALESCE(SUM(amount), 0) FROM withdrawals WHERE user_id = ? AND status = 'paid'",
            (user_id,)
        ).fetchone()[0]
        conn.close()
    if not user:
        return
    send_message(
        chat_id,
        f"💰 <b>Ваш профиль</b>

"
        f"🆔 Ваш ID: <code>{user_id}</code>
"
        f"⭐️ Текущий баланс: <b>{user['balance']:.1f}⭐️</b>
"
        f"👥 Засчитано рефералов: <b>{user['ref_count']}</b>
"
        f"💸 Всего выведено: <b>{wd_sum:.0f}⭐️</b>",
        reply_markup={
            "inline_keyboard": [[{"text": "💸 Вывести звезды", "callback_data": "start_withdraw"}]]
        }
    )

def handle_referral_info(chat_id, user_id, bot_username):
    with db_lock:
        conn = get_db()
        user = conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
        conn.close()
    ref_link = f"https://t.me/{bot_username}?start={user_id}"
    send_message(
        chat_id,
        f"👥 <b>Партнёрская программа</b>

"
        f"Приглашайте друзей по своей персональной ссылке и получайте <b>+{REF_REWARD:.0f}⭐️</b> за каждого!

"
        f"📌 <b>Условия засчитывания реферала:</b>
"
        f"• Друг впервые запускает бота по вашей ссылке
"
        f"• Сервис подбирает для него от <b>{MIN_SPONSORS_FOR_REF} спонсоров</b> без риска фейка
"
        f"• Друг подписывается на всех спонсоров и проходит капчу

"
        f"🔗 <b>Ваша реферальная ссылка:</b>
<code>{ref_link}</code>

"
        f"📊 Засчитано рефералов: <b>{user['ref_count'] if user else 0}</b>"
    )

def handle_daily(chat_id, user_id):
    now = int(time.time())
    with db_lock:
        conn = get_db()
        user = conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
        if not user:
            conn.close()
            return
        diff = now - (user["last_daily"] or 0)
        if diff < 86400:
            rem = 86400 - diff
            hrs = rem // 3600
            mins = (rem % 3600) // 60
            conn.close()
            send_message(
                chat_id,
                f"⏳ Вы уже забирали ежедневный бонус.
"
                f"Следующий бонус будет доступен через <b>{hrs} ч. {mins} мин.</b>"
            )
            return
        conn.execute(
            "UPDATE users SET balance = balance + ?, last_daily = ? WHERE user_id = ?",
            (DAILY_REWARD, now, user_id)
        )
        conn.commit()
        conn.close()
    send_message(chat_id, f"🎁 Поздравляем! Вы получили ежедневный бонус <b>+{DAILY_REWARD:.1f}⭐️</b>!")

def handle_top(chat_id):
    with db_lock:
        conn = get_db()
        rows = conn.execute(
            "SELECT first_name, username, ref_count FROM users WHERE ref_count > 0 ORDER BY ref_count DESC LIMIT 10"
        ).fetchall()
        conn.close()

    if not rows:
        send_message(chat_id, "🏆 <b>Топ рефоводов пока пуст.</b> Пригласите первого друга и возглавьте рейтинг!")
        return

    medals = ["🥇", "🥈", "🥉"]
    lines = ["🏆 <b>Топ-10 пригласивших пользователей:</b>
"]
    for idx, r in enumerate(rows, 1):
        prefix = medals[idx - 1] if idx <= 3 else f"{idx}."
        name = r["first_name"] or r["username"] or "Пользователь"
        lines.append(f"{prefix} <b>{name}</b> — {r['ref_count']} реф.")
    send_message(chat_id, "
".join(lines))

# ================= ЗАДАНИЯ И БИРЖА РЕКЛАМЫ =================
def handle_tasks(chat_id, user_id):
    task_open_times[user_id] = time.time()
    with db_lock:
        conn = get_db()
        tasks = conn.execute("""
            SELECT * FROM tasks
            WHERE (remaining = -1 OR remaining > 0)
              AND creator_id != ?
              AND id NOT IN (SELECT task_id FROM completed_tasks WHERE user_id = ?)
            ORDER BY id DESC LIMIT 15
        """, (user_id, user_id)).fetchall()
        conn.close()

    if not tasks:
        send_message(
            chat_id,
            "📋 <b>Доступных заданий пока нет.</b>

"
            "Загляните позже или разместите собственный заказ через кнопку «📢 Заказать рекламу»!"
        )
        return

    send_message(chat_id, f"📋 <b>Доступные задания ({len(tasks)} шт.):</b>")
    for t in tasks:
        rem_text = f"
👥 Осталось мест: <b>{t['remaining']} из {t['total_count']}</b>" if t["remaining"] > 0 else ""
        btn_text = (
            f"✅ Проверить подписку и забрать +{t['reward']:.1f}⭐️"
            if t["channel_id"]
            else f"✅ Забрать +{t['reward']:.1f}⭐️"
        )
        send_message(
            chat_id,
            f"📌 <b>{t['title']}</b>
"
            f"💰 Награда за выполнение: <b>+{t['reward']:.1f}⭐️</b>{rem_text}",
            reply_markup={
                "inline_keyboard": [
                    [{"text": "🔗 Перейти к заданию", "url": t["url"]}],
                    [{"text": btn_text, "callback_data": f"done_task_{t['id']}"}]
                ]
            }
        )

def start_create_ad(chat_id, user_id):
    with db_lock:
        conn = get_db()
        user = conn.execute("SELECT balance FROM users WHERE user_id = ?", (user_id,)).fetchone()
        conn.close()

    min_cost = AD_PRICE_PER_SUB * MIN_AD_SUBS
    bal = user["balance"] if user else 0.0
    if bal < min_cost:
        send_message(
            chat_id,
            f"📢 <b>Биржа рекламы для вашего канала</b>

"
            f"• Цена за 1 живого подписчика: <b>{AD_PRICE_PER_SUB:.0f}⭐️</b>
"
            f"• Минимальный заказ: <b>{MIN_AD_SUBS} подписчиков ({min_cost:.0f}⭐️)</b>
"
            f"• Оплата списывается с вашего внутреннего баланса

"
            f"❌ На вашем балансе сейчас <b>{bal:.1f}⭐️</b>. Пригласите друзей, чтобы накопить звёзды!"
        )
        return

    user_states[user_id] = {"step": "ad_channel"}
    send_message(
        chat_id,
        f"📢 <b>Создание рекламного задания</b>

"
        f"1️⃣ Добавьте этого бота <b>администратором</b> в ваш Telegram-канал (нужно для автоматической проверки подписок).
"
        f"2️⃣ Отправьте сюда <b>@username</b> вашего канала (например, <code>@mychannel</code>).

"
        f"<i>Для отмены отправьте /cancel</i>"
    )

# ================= ВЫВОД ЗВЁЗД =================
def start_withdraw_flow(chat_id, user_id):
    with db_lock:
        conn = get_db()
        user = conn.execute("SELECT balance FROM users WHERE user_id = ?", (user_id,)).fetchone()
        conn.close()

    bal = user["balance"] if user else 0.0
    if bal < min(WITHDRAW_AMOUNTS):
        send_message(
            chat_id,
            f"💸 <b>Вывод звёзд</b>

"
            f"Минимальная сумма для вывода: <b>{min(WITHDRAW_AMOUNTS)}⭐️</b>
"
            f"Ваш текущий баланс: <b>{bal:.1f}⭐️</b>

"
            f"Приглашайте друзей и выполняйте задания, чтобы накопить на вывод!"
        )
        return

    user_states[user_id] = {"step": "withdraw_username"}
    send_message(
        chat_id,
        "💸 <b>Оформление заявки на вывод звёзд</b>

"
        "Отправьте ваш <b>@username</b> в Telegram, на который нужно отправить звёзды:
"
        "<i>(Убедитесь, что у вас не закрыт приём звёзд/подарков и указан верный юзернейм)</i>"
    )

# ================= АДМИН-ПАНЕЛЬ =================
def send_admin_panel(chat_id):
    now = int(time.time())
    day_ago = now - 86400
    with db_lock:
        conn = get_db()
        total_users = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        new_users_24h = conn.execute("SELECT COUNT(*) FROM users WHERE created_at >= ?", (day_ago,)).fetchone()[0]
        fraud_users = conn.execute("SELECT COUNT(*) FROM users WHERE is_fraud = 1").fetchone()[0]
        total_bal = conn.execute("SELECT COALESCE(SUM(balance), 0) FROM users").fetchone()[0]
        pending_wd = conn.execute("SELECT COUNT(*) FROM withdrawals WHERE status = 'pending'").fetchone()[0]
        paid_wd_sum = conn.execute("SELECT COALESCE(SUM(amount), 0) FROM withdrawals WHERE status = 'paid'").fetchone()[0]
        active_tasks = conn.execute("SELECT COUNT(*) FROM tasks WHERE remaining = -1 OR remaining > 0").fetchone()[0]
        conn.close()

    send_message(
        chat_id,
        f"⚙️ <b>Панель администратора</b>

"
        f"👥 Всего пользователей: <b>{total_users}</b> (+{new_users_24h} за 24ч)
"
        f"🚫 Отсечено фейков (SubGram): <b>{fraud_users}</b>
"
        f"💰 Общий баланс юзеров: <b>{total_bal:.1f}⭐️</b>
"
        f"⏳ Заявок на вывод в ожидании: <b>{pending_wd}</b>
"
        f"✅ Выплачено всего: <b>{paid_wd_sum:.0f}⭐️</b>
"
        f"📋 Активных заданий: <b>{active_tasks}</b>
"
        f"🔌 SubGram API: <b>{'Подключён' if SUBGRAM_API_KEY else 'Отключён'}</b>",
        reply_markup={
            "inline_keyboard": [
                [{"text": "➕ Добавить спонсора", "callback_data": "adm_add_sp"},
                 {"text": "🗑 Удалить спонсора", "callback_data": "adm_del_sp"}],
                [{"text": "➕ Добавить задание", "callback_data": "adm_add_task"},
                 {"text": "🗑 Удалить задание", "callback_data": "adm_del_task"}],
                [{"text": "📢 Сделать рассылку", "callback_data": "adm_broadcast"}]
            ]
        }
    )

# ================= ОБРАБОТЧИКИ CALLBACK =================
def handle_callback(cb, bot_username):
    cb_id = cb.get("id")
    data = cb.get("data", "")
    from_user = cb.get("from", {})
    user_id = from_user.get("id")
    msg = cb.get("message", {})
    chat_id = msg.get("chat", {}).get("id", user_id)
    msg_id = msg.get("message_id")

    # 1. Управление выплатами в канале @platimolix
    if data.startswith("wd_pay_") or data.startswith("wd_cancel_"):
        if user_id != ADMIN_ID:
            answer_callback(cb_id, "⛔ Управлять выплатами может только администратор!", show_alert=True)
            return

        answer_callback(cb_id, "Обновляю статус заявки...")
        is_pay = data.startswith("wd_pay_")
        try:
            wd_id = int(data.split("_")[-1])
        except ValueError:
            return

        with db_lock:
            conn = get_db()
            wd = conn.execute("SELECT * FROM withdrawals WHERE id = ?", (wd_id,)).fetchone()
            if not wd or wd["status"] != "pending":
                conn.close()
                return

            new_status = "paid" if is_pay else "canceled"
            conn.execute("UPDATE withdrawals SET status = ? WHERE id = ?", (new_status, wd_id))
            if not is_pay:
                conn.execute(
                    "UPDATE users SET balance = balance + ? WHERE user_id = ?",
                    (wd["amount"], wd["user_id"])
                )
            conn.commit()
            conn.close()

        status_line = "✅ <b>Статус: Выплачено</b>" if is_pay else "❌ <b>Статус: Отменено (звёзды возвращены)</b>"
        edit_message(
            chat_id,
            msg_id,
            f"💸 <b>Заявка на вывод #{wd_id}</b>

"
            f"👤 Получатель: {wd['target_username']}
"
            f"🆔 ID пользователя: <code>{wd['user_id']}</code>
"
            f"⭐️ Сумма: <b>{wd['amount']:.0f}⭐️</b>

"
            f"{status_line}"
        )

        if is_pay:
            send_message(
                wd["user_id"],
                f"✅ Ваша заявка <b>#{wd_id}</b> на вывод <b>{wd['amount']:.0f}⭐️</b> успешно выплачена! Проверьте баланс звёзд."
            )
        else:
            send_message(
                wd["user_id"],
                f"❌ Ваша заявка <b>#{wd_id}</b> на вывод <b>{wd['amount']:.0f}⭐️</b> была отменена администратором. "
                f"Звёзды возвращены на ваш баланс в боте."
            )
        return

    # 2. Мгновенная параллельная проверка подписок
    if data == "check_subs":
        answer_callback(cb_id, "Проверяю подписки...")
        with db_lock:
            conn = get_db()
            user = conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
            conn.close()

        if not user:
            return

        unsub_local, unsub_subgram, _ = run_parallel_sponsor_check(user_id, user)

        if unsub_local or unsub_subgram:
            buttons = []
            for sp in unsub_local:
                buttons.append([{"text": f"📢 {sp['title']}", "url": sp["invite_link"]}])
            for sp in unsub_subgram:
                buttons.append([{"text": f"💎 {sp['title']}", "url": sp["invite_link"]}])
            buttons.append([{"text": "✅ Проверить подписки", "callback_data": "check_subs"}])

            edit_message(
                chat_id,
                msg_id,
                "❌ <b>Вы подписались не на всех спонсоров!</b>

"
                "Подпишитесь на оставшиеся каналы ниже и снова нажмите <b>«✅ Проверить подписки»</b>:",
                reply_markup={"inline_keyboard": buttons}
            )
            return

        edit_message(chat_id, msg_id, "✅ <b>Все обязательные подписки подтверждены!</b>")
        if not user["captcha_passed"]:
            send_captcha(chat_id, user_id)
        else:
            send_main_menu(chat_id, user_id)
        return

    # 3. Капча
    if data.startswith("cap_"):
        answer_callback(cb_id)
        try:
            chosen = int(data.split("_")[1])
        except (IndexError, ValueError):
            return

        expected = captcha_answers.get(user_id)
        if expected is None or chosen != expected:
            send_captcha(chat_id, user_id)
            return

        captcha_answers.pop(user_id, None)
        with db_lock:
            conn = get_db()
            conn.execute("UPDATE users SET captcha_passed = 1 WHERE user_id = ?", (user_id,))
            conn.commit()
            conn.close()

        edit_message(chat_id, msg_id, "✅ <b>Проверка на робота успешно пройдена!</b>")
        process_referral_reward(user_id)
        send_main_menu(chat_id, user_id)
        return

    # 4. Выполнение задания
    if data.startswith("done_task_"):
        try:
            task_id = int(data.split("_")[2])
        except (IndexError, ValueError):
            answer_callback(cb_id)
            return

        with db_lock:
            conn = get_db()
            task = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            already = conn.execute(
                "SELECT 1 FROM completed_tasks WHERE user_id = ? AND task_id = ?",
                (user_id, task_id)
            ).fetchone()
            conn.close()

        if not task or (task["remaining"] != -1 and task["remaining"] <= 0):
            answer_callback(cb_id, "❌ Это задание уже завершено!", show_alert=True)
            return
        if already:
            answer_callback(cb_id, "✅ Вы уже выполнили это задание!", show_alert=True)
            return

        if task["channel_id"]:
            res = api_call("getChatMember", {"chat_id": task["channel_id"], "user_id": user_id}, timeout=2.5, retries=1)
            status = res.get("result", {}).get("status", "") if res and res.get("ok") else ""
            if status not in ("member", "administrator", "creator"):
                answer_callback(cb_id, "❌ Вы ещё не подписались на канал из задания!", show_alert=True)
                return
        else:
            opened = task_open_times.get(user_id, 0)
            if time.time() - opened < 15:
                answer_callback(cb_id, "⏳ Подождите 15 секунд после перехода по ссылке!", show_alert=True)
                return

        answer_callback(cb_id, f"+{task['reward']:.1f}⭐️ начислено!")
        creator_notify = None

        with db_lock:
            conn = get_db()
            already2 = conn.execute(
                "SELECT 1 FROM completed_tasks WHERE user_id = ? AND task_id = ?",
                (user_id, task_id)
            ).fetchone()
            task2 = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if already2 or not task2 or (task2["remaining"] != -1 and task2["remaining"] <= 0):
                conn.close()
                return

            conn.execute("INSERT INTO completed_tasks (user_id, task_id) VALUES (?, ?)", (user_id, task_id))
            conn.execute(
                "UPDATE users SET balance = balance + ? WHERE user_id = ?",
                (task2["reward"], user_id)
            )
            if task2["remaining"] > 0:
                new_rem = task2["remaining"] - 1
                conn.execute("UPDATE tasks SET remaining = ? WHERE id = ?", (new_rem, task_id))
                if new_rem == 0 and task2["creator_id"]:
                    creator_notify = (task2["creator_id"], task2["title"], task2["total_count"])
            conn.commit()
            conn.close()

        edit_message(
            chat_id,
            msg_id,
            f"✅ Задание <b>«{task['title']}»</b> выполнено! На ваш баланс начислено <b>+{task['reward']:.1f}⭐️</b>"
        )
        if creator_notify:
            send_message(
                creator_notify[0],
                f"🎉 <b>Ваш рекламный заказ полностью выполнен!</b>
"
                f"Задание <b>«{creator_notify[1]}»</b> выполнили все <b>{creator_notify[2]}</b> подписчиков."
            )
        return

    # 5. Вывод звёзд
    if data == "start_withdraw":
        answer_callback(cb_id)
        start_withdraw_flow(chat_id, user_id)
        return

    if data.startswith("wd_amt_"):
        answer_callback(cb_id)
        try:
            amt = int(data.split("_")[2])
        except (IndexError, ValueError):
            return

        if amt not in WITHDRAW_AMOUNTS:
            return

        state = user_states.get(user_id, {})
        target_username = state.get("target_username")
        if not target_username:
            send_message(chat_id, "❌ Сессия оформления вывода истекла. Нажмите «💸 Вывести звезды» заново.")
            return

        with db_lock:
            conn = get_db()
            user = conn.execute("SELECT balance FROM users WHERE user_id = ?", (user_id,)).fetchone()
            if not user or user["balance"] < amt:
                conn.close()
                send_message(chat_id, "❌ Недостаточно звёзд на балансе!")
                return

            conn.execute("UPDATE users SET balance = balance - ? WHERE user_id = ?", (amt, user_id))
            cur = conn.execute(
                "INSERT INTO withdrawals (user_id, target_username, amount, status, created_at) VALUES (?, ?, ?, 'pending', ?)",
                (user_id, target_username, amt, int(time.time()))
            )
            wd_id = cur.lastrowid
            conn.commit()
            conn.close()

        user_states.pop(user_id, None)
        edit_message(
            chat_id,
            msg_id,
            f"✅ <b>Заявка на вывод #{wd_id} создана!</b>

"
            f"👤 Получатель: <b>{target_username}</b>
"
            f"⭐️ Сумма: <b>{amt}⭐️</b>
"
            f"⏳ Статус: <b>Ожидает выплаты администратором</b>

"
            f"Вы получите уведомление сразу после отправки звёзд!"
        )

        send_message(
            PAYOUT_CHANNEL,
            f"💸 <b>Новая заявка на вывод #{wd_id}</b>

"
            f"👤 Получатель: {target_username}
"
            f"🆔 ID пользователя: <code>{user_id}</code>
"
            f"⭐️ Сумма: <b>{amt}⭐️</b>

"
            f"⏳ <b>Статус: Ожидает выплаты</b>",
            reply_markup={
                "inline_keyboard": [[
                    {"text": "✅ Выплачено", "callback_data": f"wd_pay_{wd_id}"},
                    {"text": "❌ Отменить", "callback_data": f"wd_cancel_{wd_id}"}
                ]]
            }
        )
        return

    # 6. Админ-панель
    if user_id == ADMIN_ID and data.startswith("adm_"):
        answer_callback(cb_id)
        if data == "adm_add_sp":
            user_states[user_id] = {"step": "adm_sp_ch"}
            send_message(chat_id, "Введите <code>@username</code> или ID канала-спонсора (бот должен быть там админом):")
        elif data == "adm_del_sp":
            with db_lock:
                conn = get_db()
                rows = conn.execute("SELECT * FROM sponsors WHERE channel_id != ?", (REQUIRED_CHANNEL,)).fetchall()
                conn.close()
            if not rows:
                send_message(chat_id, "Дополнительных спонсоров нет (обязательный канал @newsmolix защищён от удаления).")
                return
            btns = [[{"text": f"❌ {r['title']} ({r['channel_id']})", "callback_data": f"del_sp_{r['id']}"}] for r in rows]
            send_message(chat_id, "Выберите спонсора для удаления:", reply_markup={"inline_keyboard": btns})
        elif data == "adm_add_task":
            user_states[user_id] = {"step": "adm_task_title"}
            send_message(chat_id, "Введите название нового задания:")
        elif data == "adm_del_task":
            with db_lock:
                conn = get_db()
                rows = conn.execute("SELECT * FROM tasks ORDER BY id DESC LIMIT 20").fetchall()
                conn.close()
            if not rows:
                send_message(chat_id, "Активных заданий нет.")
                return
            btns = [[{"text": f"❌ #{r['id']} {r['title'][:28]}", "callback_data": f"del_task_{r['id']}"}] for r in rows]
            send_message(chat_id, "Выберите задание для удаления:", reply_markup={"inline_keyboard": btns})
        elif data == "adm_broadcast":
            user_states[user_id] = {"step": "adm_broadcast"}
            send_message(chat_id, "Отправьте текст рассылки для всех пользователей (поддерживается HTML, для отмены — /cancel):")
        return

    if user_id == ADMIN_ID and data.startswith("del_sp_"):
        answer_callback(cb_id, "Спонсор удалён")
        sp_id = int(data.split("_")[2])
        with db_lock:
            conn = get_db()
            conn.execute("DELETE FROM sponsors WHERE id = ? AND channel_id != ?", (sp_id, REQUIRED_CHANNEL))
            conn.commit()
            conn.close()
        edit_message(chat_id, msg_id, "✅ Спонсор успешно удалён.")
        return

    if user_id == ADMIN_ID and data.startswith("del_task_"):
        answer_callback(cb_id, "Задание удалено")
        t_id = int(data.split("_")[2])
        with db_lock:
            conn = get_db()
            conn.execute("DELETE FROM tasks WHERE id = ?", (t_id,))
            conn.commit()
            conn.close()
        edit_message(chat_id, msg_id, "✅ Задание успешно удалено.")
        return

# ================= ОБРАБОТЧИК СООБЩЕНИЙ =================
def handle_message(msg, bot_username):
    chat_id = msg.get("chat", {}).get("id")
    from_user = msg.get("from", {})
    user_id = from_user.get("id")
    text = (msg.get("text") or "").strip()

    if not user_id or not text or msg.get("chat", {}).get("type") != "private":
        return

    # Регистрация нового пользователя и фиксация реферера
    ref_id = None
    if text.startswith("/start"):
        parts = text.split(maxsplit=1)
        if len(parts) > 1 and parts[1].isdigit():
            cand = int(parts[1])
            if cand != user_id:
                ref_id = cand

    with db_lock:
        conn = get_db()
        existing = conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
        if not existing:
            conn.execute(
                """INSERT INTO users (user_id, username, first_name, language_code, referrer_id, created_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (
                    user_id,
                    from_user.get("username", ""),
                    from_user.get("first_name", ""),
                    from_user.get("language_code", "ru"),
                    ref_id,
                    int(time.time())
                )
            )
        else:
            conn.execute(
                "UPDATE users SET username = ?, first_name = ? WHERE user_id = ?",
                (from_user.get("username", ""), from_user.get("first_name", ""), user_id)
            )
        conn.commit()
        conn.close()

    if text == "/cancel":
        user_states.pop(user_id, None)
        send_message(chat_id, "❌ Действие отменено.", reply_markup=get_main_keyboard(user_id))
        return

    # Пошаговые сценарии (FSM)
    state = user_states.get(user_id)
    if state:
        step = state.get("step")

        if step == "withdraw_username":
            clean = text.replace("https://t.me/", "").replace("http://t.me/", "").replace("t.me/", "").strip()
            if not clean.startswith("@"):
                clean = "@" + clean
            if not re.match(r"^@[A-Za-z0-9_]{4,32}$", clean):
                send_message(chat_id, "❌ Некорректный юзернейм. Отправьте в формате <code>@username</code> (или /cancel):")
                return

            with db_lock:
                conn = get_db()
                user = conn.execute("SELECT balance FROM users WHERE user_id = ?", (user_id,)).fetchone()
                conn.close()
            bal = user["balance"] if user else 0.0

            row = []
            for amt in WITHDRAW_AMOUNTS:
                if bal >= amt:
                    row.append({"text": f"{amt}⭐️", "callback_data": f"wd_amt_{amt}"})
            if not row:
                user_states.pop(user_id, None)
                send_message(chat_id, f"❌ Недостаточно звёзд на балансе (минимум {min(WITHDRAW_AMOUNTS)}⭐️).")
                return

            user_states[user_id] = {"step": "withdraw_amount", "target_username": clean}
            send_message(
                chat_id,
                f"👤 Получатель: <b>{clean}</b>
"
                f"💰 Доступный баланс: <b>{bal:.1f}⭐️</b>

"
                f"Выберите сумму для вывода:",
                reply_markup={"inline_keyboard": [row]}
            )
            return

        if step == "ad_channel":
            ch = text.replace("https://t.me/", "").replace("http://t.me/", "").replace("t.me/", "").strip()
            if not ch.startswith("@"):
                ch = "@" + ch
            chat_info = api_call("getChat", {"chat_id": ch}, timeout=4, retries=1)
            if not chat_info or not chat_info.get("ok"):
                send_message(chat_id, "❌ Канал не найден. Проверьте <code>@username</code> и попробуйте снова (или /cancel):")
                return

            me = api_call("getMe", timeout=4, retries=1)
            bot_id = me.get("result", {}).get("id") if me and me.get("ok") else None
            member = api_call("getChatMember", {"chat_id": ch, "user_id": bot_id}, timeout=4, retries=1)
            st = member.get("result", {}).get("status", "") if member and member.get("ok") else ""
            if st not in ("administrator", "creator"):
                send_message(
                    chat_id,
                    f"❌ Бот не является администратором канала <b>{ch}</b>!
"
                    f"Добавьте бота в администраторы канала и отправьте <code>{ch}</code> ещё раз (или /cancel):"
                )
                return

            ch_title = chat_info["result"].get("title", ch)
            user_states[user_id] = {
                "step": "ad_count",
                "channel_id": ch,
                "channel_title": ch_title,
                "url": f"https://t.me/{ch.lstrip('@')}"
            }
            send_message(
                chat_id,
                f"✅ Канал <b>{ch_title}</b> ({ch}) успешно проверен!

"
                f"Введите нужное количество подписчиков (минимум <b>{MIN_AD_SUBS}</b>, стоимость: <b>{AD_PRICE_PER_SUB:.0f}⭐️</b> за 1 чел.):"
            )
            return

        if step == "ad_count":
            if not text.isdigit() or int(text) < MIN_AD_SUBS:
                send_message(chat_id, f"❌ Введите целое число от <b>{MIN_AD_SUBS}</b> (или /cancel):")
                return

            count = int(text)
            total_cost = count * AD_PRICE_PER_SUB

            with db_lock:
                conn = get_db()
                user = conn.execute("SELECT balance FROM users WHERE user_id = ?", (user_id,)).fetchone()
                if not user or user["balance"] < total_cost:
                    bal = user["balance"] if user else 0.0
                    conn.close()
                    send_message(
                        chat_id,
                        f"❌ Недостаточно звёзд! Нужно <b>{total_cost:.0f}⭐️</b>, а на вашем балансе <b>{bal:.1f}⭐️</b>.
"
                        f"Введите меньшее количество или отправьте /cancel:"
                    )
                    return

                conn.execute("UPDATE users SET balance = balance - ? WHERE user_id = ?", (total_cost, user_id))
                conn.execute(
                    """INSERT INTO tasks (title, url, reward, channel_id, creator_id, remaining, total_count)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (
                        f"Подписка на {state['channel_title']}",
                        state["url"],
                        AD_WORKER_REWARD,
                        state["channel_id"],
                        user_id,
                        count,
                        count
                    )
                )
                conn.commit()
                conn.close()

            user_states.pop(user_id, None)
            send_message(
                chat_id,
                f"🚀 <b>Рекламная кампания успешно запущена!</b>

"
                f"📢 Канал: <b>{state['channel_title']}</b> ({state['channel_id']})
"
                f"👥 Заказано подписчиков: <b>{count}</b>
"
                f"💸 Списано с баланса: <b>{total_cost:.0f}⭐️</b>

"
                f"Задание уже опубликовано в разделе «📋 Задания»!"
            )
            return

        if user_id == ADMIN_ID:
            if step == "adm_sp_ch":
                ch = text if text.startswith("@") or text.startswith("-100") else "@" + text
                user_states[user_id] = {"step": "adm_sp_title", "ch": ch}
                send_message(chat_id, "Введите название кнопки для спонсора:")
                return
            if step == "adm_sp_title":
                user_states[user_id]["title"] = text
                user_states[user_id]["step"] = "adm_sp_link"
                send_message(chat_id, "Отправьте пригласительную ссылку на канал (https://t.me/...):")
                return
            if step == "adm_sp_link":
                with db_lock:
                    conn = get_db()
                    conn.execute(
                        "INSERT OR REPLACE INTO sponsors (channel_id, title, invite_link) VALUES (?, ?, ?)",
                        (state["ch"], state["title"], text)
                    )
                    conn.commit()
                    conn.close()
                user_states.pop(user_id, None)
                send_message(chat_id, "✅ Спонсор успешно добавлен!")
                return
            if step == "adm_task_title":
                user_states[user_id] = {"step": "adm_task_url", "title": text}
                send_message(chat_id, "Отправьте ссылку для выполнения задания:")
                return
            if step == "adm_task_url":
                user_states[user_id]["url"] = text
                user_states[user_id]["step"] = "adm_task_rew"
                send_message(chat_id, "Введите награду в звёздах (например, 1.5):")
                return
            if step == "adm_task_rew":
                try:
                    rew = float(text.replace(",", "."))
                except ValueError:
                    send_message(chat_id, "❌ Введите корректное число!")
                    return
                with db_lock:
                    conn = get_db()
                    conn.execute(
                        "INSERT INTO tasks (title, url, reward) VALUES (?, ?, ?)",
                        (state["title"], state["url"], rew)
                    )
                    conn.commit()
                    conn.close()
                user_states.pop(user_id, None)
                send_message(chat_id, "✅ Задание успешно добавлено!")
                return
            if step == "adm_broadcast":
                user_states.pop(user_id, None)
                with db_lock:
                    conn = get_db()
                    users = conn.execute("SELECT user_id FROM users").fetchall()
                    conn.close()
                sent = 0
                for u in users:
                    r = send_message(u["user_id"], text)
                    if r and r.get("ok"):
                        sent += 1
                    time.sleep(0.04)
                send_message(chat_id, f"✅ Рассылка завершена! Доставлено: <b>{sent}</b> из {len(users)}.")
                return

    # Обязательная проверка ОП и капчи
    if not check_access(chat_id, user_id):
        return

    if text == "/start":
        send_main_menu(chat_id, user_id)
    elif text == "💰 Баланс":
        handle_balance(chat_id, user_id)
    elif text == "👥 Заработать звёзды":
        handle_referral_info(chat_id, user_id, bot_username)
    elif text == "📋 Задания":
        handle_tasks(chat_id, user_id)
    elif text == "📢 Заказать рекламу":
        start_create_ad(chat_id, user_id)
    elif text == "🎁 Ежедневный бонус":
        handle_daily(chat_id, user_id)
    elif text == "🏆 Топ рефералов":
        handle_top(chat_id)
    elif text == "💸 Вывести звезды":
        start_withdraw_flow(chat_id, user_id)
    elif text == "⚙️ Админ-панель" and user_id == ADMIN_ID:
        send_admin_panel(chat_id)
    else:
        send_main_menu(chat_id, user_id)

# ================= ТОЧКА ВХОДА =================
def main():
    init_db()
    me = api_call("getMe")
    if not me or not me.get("ok"):
        print("❌ Ошибка подключения к Telegram API. Проверьте BOT_TOKEN!")
        return

    bot_username = me["result"]["username"]
    print(f"✅ Бот @{bot_username} запущен (многопоточная проверка + антифрод SubGram)!")

    offset = 0
    while True:
        try:
            updates = api_call("getUpdates", {"offset": offset, "timeout": 25}, timeout=30, retries=1)
            if updates and updates.get("ok"):
                for upd in updates.get("result", []):
                    offset = upd["update_id"] + 1
                    if "callback_query" in upd:
                        worker_pool.submit(handle_callback, upd["callback_query"], bot_username)
                    elif "message" in upd:
                        worker_pool.submit(handle_message, upd["message"], bot_username)
        except Exception as e:
            print(f"⚠️ Ошибка в цикле polling: {e}")
            time.sleep(2)

if __name__ == "__main__":
    main()
