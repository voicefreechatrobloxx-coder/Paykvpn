import telebot
from telebot import types
import sqlite3
import logging
import random
import string
import time
from datetime import datetime, timedelta

TOKEN = "8645289957:AAFLsJ42X0lRh-tjUPoqwqAYtM3njFhyU9M"
ADMIN_ID = 8460176535
bot = telebot.TeleBot(TOKEN)

DB_PATH = "vpn_bot.db"
logging.basicConfig(level=logging.INFO)

# ------------------- UTC helpers -------------------
def now_utc():
    return datetime.utcnow()

def parse_sqlite_datetime(dt_str):
    """Универсальный парсинг даты из SQLite (с микросекундами или без)."""
    for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(dt_str, fmt)
        except ValueError:
            continue
    raise ValueError(f"Неизвестный формат даты: {dt_str}")

# ------------------- DB initialization -------------------
def init_db():
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute('''
        CREATE TABLE IF NOT EXISTS payments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            package TEXT NOT NULL,
            payment_id TEXT NOT NULL,
            created_at TIMESTAMP NOT NULL,
            expires_at TIMESTAMP NOT NULL
        )
    ''')
    c.execute('''
        CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY,
            first_seen TIMESTAMP NOT NULL,
            last_activity TIMESTAMP NOT NULL
        )
    ''')
    c.execute('''
        CREATE TABLE IF NOT EXISTS promocodes (
            code TEXT PRIMARY KEY,
            package TEXT NOT NULL,
            uses_limit INTEGER,
            used_count INTEGER DEFAULT 0,
            created_at TIMESTAMP NOT NULL,
            expires_at TIMESTAMP NOT NULL
        )
    ''')
    # Индекс для ускорения запросов по expires_at
    c.execute('CREATE INDEX IF NOT EXISTS idx_expires ON payments(expires_at)')
    conn.commit()
    conn.close()

# ------------------- User helpers -------------------
def add_user(user_id):
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    now = now_utc()
    c.execute('SELECT user_id FROM users WHERE user_id = ?', (user_id,))
    if c.fetchone() is None:
        c.execute('INSERT INTO users (user_id, first_seen, last_activity) VALUES (?, ?, ?)',
                  (user_id, now, now))
    else:
        c.execute('UPDATE users SET last_activity = ? WHERE user_id = ?', (now, user_id))
    conn.commit()
    conn.close()

def has_active_payment(user_id, package=None):
    """Возвращает название пакета, если активная подписка (для package=None — первый активный),
    иначе None."""
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    if package:
        c.execute('''
            SELECT package FROM payments
            WHERE user_id = ? AND package = ? AND expires_at > datetime('now')
            ORDER BY created_at DESC LIMIT 1
        ''', (user_id, package))
    else:
        c.execute('''
            SELECT package FROM payments
            WHERE user_id = ? AND expires_at > datetime('now')
            ORDER BY created_at DESC LIMIT 1
        ''', (user_id,))
    row = c.fetchone()
    conn.close()
    return row[0] if row else None

def save_payment(user_id, package, payment_id):
    """Сохраняет подписку с датами в UTC."""
    created = now_utc()
    expires = created + timedelta(days=30)
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute('''
        INSERT INTO payments (user_id, package, payment_id, created_at, expires_at)
        VALUES (?, ?, ?, ?, ?)
    ''', (user_id, package, payment_id, created, expires))
    conn.commit()
    conn.close()
    add_user(user_id)

def get_all_users():
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute('SELECT user_id FROM users')
    rows = c.fetchall()
    conn.close()
    return [r[0] for r in rows]

def get_stats():
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute('SELECT COUNT(*) FROM users')
    total_users = c.fetchone()[0]
    c.execute('SELECT COUNT(*) FROM payments WHERE expires_at > datetime("now")')
    active_subs = c.fetchone()[0]
    conn.close()
    return total_users, active_subs

# ------------------- Promocode helpers -------------------
def create_promocode(package, uses_limit=None, days_valid=30, attempts=0):
    if attempts > 10:
        raise Exception("Не удалось создать уникальный промокод после 10 попыток")
    code = ''.join(random.choices(string.ascii_uppercase + string.digits, k=8))
    created = now_utc()
    expires = created + timedelta(days=days_valid)
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    try:
        c.execute('''
            INSERT INTO promocodes (code, package, uses_limit, used_count, created_at, expires_at)
            VALUES (?, ?, ?, 0, ?, ?)
        ''', (code, package, uses_limit, created, expires))
        conn.commit()
        conn.close()
        return code
    except sqlite3.IntegrityError:
        conn.close()
        return create_promocode(package, uses_limit, days_valid, attempts + 1)

