"""
Telegram Chat Monitor v1.1
Отслеживает новых участников и онлайн-активность в реальном времени.
"""

import asyncio
import configparser
import json
import logging
import os
import signal
import sqlite3
import sys
from datetime import datetime, timezone, timedelta
from collections import defaultdict
from pathlib import Path

from telethon import TelegramClient, events, errors
from telethon.tl.types import (
    UserStatusOnline, UserStatusOffline,
    MessageActionChatJoinedByLink, MessageActionChatAddUser,
    UpdateUserStatus, UpdateChatParticipantAdd, UpdateChannelParticipant
)
from telethon.tl.functions.users import GetFullUserRequest
from telethon.tl.functions.channels import GetParticipantRequest

# ==================== КОНФИГУРАЦИЯ ====================

CONFIG_FILE = "monitor_config.ini"
DB_FILE = "parser.db"
LOG_FILE = "monitor.log"
SESSIONS_DIR = "sessions"

shutdown_requested = False

# ==================== ЛОГИРОВАНИЕ ====================

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    handlers=[
        logging.FileHandler(LOG_FILE),
        logging.StreamHandler()
    ]
)
logger = logging.getLogger('monitor')


# ==================== БАЗА ДАННЫХ ====================

class MonitorDatabase:
    def __init__(self, db_path: str = DB_FILE):
        self.db_path = db_path
        self.conn = None
        self._init_db()
    
    def _init_db(self):
        """Инициализация таблиц для мониторинга."""
        self.conn = sqlite3.connect(self.db_path)
        self.conn.row_factory = sqlite3.Row
        
        cursor = self.conn.cursor()
        
        # События мониторинга
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS monitoring_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                event_type TEXT,
                user_id INTEGER,
                chat_id INTEGER,
                timestamp TEXT,
                details TEXT,
                notified INTEGER DEFAULT 0
            )
        ''')
        
        # Статистика активности (агрегированная)
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS user_activity_stats (
                user_id INTEGER,
                chat_id INTEGER,
                date TEXT,
                online_count INTEGER DEFAULT 0,
                total_online_minutes INTEGER DEFAULT 0,
                last_seen TEXT,
                PRIMARY KEY (user_id, chat_id, date)
            )
        ''')
        
        # Снэпшот участников (для отслеживания изменений)
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS chat_members_snapshot (
                user_id INTEGER,
                chat_id INTEGER,
                added_at TEXT,
                removed_at TEXT,
                PRIMARY KEY (user_id, chat_id)
            )
        ''')
        
        # Индексы
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_events_timestamp ON monitoring_events(timestamp)')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_events_notified ON monitoring_events(notified)')
        
        self.conn.commit()
    
    def log_event(self, event_type: str, user_id: int, chat_id: int, details: dict = None):
        """Логирует событие мониторинга."""
        cursor = self.conn.cursor()
        now = datetime.now(timezone.utc).isoformat()
        
        cursor.execute('''
            INSERT INTO monitoring_events (event_type, user_id, chat_id, timestamp, details)
            VALUES (?, ?, ?, ?, ?)
        ''', (event_type, user_id, chat_id, now, json.dumps(details or {})))
        
        self.conn.commit()
        return cursor.lastrowid
    
    def update_activity_stats(self, user_id: int, chat_id: int, is_online: bool, duration_minutes: int = None):
        """Обновляет статистику активности."""
        cursor = self.conn.cursor()
        today = datetime.now(timezone.utc).date().isoformat()
        now = datetime.now(timezone.utc).isoformat()
        
        cursor.execute('''
            INSERT INTO user_activity_stats (user_id, chat_id, date, online_count, total_online_minutes, last_seen)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(user_id, chat_id, date) DO UPDATE SET
                online_count = online_count + ?,
                total_online_minutes = total_online_minutes + ?,
                last_seen = ?
        ''', (
            user_id, chat_id, today,
            1 if is_online else 0,
            duration_minutes or 0,
            now,
            1 if is_online else 0,
            duration_minutes or 0,
            now
        ))
        
        self.conn.commit()
    
    def add_member_snapshot(self, user_id: int, chat_id: int):
        """Добавляет участника в снэпшот."""
        cursor = self.conn.cursor()
        now = datetime.now(timezone.utc).isoformat()
        
        cursor.execute('''
            INSERT OR IGNORE INTO chat_members_snapshot (user_id, chat_id, added_at)
            VALUES (?, ?, ?)
        ''', (user_id, chat_id, now))
        
        self.conn.commit()
    
    def remove_member_snapshot(self, user_id: int, chat_id: int):
        """Отмечает участника как вышедшего."""
        cursor = self.conn.cursor()
        now = datetime.now(timezone.utc).isoformat()
        
        cursor.execute('''
            UPDATE chat_members_snapshot
            SET removed_at = ?
            WHERE user_id = ? AND chat_id = ? AND removed_at IS NULL
        ''', (now, user_id, chat_id))
        
        self.conn.commit()
    
    def get_unnotified_events(self, limit: int = 100):
        """Получает события, о которых еще не отправлено уведомление."""
        cursor = self.conn.cursor()
        
        cursor.execute('''
            SELECT * FROM monitoring_events
            WHERE notified = 0
            ORDER BY timestamp DESC
            LIMIT ?
        ''', (limit,))
        
        return [dict(row) for row in cursor.fetchall()]
    
    def mark_events_notified(self, event_ids: list):
        """Отмечает события как обработанные."""
        if not event_ids:
            return
        
        cursor = self.conn.cursor()
        placeholders = ','.join('?' * len(event_ids))
        
        cursor.execute(f'''
            UPDATE monitoring_events
            SET notified = 1
            WHERE id IN ({placeholders})
        ''', event_ids)
        
        self.conn.commit()
    
    def get_current_members(self, chat_id: int):
        """Возвращает текущих участников из снэпшота."""
        cursor = self.conn.cursor()
        
        cursor.execute('''
            SELECT user_id FROM chat_members_snapshot
            WHERE chat_id = ? AND removed_at IS NULL
        ''', (chat_id,))
        
        return {row[0] for row in cursor.fetchall()}
    
    def close(self):
        if self.conn:
            self.conn.close()


# ==================== КОНФИГУРАЦИЯ ====================

DEFAULT_MONITOR_CONFIG = {
    'telegram': {
        'api_id': '',
        'api_hash': '',
        'phone': '',
        'bot_token': '',  # Для отправки уведомлений
    },
    'monitoring': {
        'chat_ids': '',  # Через запятую
        'events': 'join,online',  # join, leave, online, offline
        'online_check_interval': '300',  # Секунды (5 минут)
        'notification_batch_interval': '1800',  # 30 минут
        'notification_chat_id': '',  # Твой user_id для уведомлений
    },
    'filters': {
        'min_score_alert': '50',  # Уведомлять только если score >= N
        'new_member_keywords': '',  # Ключевые слова в bio для алерта
    }
}


def load_monitor_config() -> configparser.ConfigParser:
    """Загружает или создаёт конфиг мониторинга."""
    config = configparser.ConfigParser()
    
    if os.path.exists(CONFIG_FILE):
        config.read(CONFIG_FILE, encoding='utf-8')
        logger.info(f"Конфиг загружен из {CONFIG_FILE}")
        
        # Проверяем обязательные поля
        if (config.has_section('telegram') and 
            config['telegram'].get('api_id') and 
            config['telegram'].get('api_hash') and 
            config['telegram'].get('phone')):
            
            for section, params in DEFAULT_MONITOR_CONFIG.items():
                if section not in config:
                    config[section] = params
                else:
                    for key, value in params.items():
                        if key not in config[section]:
                            config[section][key] = value
            
            return config
        else:
            logger.warning("Конфиг неполный, запускаю настройку...")
    
    logger.info(f"Создаю новый конфиг {CONFIG_FILE}")
    config.read_dict(DEFAULT_MONITOR_CONFIG)
    
    print("\n" + "="*60)
    print("  ПЕРВИЧНАЯ НАСТРОЙКА МОНИТОРИНГА")
    print("="*60)
    print("\nИспользуйте те же api_id и api_hash, что и для парсера.")
    print("Их можно взять из config.ini\n")
    
    api_id = input("api_id: ").strip()
    while not api_id or not api_id.isdigit():
        print("❌ api_id должен быть числом")
        api_id = input("api_id: ").strip()
    
    api_hash = input("api_hash: ").strip()
    while not api_hash:
        print("❌ api_hash не может быть пустым")
        api_hash = input("api_hash: ").strip()
    
    phone = input("Телефон (+79001234567): ").strip()
    while not phone or not phone.startswith('+'):
        print("❌ Телефон должен начинаться с +")
        phone = input("Телефон (+79001234567): ").strip()
    
    config['telegram']['api_id'] = api_id
    config['telegram']['api_hash'] = api_hash
    config['telegram']['phone'] = phone
    
    print("\n--- Уведомления (опционально) ---")
    bot_token = input("Bot token (Enter = пропустить): ").strip()
    config['telegram']['bot_token'] = bot_token
    
    print("\nВведите ваш user_id для получения уведомлений")
    print("Как узнать: напишите @userinfobot в Telegram")
    notification_id = input("User ID (Enter = пропустить): ").strip()
    
    if notification_id and notification_id.isdigit():
        config['monitoring']['notification_chat_id'] = notification_id
    
    with open(CONFIG_FILE, 'w', encoding='utf-8') as f:
        config.write(f)
    
    logger.info(f"✅ Конфиг сохранён в {CONFIG_FILE}\n")
    
    return config


# ==================== МОНИТОР ====================

class ChatMonitor:
    def __init__(self, config: configparser.ConfigParser, db: MonitorDatabase):
        self.config = config
        self.db = db
        
        # Валидация
        try:
            api_id = int(config['telegram']['api_id'])
            api_hash = config['telegram']['api_hash']
            phone = config['telegram']['phone']
            
            if not api_hash or not phone:
                raise ValueError("Пустые обязательные поля")
        
        except (KeyError, ValueError) as e:
            logger.error(f"❌ Ошибка конфигурации: {e}")
            logger.error("Решение: удалите monitor_config.ini и запустите заново")
            sys.exit(1)
        
        # Telegram клиент
        session_file = f"{SESSIONS_DIR}/monitor_{phone.replace('+', '')}"
        self.client = TelegramClient(session_file, api_id, api_hash)
        logger.info(f"DEBUG: api_id={api_id}, api_hash={api_hash[:10]}..., phone={phone}")
        
        # Бот для уведомлений (опционально)
        bot_token = config['telegram'].get('bot_token', '').strip()
        self.bot_client = None
        if bot_token:
            self.bot_client = TelegramClient(
                f"{SESSIONS_DIR}/monitor_bot",
                api_id,
                api_hash
            )
        
        # Чаты для мониторинга
        chat_ids_str = config['monitoring'].get('chat_ids', '')
        self.monitored_chats = []
        if chat_ids_str:
            try:
                self.monitored_chats = [int(x.strip()) for x in chat_ids_str.split(',') if x.strip()]
            except ValueError:
                logger.warning("Некорректные chat_ids в конфиге, будет предложен выбор")
        
        # События для отслеживания
        events_str = config['monitoring'].get('events', 'join,online')
        self.tracked_events = set(events_str.split(','))
        
        # Интервалы
        self.online_check_interval = int(config['monitoring'].get('online_check_interval', 300))
        self.notification_interval = int(config['monitoring'].get('notification_batch_interval', 1800))
        
        # ID для уведомлений
        notification_id = config['monitoring'].get('notification_chat_id', '').strip()
        self.notification_chat_id = int(notification_id) if notification_id and notification_id.isdigit() else None
        
        # Кэш онлайн-статусов
        self.online_cache = {}
        
        # Буфер событий
        self.events_buffer = []
        
        logger.info(f"Мониторинг настроен для {len(self.monitored_chats)} чатов")
        logger.info(f"События: {self.tracked_events}")
    
    async def start(self):
        """Запуск мониторинга."""
        logger.info("Запуск мониторинга...")
        
        await self.client.start(phone=self.config['telegram']['phone'])
        
        if self.bot_client:
            await self.bot_client.start(bot_token=self.config['telegram']['bot_token'])
        
        me = await self.client.get_me()
        logger.info(f"Авторизован: {me.first_name} (@{me.username or '—'})")
        
        # Если нет chat_ids в конфиге — показываем список
        if not self.monitored_chats:
            await self._select_chats()
        
        # Инициализация снэпшотов
        await self._initialize_snapshots()
        
        # Подписка на события
        self._setup_event_handlers()
        
        # Запуск фоновых задач
        asyncio.create_task(self._periodic_online_check())
        asyncio.create_task(self._periodic_notifications())
        asyncio.create_task(self._periodic_member_check())  # Новая задача
        
        logger.info("✅ Мониторинг запущен!")
        logger.info("Нажмите Ctrl+C для остановки")
        
        # Основной цикл
        await self.client.run_until_disconnected()
    
    async def _select_chats(self):
        """Интерактивный выбор чатов для мониторинга."""
        dialogs = await self.client.get_dialogs()
        groups = [d for d in dialogs if d.is_group or d.is_channel]
        
        print("\n" + "="*60)
        print("  ВЫБОР ЧАТОВ ДЛЯ МОНИТОРИНГА")
        print("="*60)
        
        for i, g in enumerate(groups, start=1):
            print(f"{i:3}. {g.title}")
        
        selection = input("\nНомера чатов (через запятую): ").strip()
        
        selected_indices = [int(x.strip()) for x in selection.split(',') if x.strip()]
        self.monitored_chats = [groups[i-1].entity.id for i in selected_indices if 1 <= i <= len(groups)]
        
        # Сохраняем в конфиг
        self.config['monitoring']['chat_ids'] = ','.join(map(str, self.monitored_chats))
        with open(CONFIG_FILE, 'w', encoding='utf-8') as f:
            self.config.write(f)
        
        logger.info(f"Выбрано чатов: {len(self.monitored_chats)}")
    
    async def _initialize_snapshots(self):
        """Создаёт начальный снэпшот участников."""
        logger.info("Инициализация снэпшотов участников...")
        
        for chat_id in self.monitored_chats:
            try:
                entity = await self.client.get_entity(chat_id)
                logger.info(f"Обработка: {entity.title}")
                
                existing = self.db.get_current_members(chat_id)
                
                count = 0
                async for user in self.client.iter_participants(entity):
                    if user.id not in existing:
                        self.db.add_member_snapshot(user.id, chat_id)
                        count += 1
                
                logger.info(f"  Добавлено {count} участников в снэпшот")
            
            except Exception as e:
                logger.error(f"Ошибка при инициализации {chat_id}: {e}")
    
    def _setup_event_handlers(self):
        """Настройка обработчиков событий."""
        
        # Новые участники через NewMessage (service messages)
        if 'join' in self.tracked_events:
            @self.client.on(events.NewMessage)
            async def handle_new_message(event):
                # Пропускаем обычные сообщения
                if not event.message.action:
                    return
                
                if event.chat_id not in self.monitored_chats:
                    return
                
                action = event.message.action
                
                # Новый участник присоединился
                if isinstance(action, MessageActionChatJoinedByLink):
                    await self._handle_new_member(event.sender_id, event.chat_id)
                
                # Участника добавили
                elif isinstance(action, MessageActionChatAddUser):
                    for user_id in action.users:
                        await self._handle_new_member(user_id, event.chat_id)
        
        # Онлайн-статус через raw updates
        if 'online' in self.tracked_events:
            @self.client.on(events.Raw(UpdateUserStatus))
            async def handle_status_update(event):
                user_id = event.user_id
                status = event.status
                
                if isinstance(status, UserStatusOnline):
                    await self._handle_user_online(user_id)
                elif isinstance(status, UserStatusOffline):
                    await self._handle_user_offline(user_id, status.was_online)
    
    async def _handle_new_member(self, user_id: int, chat_id: int):
        """Обработка нового участника."""
        logger.info(f"Новый участник: user_id={user_id} в chat_id={chat_id}")
        
        # Добавляем в снэпшот
        self.db.add_member_snapshot(user_id, chat_id)
        
        # Получаем полный профиль (отложенно, чтобы не палиться)
        await asyncio.sleep(5)
        
        try:
            user = await self.client.get_entity(user_id)
            
            # Получаем bio
            bio = ""
            try:
                full = await self.client(GetFullUserRequest(user_id))
                bio = full.full_user.about or ""
                await asyncio.sleep(1)
            except:
                pass
            
            # Логируем событие
            details = {
                'username': user.username or '',
                'first_name': user.first_name or '',
                'last_name': user.last_name or '',
                'bio': bio,
            }
            
            event_id = self.db.log_event('join', user_id, chat_id, details)
            
            # Добавляем в буфер для уведомлений
            self.events_buffer.append({
                'type': 'join',
                'user_id': user_id,
                'chat_id': chat_id,
                'username': user.username,
                'name': f"{user.first_name or ''} {user.last_name or ''}".strip(),
                'bio': bio,
            })
            
            logger.info(f"  @{user.username or user_id} — {details['first_name']}")
        
        except Exception as e:
            logger.error(f"Ошибка при обработке нового участника {user_id}: {e}")
    
    async def _handle_user_online(self, user_id: int):
        """Обработка статуса онлайн."""
        now = datetime.now(timezone.utc)
        self.online_cache[user_id] = now
        
        # Логируем только если это один из отслеживаемых чатов
        for chat_id in self.monitored_chats:
            if user_id in self.db.get_current_members(chat_id):
                self.db.update_activity_stats(user_id, chat_id, is_online=True)
                logger.debug(f"User {user_id} online в чате {chat_id}")
    
    async def _handle_user_offline(self, user_id: int, was_online: datetime):
        """Обработка статуса оффлайн."""
        if user_id in self.online_cache:
            online_at = self.online_cache[user_id]
            
            if was_online.tzinfo is None:
                was_online = was_online.replace(tzinfo=timezone.utc)
            
            duration = (was_online - online_at).total_seconds() / 60  # Минуты
            
            for chat_id in self.monitored_chats:
                if user_id in self.db.get_current_members(chat_id):
                    self.db.update_activity_stats(user_id, chat_id, is_online=False, duration_minutes=int(duration))
                    logger.debug(f"User {user_id} offline (был онлайн {int(duration)} мин)")
            
            del self.online_cache[user_id]
    
    async def _periodic_member_check(self):
        """
        Периодическая проверка списка участников (резервный метод).
        Находит новых участников, которых пропустили через события.
        """
        logger.info("Запущена периодическая проверка участников (каждые 30 минут)")
        
        while not shutdown_requested:
            await asyncio.sleep(1800)  # 30 минут
            
            logger.info("Проверка новых участников...")
            
            for chat_id in self.monitored_chats:
                try:
                    entity = await self.client.get_entity(chat_id)
                    existing = self.db.get_current_members(chat_id)
                    
                    new_count = 0
                    async for user in self.client.iter_participants(entity):
                        if user.id not in existing and not user.bot:
                            await self._handle_new_member(user.id, chat_id)
                            new_count += 1
                            await asyncio.sleep(2)
                        
                        if shutdown_requested:
                            break
                    
                    if new_count > 0:
                        logger.info(f"  Найдено {new_count} новых участников в {entity.title}")
                
                except errors.FloodWaitError as e:
                    logger.warning(f"FloodWait {e.seconds}с при проверке участников")
                    await asyncio.sleep(e.seconds + 1)
                except Exception as e:
                    logger.error(f"Ошибка при проверке чата {chat_id}: {e}")
    
    async def _periodic_online_check(self):
        """Периодическая проверка онлайн-статуса всех участников."""
        logger.info(f"Запущена периодическая проверка онлайн (каждые {self.online_check_interval}с)")
        
        while not shutdown_requested:
            await asyncio.sleep(self.online_check_interval)
            
            logger.info("Проверка онлайн-статусов...")
            
            for chat_id in self.monitored_chats:
                try:
                    members = self.db.get_current_members(chat_id)
                    online_count = 0
                    
                    # Проверяем батчами по 50 человек
                    members_list = list(members)
                    for i in range(0, len(members_list), 50):
                        batch = members_list[i:i+50]
                        
                        for user_id in batch:
                            try:
                                user = await self.client.get_entity(user_id)
                                
                                if isinstance(user.status, UserStatusOnline):
                                    if user_id not in self.online_cache:
                                        self.online_cache[user_id] = datetime.now(timezone.utc)
                                        self.db.update_activity_stats(user_id, chat_id, is_online=True)
                                        online_count += 1
                                
                                await asyncio.sleep(0.5)  # Защита от FloodWait
                            
                            except errors.FloodWaitError as e:
                                logger.warning(f"FloodWait {e.seconds}с, прерываем проверку")
                                break
                            except Exception:
                                continue
                        
                        if shutdown_requested:
                            break
                    
                    logger.info(f"  Онлайн: {online_count} из {len(members_list)}")
                
                except Exception as e:
                    logger.error(f"Ошибка при проверке чата {chat_id}: {e}")
    
    async def _periodic_notifications(self):
        """Периодическая отправка батч-уведомлений."""
        logger.info(f"Запущена отправка уведомлений (каждые {self.notification_interval}с)")
        
        while not shutdown_requested:
            await asyncio.sleep(self.notification_interval)
            
            if not self.events_buffer:
                continue
            
            logger.info(f"Отправка уведомления о {len(self.events_buffer)} событиях...")
            
            await self._send_batch_notification()
            self.events_buffer.clear()
    
    async def _send_batch_notification(self):
        """Отправляет батч уведомлений в Telegram."""
        if not self.notification_chat_id:
            logger.warning("notification_chat_id не настроен, пропускаю отправку")
            return
        
        # Группируем по типам
        joins = [e for e in self.events_buffer if e['type'] == 'join']
        
        if not joins:
            return
        
        # Формируем сообщение
        msg = f"📊 Отчёт мониторинга ({datetime.now().strftime('%H:%M')})\n\n"
        msg += f"🆕 Новых участников: {len(joins)}\n\n"
        
        # Топ-5 новых
        for i, event in enumerate(joins[:5], 1):
            username = f"@{event['username']}" if event['username'] else '—'
            msg += f"{i}. {event['name']} ({username})\n"
            if event.get('bio'):
                bio_preview = event['bio'][:80]
                msg += f"   Bio: {bio_preview}{'...' if len(event['bio']) > 80 else ''}\n"
        
        if len(joins) > 5:
            msg += f"\n... и ещё {len(joins) - 5}\n"
        
        try:
            client_to_use = self.bot_client if self.bot_client else self.client
            await client_to_use.send_message(self.notification_chat_id, msg)
            logger.info("✅ Уведомление отправлено")
        
        except Exception as e:
            logger.error(f"Ошибка при отправке уведомления: {e}")
    
    async def stop(self):
        """Graceful shutdown."""
        logger.info("Остановка мониторинга...")
        
        global shutdown_requested
        shutdown_requested = True
        
        # Отправляем накопленные уведомления
        if self.events_buffer:
            await self._send_batch_notification()
        
        await self.client.disconnect()
        
        if self.bot_client:
            await self.bot_client.disconnect()
        
        self.db.close()
        
        logger.info("✅ Мониторинг остановлен")


# ==================== GRACEFUL SHUTDOWN ====================

monitor_instance = None

def signal_handler(sig, frame):
    """Обработчик Ctrl+C."""
    global shutdown_requested
    logger.info("\n[!] Получен сигнал остановки...")
    shutdown_requested = True


signal.signal(signal.SIGINT, signal_handler)
signal.signal(signal.SIGTERM, signal_handler)


# ==================== MAIN ====================

async def main():
    global monitor_instance
    
    print(f"\n{'='*60}")
    print("  Telegram Chat Monitor v1.1")
    print(f"{'='*60}\n")
    
    # Конфиг
    config = load_monitor_config()
    
    # База
    db = MonitorDatabase()
    
    # Монитор
    monitor_instance = ChatMonitor(config, db)
    
    try:
        await monitor_instance.start()
    except KeyboardInterrupt:
        pass
    finally:
        if monitor_instance:
            await monitor_instance.stop()


if __name__ == "__main__":
    # Создаём директории
    os.makedirs(SESSIONS_DIR, exist_ok=True)
    
    asyncio.run(main())