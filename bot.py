"""
Telegram Control Bot v3.0 (Aiogram 3.x + FSM Parsing)
Позволяет запускать парсинг и управлять базой данных.
"""

import asyncio
import configparser
import os
import psutil
import zipfile
import datetime
import logging
import sqlite3

# Импортируем классы из start.py (убедись, что start.py лежит рядом)
# Если будут ошибки импорта, проверь имя файла start.py
try:
    from start import Database, load_config, get_last_seen, get_bio_safe, calculate_score
    from telethon import TelegramClient
    from telethon.tl.functions.users import GetFullUserRequest
except ImportError:
    print("❌ Ошибка: Не могу импортировать модули из start.py. Убедитесь, что файл называется start.py")
    exit()

from aiogram import Bot, Dispatcher, types, F
from aiogram.filters import Command, StateFilter
from aiogram.types import FSInputFile, ReplyKeyboardMarkup, KeyboardButton, ReplyKeyboardRemove
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup

# ==================== КОНФИГУРАЦИЯ ====================

MONITOR_CONFIG_FILE = "monitor_config.ini"
ALLOWED_USERS_FILE = "allowed_users.txt"
LOG_FILE = "monitor.log"
SESSIONS_DIR = "sessions"
DB_FILE = "parser.db"
OUTPUT_DIR = "output"

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Загружаем конфиг монитора (для токена бота)
mon_config = configparser.ConfigParser()
mon_config.read(MONITOR_CONFIG_FILE, encoding='utf-8')

# Загружаем конфиг парсера (для api_id/hash юзербота)
parser_config = load_config()

try:
    BOT_TOKEN = mon_config['telegram']['bot_token']
except KeyError:
    logger.error("Не найден bot_token в monitor_config.ini")
    exit(1)

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher(storage=MemoryStorage())

# ==================== МАШИНА СОСТОЯНИЙ (FSM) ====================

class ParseStates(StatesGroup):
    waiting_for_chat_link = State()
    waiting_for_mode = State()

# ==================== БЕЗОПАСНОСТЬ ====================

def get_allowed_users():
    if not os.path.exists(ALLOWED_USERS_FILE):
        return []
    with open(ALLOWED_USERS_FILE, 'r') as f:
        return [int(line.strip()) for line in f if line.strip().isdigit()]

def is_admin(user_id):
    return user_id in get_allowed_users()

# ==================== ФОНОВЫЕ ЗАДАЧИ ПАРСИНГА ====================

# ==================== ФОНОВЫЕ ЗАДАЧИ ПАРСИНГА ====================

async def safe_edit_text(msg: types.Message, text: str):
    """Безопасное изменение текста сообщения (игнорирует ошибки)."""
    try:
        # parse_mode=None важен, чтобы спецсимволы в ссылках не ломали сообщение
        await msg.edit_text(text, parse_mode=None)
    except Exception as e:
        logger.warning(f"⚠️ Не удалось обновить статус (не критично): {e}")

async def run_parsing_background(chat_link: str, mode: str, bot_msg: types.Message):
    """
    Тяжелая функция парсинга. Запускает Telethon клиент.
    """
    status_text = f"🚀 Запускаю парсинг: {chat_link} ({mode})..."
    await safe_edit_text(bot_msg, status_text)

    # Инициализация ресурсов
    db = Database()
    
    # Берем данные для входа из config.ini парсера
    try:
        api_id = int(parser_config['telegram']['api_id'])
        api_hash = parser_config['telegram']['api_hash']
        phone = parser_config['telegram']['phone']
    except Exception as e:
        await safe_edit_text(bot_msg, f"❌ Ошибка конфига: {e}")
        return
    
    # Путь к сессии
    session_path = os.path.join(SESSIONS_DIR, f"session_{phone.replace('+', '')}")
    
    client = TelegramClient(session_path, api_id, api_hash)
    
    try:
        await client.connect()
        if not await client.is_user_authorized():
            await safe_edit_text(bot_msg, "❌ Ошибка: Файл сессии не авторизован. Запустите сначала start.py вручную.")
            return

        # Получаем сущность чата
        try:
            entity = await client.get_entity(chat_link)
            chat_title = entity.title
        except Exception as e:
            await safe_edit_text(bot_msg, f"❌ Не удалось найти чат: {e}")
            return

        chat_id = entity.id
        
        # Обновляем инфо о чате в БД
        db.upsert_chat({
            'chat_id': chat_id,
            'title': chat_title,
            'username': getattr(entity, 'username', None),
            'chat_type': 'channel' if getattr(entity, 'broadcast', False) else 'group',
            'members_count': getattr(entity, 'participants_count', 0),
        })

        # Создаем сессию парсинга в БД
        session_id = db.create_session(chat_id, mode)
        total_parsed = 0
        
        # === РЕЖИМ: УЧАСТНИКИ ===
        if mode in ['participants', 'both']:
            await safe_edit_text(bot_msg, f"🔄 [{chat_title}] Парсинг участников...")
            try:
                participants = await client.get_participants(entity, aggressive=True)
                total = len(participants)
                
                # Сохранение (пакетами)
                for i, user in enumerate(participants):
                    if user.bot: continue
                    
                    user_data = {
                        'user_id': user.id,
                        'username': user.username,
                        'first_name': user.first_name,
                        'last_name': user.last_name,
                        'phone': user.phone,
                        'has_photo': 1 if user.photo else 0,
                        'last_seen_date': datetime.datetime.now().isoformat()
                    }
                    
                    # Расчет базового скора
                    score, cat = calculate_score(user_data, parser_config)
                    user_data['score'] = score
                    user_data['category'] = cat
                    
                    db.upsert_user(user_data)
                    db.add_chat_member(user.id, chat_id)
                    total_parsed += 1
                    
                    # Обновляем статус каждые 50 юзеров (реже, чтобы не злить Telegram)
                    if i % 50 == 0:
                        await safe_edit_text(bot_msg, f"🔄 [{chat_title}] Обработано: {i}/{total}")

            except Exception as e:
                logger.error(f"Error parsing participants: {e}")
                await safe_edit_text(bot_msg, f"⚠️ Ошибка при сборе участников: {e}")

        # Завершение
        db.update_session(session_id, status='completed', processed_users=total_parsed)
        
        final_text = (f"✅ **Парсинг завершен!**\n"
                      f"Чат: {chat_title}\n"
                      f"Собрано: {total_parsed} участников.")
        
        # Финальное сообщение пробуем отправить с Markdown, если не выйдет - без него
        try:
            await bot_msg.edit_text(final_text, parse_mode="Markdown")
        except:
            await bot_msg.edit_text(final_text, parse_mode=None)

    except Exception as e:
        await safe_edit_text(bot_msg, f"❌ Критическая ошибка: {e}")
        logger.error(f"Parsing error: {e}", exc_info=True)
    finally:
        if client.is_connected():
            await client.disconnect()
        db.close()