def activate_promocode(user_id, code):
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute('SELECT package, uses_limit, used_count, expires_at FROM promocodes WHERE code = ?', (code,))
    row = c.fetchone()
    if not row:
        conn.close()
        return False, "Промокод не найден"
    package, limit, used, expires_at_str = row

    # Проверка существования пакета
    if package not in SUBSCRIPTIONS:
        conn.close()
        return False, "Промокод на несуществующий пакет"

    try:
        expires_at = parse_sqlite_datetime(expires_at_str)
    except ValueError:
        conn.close()
        return False, "Ошибка в данных промокода"

    if expires_at < now_utc():
        conn.close()
        return False, "Промокод истёк"
    if limit is not None and used >= limit:
        conn.close()
        return False, "Лимит использований исчерпан"

    # Проверка, что у пользователя нет уже активной подписки на этот пакет
    if has_active_payment(user_id, package):
        conn.close()
        return False, f"У вас уже есть активная подписка на пакет {SUBSCRIPTIONS[package]['name']}"

    payment_id = f"promo_{code}_{user_id}_{int(time.time())}"
    save_payment(user_id, package, payment_id)

    # Атомарное обновление счётчика использований
    c.execute('UPDATE promocodes SET used_count = used_count + 1 WHERE code = ?', (code,))
    conn.commit()
    conn.close()
    return True, package

# ------------------- Subscription config -------------------
SUBSCRIPTIONS = {
    "10_servers": {
        "name": "🔟 10 серверов",
        "url": "https://raw.githubusercontent.com/whoahaow/rjsxrd/main/bypass/bypass-1.txt",
        "stars": 10,
        "desc": "10 серверов VLESS Reality для обхода белых списков"
    },
    "all_servers": {
        "name": "🌍 Все серверы",
        "url": "https://raw.githubusercontent.com/rtwo2/FastNodes/main/sub/everything.txt",
        "stars": 12,
        "desc": "Все серверы с выбором стран (США, Великобритания, Германия и др.)"
    }
}

# ------------------- Keyboard builders -------------------
def main_menu():
    kb = types.InlineKeyboardMarkup(row_width=1)
    for key, sub in SUBSCRIPTIONS.items():
        kb.add(types.InlineKeyboardButton(f"💎 {sub['name']} — {sub['stars']} ⭐", callback_data=f"buy_{key}"))
    kb.add(types.InlineKeyboardButton("🎁 Ввести промокод", callback_data="promo"))
    kb.add(types.InlineKeyboardButton("📖 Инструкция", callback_data="help"))
    return kb

def admin_panel():
    kb = types.InlineKeyboardMarkup(row_width=1)
    kb.add(types.InlineKeyboardButton("👑 Бесплатная выдача", callback_data="admin_give"))
    kb.add(types.InlineKeyboardButton("🎁 Получить подписку бесплатно", callback_data="admin_get_free"))
    kb.add(types.InlineKeyboardButton("🎫 Создать промокод", callback_data="admin_create_promo"))
    kb.add(types.InlineKeyboardButton("📢 Сделать рассылку", callback_data="admin_broadcast"))
    kb.add(types.InlineKeyboardButton("📊 Статистика", callback_data="admin_stats"))
    kb.add(types.InlineKeyboardButton("🔙 Назад", callback_data="main"))
    return kb

def back_button():
    kb = types.InlineKeyboardMarkup()
    kb.add(types.InlineKeyboardButton("🔙 Назад", callback_data="main"))
    return kb

# ------------------- Message handlers -------------------
@bot.message_handler(commands=['start'])
def start(message):
    add_user(message.from_user.id)
    active = has_active_payment(message.from_user.id)

    if message.from_user.id == ADMIN_ID:
        kb = types.InlineKeyboardMarkup(row_width=1)
        if active:
            kb.add(types.InlineKeyboardButton("🔑 Получить ссылку", callback_data=f"resend_{active}"))
            kb.add(types.InlineKeyboardButton("🛒 Купить другой", callback_data="main"))
        else:
            for key, sub in SUBSCRIPTIONS.items():
                kb.add(types.InlineKeyboardButton(f"💎 {sub['name']} — {sub['stars']} ⭐", callback_data=f"buy_{key}"))
            kb.add(types.InlineKeyboardButton("🎁 Ввести промокод", callback_data="promo"))
            kb.add(types.InlineKeyboardButton("📖 Инструкция", callback_data="help"))
        kb.add(types.InlineKeyboardButton("👑 Админ-панель", callback_data="admin_panel"))
        bot.send_message(message.chat.id, "🌟 VPN-бот для HAPP (режим админа)", parse_mode='Markdown', reply_markup=kb)
        return

    if active:
        text = f"🌟 У вас есть активная подписка ({SUBSCRIPTIONS[active]['name']})\nНажмите кнопку ниже, чтобы получить ссылку снова.\nИли купите другой пакет."
        kb = types.InlineKeyboardMarkup()
        kb.add(types.InlineKeyboardButton("🔑 Получить ссылку", callback_data=f"resend_{active}"))
        kb.add(types.InlineKeyboardButton("🛒 Купить другой", callback_data="main"))
        bot.send_message(message.chat.id, text, parse_mode='Markdown', reply_markup=kb)
        return

    text = ("🌟 VIP VPN-бот для HAPP\n\nЯ выдаю рабочие подписки для обхода блокировок и белых списков.\nВыбери пакет и оплати звёздами Telegram:\n\n🔟 10 звёзд — 10 серверов\n🌍 12 звёзд — все серверы с выбором стран\n\nТакже можно ввести промокод, если он у вас есть.")
    bot.send_message(message.chat.id, text, parse_mode='Markdown', reply_markup=main_menu())

@bot.message_handler(commands=['admin'])
def admin_cmd(message):
    if message.from_user.id != ADMIN_ID:
        bot.reply_to(message, "⛔ Доступ запрещён.")
        return
    bot.send_message(message.chat.id, "👑 Админ-панель", parse_mode='Markdown', reply_markup=admin_panel())