# ==================== ХЕНДЛЕРЫ: МЕНЮ ====================

main_kb = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="🚀 Новый парсинг"), KeyboardButton(text="📂 Скачать Базу")],
        [KeyboardButton(text="📡 Статус"), KeyboardButton(text="📜 Логи")],
        [KeyboardButton(text="📊 Отчеты (ML)"), KeyboardButton(text="📊 Отчеты (Rules)")]
    ],
    resize_keyboard=True
)

@dp.message(Command("start"))
async def cmd_start(message: types.Message):
    if not is_admin(message.from_user.id):
        return
    await message.answer("👋 Панель управления.", reply_markup=main_kb)

@dp.message(F.text == "📡 Статус")
async def status_handler(message: types.Message):
    if not is_admin(message.from_user.id): return
    
    # Проверяем монитор
    monitor_running = False
    for proc in psutil.process_iter(['pid', 'name', 'cmdline']):
        try:
            if proc.info['cmdline'] and 'monitor.py' in ' '.join(proc.info['cmdline']):
                monitor_running = True
                break
        except: pass
    
    status = "🟢 Активен" if monitor_running else "🔴 Остановлен"
    size = f"{os.path.getsize(DB_FILE) / 1024 / 1024:.2f} MB" if os.path.exists(DB_FILE) else "0"
    
    await message.answer(f"📡 Монитор: {status}\n💾 База: {size}")

@dp.message(F.text == "📂 Скачать Базу")
async def db_handler(message: types.Message):
    if not is_admin(message.from_user.id): return
    if os.path.exists(DB_FILE):
        await message.answer_document(FSInputFile(DB_FILE), caption="База данных")
    else:
        await message.answer("База не найдена.")

# ==================== ХЕНДЛЕРЫ: ПАРСИНГ (WIZARD) ====================

@dp.message(F.text == "🚀 Новый парсинг")
async def start_parse_wizard(message: types.Message, state: FSMContext):
    if not is_admin(message.from_user.id): return
    
    await state.set_state(ParseStates.waiting_for_chat_link)
    await message.answer(
        "Введите **ссылку** на чат (например: `@durov` или `https://t.me/...`)\n"
        "Или отправьте `отмена`.", 
        parse_mode="Markdown",
        reply_markup=ReplyKeyboardRemove()
    )

@dp.message(ParseStates.waiting_for_chat_link)
async def process_chat_link(message: types.Message, state: FSMContext):
    if message.text.lower() == 'отмена':
        await state.clear()
        await message.answer("Отменено.", reply_markup=main_kb)
        return

    link = message.text.strip()
    # Простая валидация
    if not link.startswith('@') and 't.me' not in link and not link.startswith('-100'):
        await message.answer("⚠️ Это не похоже на ссылку или ID. Попробуйте еще раз.")
        return

    await state.update_data(chat_link=link)
    await state.set_state(ParseStates.waiting_for_mode)
    
    mode_kb = ReplyKeyboardMarkup(keyboard=[
        [KeyboardButton(text="👥 Участники")],
        [KeyboardButton(text="Отмена")]
    ], resize_keyboard=True)
    
    await message.answer("Выберите режим парсинга:", reply_markup=mode_kb)

@dp.message(ParseStates.waiting_for_mode)
async def process_mode(message: types.Message, state: FSMContext):
    if message.text == "Отмена":
        await state.clear()
        await message.answer("Отменено.", reply_markup=main_kb)
        return

    data = await state.get_data()
    chat_link = data['chat_link']
    
    # Определяем режим (пока реализован только 'participants' для скорости)
    mode = 'participants' 
    
    await state.clear()
    msg = await message.answer("⏳ Инициализация...", reply_markup=main_kb)
    
    # Запускаем парсинг в фоне, чтобы бот не завис
    asyncio.create_task(run_parsing_background(chat_link, mode, msg))

# ==================== ЗАПУСК ====================

async def main():
    await bot.delete_webhook(drop_pending_updates=True)
    print("🤖 Бот запущен! Ожидаю команды...")
    await dp.start_polling(bot)

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("Бот остановлен")