# ------------------- Callback handlers -------------------
@bot.callback_query_handler(func=lambda call: True)
def callback(call):
    if call.data == "main":
        start(call.message)
        bot.answer_callback_query(call.id)
        return

    if call.data == "promo":
        bot.send_message(call.message.chat.id, "🎁 Введите промокод:\nНапишите `/promo КОД`", parse_mode='Markdown')
        bot.answer_callback_query(call.id)
        return

    if call.data == "help":
        help_text = ("📖 Как пользоваться:\n\n1. Выбери пакет и оплати звёздами.\n2. Либо введи промокод: /promo КОД\n3. После оплаты/активации бот пришлёт ссылку.\n4. Скопируй ссылку → открой HAPP → «+» → «Добавить подписку» → вставь ссылку.\n5. Нажми на подписку — откроется список серверов.\n\nПодписка активна 30 дней.")
        bot.edit_message_text(help_text, call.message.chat.id, call.message.message_id, parse_mode='Markdown', reply_markup=back_button())
        bot.answer_callback_query(call.id)
        return

    if call.data == "admin_panel":
        if call.from_user.id != ADMIN_ID:
            bot.answer_callback_query(call.id, "⛔ Не админ", show_alert=True)
            return
        bot.edit_message_text("👑 Админ-панель", call.message.chat.id, call.message.message_id, parse_mode='Markdown', reply_markup=admin_panel())
        bot.answer_callback_query(call.id)
        return

    if call.data.startswith("admin_"):
        if call.from_user.id != ADMIN_ID:
            bot.answer_callback_query(call.id, "⛔ Не админ", show_alert=True)
            return
        if call.data == "admin_give":
            bot.send_message(call.message.chat.id, "Введите ID пользователя и пакет в формате:\n/give <user_id> <пакет>\n\nДоступные пакеты: 10_servers, all_servers", parse_mode='Markdown')
            bot.answer_callback_query(call.id)
        elif call.data == "admin_create_promo":
            bot.send_message(call.message.chat.id, "Создание промокода:\nВведите данные через пробел:\n/createpromo <пакет> [лимит_использований] [дней_действия]\n\nПример: /createpromo all_servers 10 30\nЕсли лимит не указан, безлимитный.", parse_mode='Markdown')
            bot.answer_callback_query(call.id)
        elif call.data == "admin_broadcast":
            bot.send_message(call.message.chat.id, "Введите текст для рассылки. Можно использовать Markdown. После этого пришлите клавиатуру в JSON или /send для отправки без клавиатуры.")
            bot.answer_callback_query(call.id)
            bot.register_next_step_handler(call.message, broadcast_text)
        elif call.data == "admin_stats":
            total, active = get_stats()
            bot.send_message(call.message.chat.id, f"📊 Статистика\nВсего пользователей: {total}\nАктивных подписок: {active}", parse_mode='Markdown')
            bot.answer_callback_query(call.id)
        return

    if call.data == "admin_get_free":
        if call.from_user.id != ADMIN_ID:
            bot.answer_callback_query(call.id, "⛔ Не админ", show_alert=True)
            return
        kb = types.InlineKeyboardMarkup(row_width=1)
        for key, sub in SUBSCRIPTIONS.items():
            kb.add(types.InlineKeyboardButton(sub['name'], callback_data=f"free|{key}"))
        kb.add(types.InlineKeyboardButton("🔙 Назад", callback_data="admin_panel"))
        bot.edit_message_text("Выберите пакет для бесплатного получения:", call.message.chat.id, call.message.message_id, reply_markup=kb)
        bot.answer_callback_query(call.id)
        return

    if call.data.startswith("free|"):
        if call.from_user.id != ADMIN_ID:
            bot.answer_callback_query(call.id, "⛔ Не админ", show_alert=True)
            return
        package = call.data.split("|")[1]
        if package not in SUBSCRIPTIONS:
            bot.answer_callback_query(call.id, "Ошибка: пакет не найден", show_alert=True)
            return
        if has_active_payment(call.from_user.id, package):
            bot.send_message(call.message.chat.id, f"⚠️ У вас уже есть активная подписка на {SUBSCRIPTIONS[package]['name']}. Используйте кнопку «Получить ссылку» в главном меню.")
            bot.answer_callback_query(call.id)
            return
        payment_id = f"admin_free_{package}_{call.from_user.id}_{int(time.time())}"
        save_payment(call.from_user.id, package, payment_id)
        url = SUBSCRIPTIONS[package]["url"]
        text = (f"✅ *Вы получили бесплатную подписку!*\n\n"
                f"Пакет: {SUBSCRIPTIONS[package]['name']}\n"
                f"Ссылка для HAPP:\n`{url}`\n\n"
                f"Скопируйте и добавьте в HAPP (нажмите «+» → «Добавить подписку»).")
        bot.send_message(call.message.chat.id, text, parse_mode='Markdown')
        bot.answer_callback_query(call.id, "Подписка выдана!")
        bot.edit_message_text("👑 Админ-панель", call.message.chat.id, call.message.message_id, parse_mode='Markdown', reply_markup=admin_panel())
        return

    if call.data.startswith("buy_"):
        package_key = call.data.replace("buy_", "")
        if package_key not in SUBSCRIPTIONS:
            bot.answer_callback_query(call.id, "Ошибка: пакет не найден", show_alert=True)
            return

        # Админу выдаём бесплатно
        if call.from_user.id == ADMIN_ID:
            if has_active_payment(call.from_user.id, package_key):
                bot.send_message(call.message.chat.id, f"⚠️ У вас уже есть активная подписка на {SUBSCRIPTIONS[package_key]['name']}. Используйте кнопку «Получить ссылку» в главном меню.")
                bot.answer_callback_query(call.id)
                return
            payment_id = f"admin_free_{package_key}_{call.from_user.id}_{int(time.time())}"
            save_payment(call.from_user.id, package_key, payment_id)
            url = SUBSCRIPTIONS[package_key]["url"]
            text = (f"✅ *Вы получили бесплатную подписку!*\n\n"
                    f"Пакет: {SUBSCRIPTIONS[package_key]['name']}\n"
                    f"Ссылка для HAPP:\n`{url}`\n\n"
                    f"Скопируйте и добавьте в HAPP.")
            bot.send_message(call.message.chat.id, text, parse_mode='Markdown')
            bot.answer_callback_query(call.id, "Подписка выдана!")
            return

        # Обычный пользователь
        # Проверка, что нет уже активной подписки на этот пакет
        if has_active_payment(call.from_user.id, package_key):
            bot.answer_callback_query(call.id, "У вас уже есть активная подписка на этот пакет.", show_alert=True)
            return

        sub = SUBSCRIPTIONS[package_key]
        payload = f"pay|{package_key}|{call.from_user.id}"
        prices = [types.LabeledPrice(label=sub['name'], amount=sub['stars'])]
        bot.send_invoice(
            chat_id=call.message.chat.id,
            title=f"VPN подписка: {sub['name']}",
            description=sub['desc'],
            invoice_payload=payload,
            provider_token="",
            currency="XTR",
            prices=prices,
            start_parameter="vpn_subscription",
            need_name=False,
            need_phone_number=False,
            need_email=False,
            is_flexible=False
        )
        bot.answer_callback_query(call.id)
        return

    if call.data.startswith("resend_"):
        package = call.data.replace("resend_", "")
        if package not in SUBSCRIPTIONS:
            bot.answer_callback_query(call.id, "Пакет не найден", show_alert=True)
            return
        # Проверяем активность именно этого пакета
        if not has_active_payment(call.from_user.id, package):
            bot.answer_callback_query(call.id, "У вас нет активной подписки на этот пакет.", show_alert=True)
            # Предлагаем обновить меню
            start(call.message)
            return
        url = SUBSCRIPTIONS[package]["url"]
        text = f"🔗 *Ваша подписка:*\n`{url}`\n\nСкопируй и добавь в HAPP."
        bot.send_message(call.message.chat.id, text, parse_mode='Markdown')
        bot.answer_callback_query(call.id)
        return

# ------------------- Broadcast helpers -------------------
def broadcast_text(message):
    if message.from_user.id != ADMIN_ID:
        return
    if not message.text:
        bot.send_message(message.chat.id, "Пожалуйста, отправьте текст (не медиафайл).")
        return
    bot.broadcast_msg = message.text
    bot.send_message(message.chat.id, "Теперь отправьте клавиатуру (если нужно) в формате JSON или отправьте /send для отправки без клавиатуры.\n\nПример клавиатуры: [{\"text\":\"Кнопка\",\"url\":\"https://t.me/...\"}]")
    bot.register_next_step_handler(message, broadcast_keyboard)

def broadcast_keyboard(message):
    if message.from_user.id != ADMIN_ID:
        return
    try:
        # Если не /send, пытаемся распарсить клавиатуру
        kb = None
        if message.text != "/send":
            try:
                import json
                data = json.loads(message.text)
                kb = types.InlineKeyboardMarkup()
                for btn in data:
                    if 'url' in btn:
                        kb.add(types.InlineKeyboardButton(btn['text'], url=btn['url']))
                    elif 'callback' in btn:
                        kb.add(types.InlineKeyboardButton(btn['text'], callback_data=btn['callback']))
            except Exception as e:
                bot.send_message(message.chat.id, f"Ошибка формата клавиатуры: {e}\nОтправка без клавиатуры.")
                kb = None

        users = get_all_users()
        success = 0
        for uid in users:
            try:
                bot.send_message(uid, bot.broadcast_msg, parse_mode='Markdown', reply_markup=kb)
                success += 1
                time.sleep(0.05)
            except Exception:
                pass
        bot.send_message(message.chat.id, f"Рассылка завершена. Отправлено {success} из {len(users)} пользователей.")
    finally:
        # Гарантированно удаляем сохранённый текст, даже если была ошибка
        if hasattr(bot, 'broadcast_msg'):
            del bot.broadcast_msg

# ------------------- Command handlers -------------------
@bot.message_handler(commands=['give'])
def give_cmd(message):
    if message.from_user.id != ADMIN_ID:
        return
    args = message.text.split()
    if len(args) != 3:
        bot.reply_to(message, "Неверный формат. Используйте: /give <user_id> <package>")
        return
    try:
        user_id = int(args[1])
        package = args[2]
        if package not in SUBSCRIPTIONS:
            bot.reply_to(message, "Неверный пакет. Доступны: 10_servers, all_servers")
            return
        # Проверка на дублирование
        if has_active_payment(user_id, package):
            bot.reply_to(message, f"⚠️ У пользователя {user_id} уже есть активная подписка на {package}. Выдача отменена.")
            return
        payment_id = f"admin_give_{user_id}_{int(time.time())}"
        save_payment(user_id, package, payment_id)
        bot.reply_to(message, f"✅ Пользователю {user_id} выдана подписка на пакет {package}")
        try:
            bot.send_message(user_id, f"🎉 Администратор выдал вам подписку на пакет {SUBSCRIPTIONS[package]['name']}. Нажмите /start, чтобы получить ссылку.")
        except Exception:
            pass
    except ValueError:
        bot.reply_to(message, "ID пользователя должен быть числом")

@bot.message_handler(commands=['createpromo'])
def create_promo_cmd(message):
    if message.from_user.id != ADMIN_ID:
        return
    args = message.text.split()
    if len(args) < 2:
        bot.reply_to(message, "Неверный формат. Используйте: /createpromo <package> [limit] [days]")
        return
    package = args[1]
    if package not in SUBSCRIPTIONS:
        bot.reply_to(message, "Неверный пакет")
        return
    limit = None
    days = 30
    if len(args) >= 3:
        try:
            limit = int(args[2])
            if limit <= 0:
                raise ValueError
        except ValueError:
            bot.reply_to(message, "Лимит использований должен быть положительным числом. Использую безлимитный.")
            limit = None
    if len(args) >= 4:
        try:
            days = int(args[3])
            if days <= 0:
                raise ValueError
        except ValueError:
            bot.reply_to(message, "Количество дней должно быть положительным числом. Использую 30 дней.")
            days = 30
    code = create_promocode(package, limit, days)
    bot.reply_to(message, f"✅ Промокод создан:\n`{code}`\nПакет: {package}\nЛимит использований: {limit if limit else 'безлимитный'}\nДействует: {days} дней", parse_mode='Markdown')

@bot.message_handler(commands=['promo'])
def promo_cmd(message):
    args = message.text.split()
    if len(args) != 2:
        bot.reply_to(message, "Формат: `/promo КОД`", parse_mode='Markdown')
        return
    code = args[1].upper()
    ok, result = activate_promocode(message.from_user.id, code)
    if ok:
        url = SUBSCRIPTIONS[result]["url"]
        text = f"🎉 *Промокод активирован!*\nВы получили подписку на {SUBSCRIPTIONS[result]['name']}\n\nСсылка для HAPP:\n`{url}`\n\nСкопируйте и добавьте в HAPP."
        bot.reply_to(message, text, parse_mode='Markdown')
        # Предлагаем нажать /start для обновления меню
        bot.send_message(message.chat.id, "Теперь нажмите /start, чтобы увидеть кнопку получения ссылки.")
    else:
        bot.reply_to(message, f"❌ {result}")

# ------------------- Payment handlers -------------------
@bot.pre_checkout_query_handler(func=lambda query: True)
def pre_checkout(pre_checkout_query):
    bot.answer_pre_checkout_query(pre_checkout_query.id, ok=True)

@bot.message_handler(content_types=['successful_payment'])
def successful_payment(message):
    payment = message.successful_payment
    payload = payment.invoice_payload
    parts = payload.split("|")
    if len(parts) != 3 or parts[0] != "pay":
        bot.send_message(message.chat.id, "❌ Неизвестный формат платежа. Напишите /start")
        return

    try:
        package_key = parts[1]
        user_id = int(parts[2])
        if user_id != message.from_user.id:
            bot.send_message(message.chat.id, "⚠️ Несоответствие пользователя. Обратитесь к разработчику.")
            return
        if package_key not in SUBSCRIPTIONS:
            bot.send_message(message.chat.id, "❌ Ошибка: пакет не найден. Напишите /start")
            return

        # Проверка на дублирование подписки
        if has_active_payment(message.from_user.id, package_key):
            bot.send_message(message.chat.id, f"⚠️ У вас уже есть активная подписка на {SUBSCRIPTIONS[package_key]['name']}. Дублирование невозможно.")
            return

        save_payment(message.from_user.id, package_key, payment.telegram_payment_charge_id)
        sub = SUBSCRIPTIONS[package_key]
        text = (f"✅ *Оплата прошла успешно!*\n\nВаш пакет: {sub['name']}\nСсылка для HAPP:\n`{sub['url']}`\n\nСкопируй и добавь в HAPP (нажми «+» → «Добавить подписку»).\nПодписка активна 30 дней.\n\nСпасибо за покупку! 💎")
        bot.send_message(message.chat.id, text, parse_mode='Markdown')
        # Предлагаем /start для обновления меню
        bot.send_message(message.chat.id, "Теперь нажмите /start, чтобы увидеть кнопку получения ссылки.")
    except Exception as e:
        logging.exception("Ошибка при обработке успешного платежа")
        bot.send_message(message.chat.id, "❌ Произошла ошибка при обработке платежа. Пожалуйста, напишите администратору.")

# ------------------- Main -------------------
if __name__ == "__main__":
    init_db()
    print("Бот запущен. Напишите /start")
    bot.infinity_polling()