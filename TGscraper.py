"""
Telegram Chat Members Parser v4.0
Новые фичи:
  - Пересечения чатов (отдельный отчёт)
  - Аналитика в терминале
  - Все фильтры (язык, regex, чёрный список)
  - Google Sheets экспорт
"""

import asyncio
import csv
import configparser
import json
import os
import re
import signal
import sqlite3
import sys
from utils import Database, load_config, CONFIG_FILE, SESSIONS_DIR, OUTPUT_DIR
from collections import defaultdict, Counter
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Optional, Dict, List, Set

from telethon import TelegramClient, errors
from telethon.tl.types import (
    UserStatusOnline, UserStatusOffline, UserStatusRecently,
    UserStatusLastWeek, UserStatusLastMonth, User
)
from telethon.tl.functions.users import GetFullUserRequest

try:
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    EXCEL_AVAILABLE = True
except ImportError:
    EXCEL_AVAILABLE = False

try:
    from langdetect import detect, LangDetectException
    LANGDETECT_AVAILABLE = True
except ImportError:
    LANGDETECT_AVAILABLE = False

try:
    import gspread
    from google.oauth2.service_account import Credentials
    GSPREAD_AVAILABLE = True
except ImportError:
    GSPREAD_AVAILABLE = False

# ==================== КОНСТАНТЫ ====================

VERSION = "4.0"
CONFIG_FILE = "config.ini"
DB_FILE = "parser.db"
OUTPUT_DIR = "output"
SESSIONS_DIR = "sessions"
BLACKLIST_FILE = "blacklist.txt"
GOOGLE_CREDS_FILE = "google_credentials.json"

# Категории скоринга
SCORE_HOT = "🔥 HOT"
SCORE_WARM = "✅ WARM"
SCORE_COLD = "🔸 COLD"
SCORE_DEAD = "⚪ DEAD"

shutdown_requested = False


# ==================== БАЗА ДАННЫХ ====================

class Database:
    def __init__(self, db_path: str = DB_FILE):
        self.db_path = db_path
        self.conn = None
        self._init_db()

    def _init_db(self):
        """Создаёт структуру БД и выполняет миграции."""
        self.conn = sqlite3.connect(self.db_path)
        self.conn.row_factory = sqlite3.Row
        
        cursor = self.conn.cursor()
        
        # Создаём таблицы
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                first_name TEXT,
                last_name TEXT,
                phone TEXT,
                bio TEXT,
                has_photo INTEGER DEFAULT 0,
                last_seen_status TEXT,
                last_seen_date TEXT,
                first_seen TEXT,
                last_updated TEXT,
                score INTEGER DEFAULT 0,
                category TEXT
            )
        ''')
        
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS chats (
                chat_id INTEGER PRIMARY KEY,
                title TEXT,
                username TEXT,
                chat_type TEXT,
                members_count INTEGER,
                first_parsed TEXT,
                last_parsed TEXT
            )
        ''')
        
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS chat_members (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                chat_id INTEGER,
                msg_count INTEGER DEFAULT 0,
                last_msg_date TEXT,
                parsed_at TEXT,
                UNIQUE(user_id, chat_id),
                FOREIGN KEY (user_id) REFERENCES users(user_id),
                FOREIGN KEY (chat_id) REFERENCES chats(chat_id)
            )
        ''')
        
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS parse_sessions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER,
                started_at TEXT,
                completed_at TEXT,
                status TEXT,
                mode TEXT,
                total_users INTEGER,
                processed_users INTEGER,
                saved_users INTEGER,
                FOREIGN KEY (chat_id) REFERENCES chats(chat_id)
            )
        ''')
        
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS user_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                chat_id INTEGER,
                message_text TEXT,
                message_date TEXT,
                FOREIGN KEY (user_id) REFERENCES users(user_id),
                FOREIGN KEY (chat_id) REFERENCES chats(chat_id)
            )
        ''')
        
        # ============ МИГРАЦИИ ============
        # Автоматически добавляем новые колонки в существующие таблицы
        
        cursor.execute("PRAGMA table_info(users)")
        existing_columns = {col[1] for col in cursor.fetchall()}
        
        migrations = {
            'language': 'TEXT',
            'is_premium': '25',
        }
        
        for col_name, col_type in migrations.items():
            if col_name not in existing_columns:
                print(f"[i] Миграция: добавляю колонку '{col_name}' в таблицу users")
                cursor.execute(f"ALTER TABLE users ADD COLUMN {col_name} {col_type}")
        
        # Индексы
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_chat_members_user ON chat_members(user_id)')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_chat_members_chat ON chat_members(chat_id)')
        
        self.conn.commit()
        
    def upsert_user(self, user_data: dict):
        """Добавляет или обновляет пользователя."""
        cursor = self.conn.cursor()
        
        cursor.execute('SELECT last_updated FROM users WHERE user_id = ?', (user_data['user_id'],))
        existing = cursor.fetchone()
        
        now = datetime.now(timezone.utc).isoformat()
        
        # Получаем значение is_premium, если его нет — ставим 0
        is_prem = user_data.get('is_premium', 0)

        if existing:
            last_updated = datetime.fromisoformat(existing[0])
            if (datetime.now(timezone.utc) - last_updated).total_seconds() < 86400:
                return
                
            cursor.execute('''
                UPDATE users SET
                    username = ?, first_name = ?, last_name = ?,
                    phone = ?, bio = ?, language = ?, has_photo = ?,
                    is_premium = ?,  -- НОВОЕ ПОЛЕ
                    last_seen_status = ?, last_seen_date = ?,
                    last_updated = ?, score = ?, category = ?
                WHERE user_id = ?
            ''', (
                user_data.get('username', ''),
                user_data.get('first_name', ''),
                user_data.get('last_name', ''),
                user_data.get('phone', ''),
                user_data.get('bio', ''),
                user_data.get('language', ''),
                user_data.get('has_photo', 0),
                is_prem,  # ЗНАЧЕНИЕ
                user_data.get('last_seen_status', ''),
                user_data.get('last_seen_date', ''),
                now,
                user_data.get('score', 0),
                user_data.get('category', ''),
                user_data['user_id']
            ))
        else:
            cursor.execute('''
                INSERT INTO users (
                    user_id, username, first_name, last_name, phone, bio, language,
                    has_photo, is_premium, last_seen_status, last_seen_date,  -- НОВОЕ ПОЛЕ
                    first_seen, last_updated, score, category
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ''', (
                user_data['user_id'],
                user_data.get('username', ''),
                user_data.get('first_name', ''),
                user_data.get('last_name', ''),
                user_data.get('phone', ''),
                user_data.get('bio', ''),
                user_data.get('language', ''),
                user_data.get('has_photo', 0),
                is_prem,  # ЗНАЧЕНИЕ
                user_data.get('last_seen_status', ''),
                user_data.get('last_seen_date', ''),
                now, now,
                user_data.get('score', 0),
                user_data.get('category', '')
            ))
        
        self.conn.commit()
    
    def add_chat_member(self, user_id: int, chat_id: int, msg_count: int = 0, 
                       last_msg_date: str = None):
        """Добавляет связь пользователь-чат."""
        cursor = self.conn.cursor()
        now = datetime.now(timezone.utc).isoformat()
        
        cursor.execute('''
            INSERT OR REPLACE INTO chat_members 
            (user_id, chat_id, msg_count, last_msg_date, parsed_at)
            VALUES (?, ?, ?, ?, ?)
        ''', (user_id, chat_id, msg_count, last_msg_date or '', now))
        
        self.conn.commit()
    
    def upsert_chat(self, chat_data: dict):
        """Добавляет или обновляет чат."""
        cursor = self.conn.cursor()
        now = datetime.now(timezone.utc).isoformat()
        
        cursor.execute('SELECT first_parsed FROM chats WHERE chat_id = ?', (chat_data['chat_id'],))
        existing = cursor.fetchone()
        
        if existing:
            cursor.execute('''
                UPDATE chats SET title = ?, username = ?, chat_type = ?,
                members_count = ?, last_parsed = ?
                WHERE chat_id = ?
            ''', (
                chat_data['title'],
                chat_data.get('username', ''),
                chat_data['chat_type'],
                chat_data.get('members_count', 0),
                now,
                chat_data['chat_id']
            ))
        else:
            cursor.execute('''
                INSERT INTO chats (chat_id, title, username, chat_type,
                members_count, first_parsed, last_parsed)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            ''', (
                chat_data['chat_id'],
                chat_data['title'],
                chat_data.get('username', ''),
                chat_data['chat_type'],
                chat_data.get('members_count', 0),
                now, now
            ))
        
        self.conn.commit()
    
    def create_session(self, chat_id: int, mode: str) -> int:
        """Создаёт новую сессию парсинга."""
        cursor = self.conn.cursor()
        now = datetime.now(timezone.utc).isoformat()
        
        cursor.execute('''
            INSERT INTO parse_sessions (chat_id, started_at, status, mode)
            VALUES (?, ?, 'running', ?)
        ''', (chat_id, now, mode))
        
        self.conn.commit()
        return cursor.lastrowid
    
    def update_session(self, session_id: int, **kwargs):
        """Обновляет сессию."""
        cursor = self.conn.cursor()
        
        fields = []
        values = []
        for key, value in kwargs.items():
            fields.append(f"{key} = ?")
            values.append(value)
        
        values.append(session_id)
        
        cursor.execute(f'''
            UPDATE parse_sessions SET {', '.join(fields)}
            WHERE id = ?
        ''', values)
        
        self.conn.commit()
    
    def get_incomplete_sessions(self) -> List[dict]:
        """Возвращает незавершённые сессии."""
        cursor = self.conn.cursor()
        cursor.execute('''
            SELECT s.*, c.title, c.chat_type
            FROM parse_sessions s
            JOIN chats c ON s.chat_id = c.chat_id
            WHERE s.status = 'running'
            ORDER BY s.started_at DESC
        ''')
        
        return [dict(row) for row in cursor.fetchall()]
    
    def get_users_in_chats(self, chat_ids: List[int]) -> List[dict]:
        """Возвращает пользователей из указанных чатов."""
        cursor = self.conn.cursor()
        placeholders = ','.join('?' * len(chat_ids))
        
        cursor.execute(f'''
            SELECT 
                u.*,
                GROUP_CONCAT(c.title, ' | ') as chats,
                COUNT(DISTINCT cm.chat_id) as chats_count,
                SUM(cm.msg_count) as total_messages
            FROM users u
            JOIN chat_members cm ON u.user_id = cm.user_id
            JOIN chats c ON cm.chat_id = c.chat_id
            WHERE cm.chat_id IN ({placeholders})
            GROUP BY u.user_id
            ORDER BY u.score DESC
        ''', chat_ids)
        
        return [dict(row) for row in cursor.fetchall()]
    
    def get_chat_intersections(self, chat_ids: List[int]) -> List[dict]:
        """Возвращает пересечения между чатами."""
        cursor = self.conn.cursor()
        placeholders = ','.join('?' * len(chat_ids))
        
        cursor.execute(f'''
            SELECT 
                u.user_id,
                u.username,
                u.first_name,
                u.last_name,
                u.score,
                u.category,
                GROUP_CONCAT(c.title, ' | ') as chats,
                COUNT(DISTINCT cm.chat_id) as chats_count
            FROM users u
            JOIN chat_members cm ON u.user_id = cm.user_id
            JOIN chats c ON cm.chat_id = c.chat_id
            WHERE cm.chat_id IN ({placeholders})
            GROUP BY u.user_id
            HAVING chats_count > 1
            ORDER BY chats_count DESC, u.score DESC
        ''', chat_ids)
        
        return [dict(row) for row in cursor.fetchall()]
    
    def get_analytics(self, chat_ids: List[int]) -> dict:
        """Возвращает аналитику по чатам."""
        cursor = self.conn.cursor()
        placeholders = ','.join('?' * len(chat_ids))
        
        cursor.execute(f'''
            SELECT 
                COUNT(DISTINCT u.user_id) as total_users,
                COUNT(DISTINCT CASE WHEN u.username IS NOT NULL AND u.username != '' THEN u.user_id END) as with_username,
                COUNT(DISTINCT CASE WHEN u.bio IS NOT NULL AND u.bio != '' THEN u.user_id END) as with_bio,
                COUNT(DISTINCT CASE WHEN u.has_photo = 1 THEN u.user_id END) as with_photo,
                AVG(cm.msg_count) as avg_messages,
                SUM(cm.msg_count) as total_messages
            FROM users u
            JOIN chat_members cm ON u.user_id = cm.user_id
            WHERE cm.chat_id IN ({placeholders})
        ''', chat_ids)
        
        stats = dict(cursor.fetchone())
        
        cursor.execute(f'''
            SELECT category, COUNT(*) as count
            FROM users u
            JOIN chat_members cm ON u.user_id = cm.user_id
            WHERE cm.chat_id IN ({placeholders})
            GROUP BY category
        ''', chat_ids)
        
        stats['categories'] = {row['category']: row['count'] for row in cursor.fetchall()}
        
        cursor.execute(f'''
            SELECT 
                u.user_id,
                u.username,
                u.first_name,
                u.last_name,
                SUM(cm.msg_count) as total_msg
            FROM users u
            JOIN chat_members cm ON u.user_id = cm.user_id
            WHERE cm.chat_id IN ({placeholders})
            GROUP BY u.user_id
            ORDER BY total_msg DESC
            LIMIT 10
        ''', chat_ids)
        
        stats['top_active'] = [dict(row) for row in cursor.fetchall()]
        
        return stats
    
    def close(self):
        if self.conn:
            self.conn.close()

# ==================== КОНФИГУРАЦИЯ ====================

DEFAULT_CONFIG = {
    'telegram': {
        'api_id': '',
        'api_hash': '',
        'phone': '',
    },
    'filters': {
        'active_days': '7',
        'min_messages': '1',
        'has_username': 'no',
        'has_photo': 'no',
        'has_bio': 'no',
        'min_bio_length': '0',
        'keywords_bio': '',
        'keywords_exclude': '',
        'keywords_messages': '',
        'languages': '',  # ru,en,uk
        'regex_bio': '',
        'regex_username': '',
    },
    'scoring': {
        'has_username': '5',
        'has_bio': '3',
        'has_photo': '3',
        'is_premium': '25',
        'active_3_days': '10',
        'active_7_days': '5',
        'per_message': '2',
        'per_message_max': '20',
        'keyword_in_bio': '15',
        'long_messages': '5',
        'threshold_hot': '80',
        'threshold_warm': '50',
        'threshold_cold': '20'
    },
    'parsing': {
        'scan_messages_limit': '5000',
        'scan_messages_days': '30',
        'request_delay': '0.5',
    },
    'export': {
        'formats': 'csv,excel,json',
        'csv_delimiter': ';',
        'google_sheet_name': '',
    }
}


def load_config() -> configparser.ConfigParser:
    """Загружает или создаёт config.ini."""
    config = configparser.ConfigParser()
    
    if os.path.exists(CONFIG_FILE):
        config.read(CONFIG_FILE, encoding='utf-8')
        print(f"[✓] Конфигурация загружена из {CONFIG_FILE}")
    else:
        print(f"[i] Файл {CONFIG_FILE} не найден, создаю...")
        config.read_dict(DEFAULT_CONFIG)
        save_config(config)
    
    for section, params in DEFAULT_CONFIG.items():
        if section not in config:
            config[section] = params
        else:
            for key, value in params.items():
                if key not in config[section]:
                    config[section][key] = value
    
    return config


def save_config(config: configparser.ConfigParser):
    """Сохраняет конфиг."""
    with open(CONFIG_FILE, 'w', encoding='utf-8') as f:
        config.write(f)
    print(f"[✓] Конфигурация сохранена в {CONFIG_FILE}")


def interactive_config(config: configparser.ConfigParser) -> bool:
    """Интерактивное изменение настроек."""
    print("\n" + "=" * 60)
    print("  ТЕКУЩИЕ НАСТРОЙКИ")
    print("=" * 60)
    
    print("\n[Фильтры]")
    print(f"  Активность (дней):        {config['filters']['active_days']}")
    print(f"  Мин. сообщений:           {config['filters']['min_messages']}")
    print(f"  Только с username:        {config['filters']['has_username']}")
    print(f"  Только с фото:            {config['filters']['has_photo']}")
    print(f"  Только с bio:             {config['filters']['has_bio']}")
    print(f"  Языки (ru,en,uk):         {config['filters']['languages'] or 'все'}")
    print(f"  Ключевые слова (bio):     {config['filters']['keywords_bio'] or '—'}")
    print(f"  Исключить слова:          {config['filters']['keywords_exclude'] or '—'}")
    print(f"  Regex фильтр (bio):       {config['filters']['regex_bio'] or '—'}")
    
    print("\n[Парсинг]")
    print(f"  Лимит сообщений:          {config['parsing']['scan_messages_limit']}")
    print(f"  Глубина (дней):           {config['parsing']['scan_messages_days']}")
    
    print("\n[Экспорт]")
    print(f"  Форматы:                  {config['export']['formats']}")
    
    print("\n" + "=" * 60)
    
    answer = input("\nИзменить настройки? (y/n): ").strip().lower()
    if answer != 'y':
        return False
    
    print("\n[Нажмите Enter, чтобы оставить текущее значение]\n")
    
    val = input(f"Активность (дней) [{config['filters']['active_days']}]: ").strip()
    if val:
        config['filters']['active_days'] = val
    
    val = input(f"Мин. сообщений [{config['filters']['min_messages']}]: ").strip()
    if val:
        config['filters']['min_messages'] = val
    
    val = input(f"Только с username (yes/no) [{config['filters']['has_username']}]: ").strip()
    if val:
        config['filters']['has_username'] = val
    
    val = input(f"Языки через запятую (ru,en,uk или пусто) [{config['filters']['languages']}]: ").strip()
    if val is not None:
        config['filters']['languages'] = val
    
    val = input(f"Ключевые слова в bio [{config['filters']['keywords_bio']}]: ").strip()
    if val is not None:
        config['filters']['keywords_bio'] = val
    
    val = input(f"Исключить слова [{config['filters']['keywords_exclude']}]: ").strip()
    if val is not None:
        config['filters']['keywords_exclude'] = val
    
    val = input(f"Regex для bio (например: @\\w+) [{config['filters']['regex_bio']}]: ").strip()
    if val is not None:
        config['filters']['regex_bio'] = val
    
    save_config(config)
    return True


# ==================== УТИЛИТЫ ====================

def load_blacklist() -> Set[int]:
    """Загружает чёрный список user_id из файла."""
    if not os.path.exists(BLACKLIST_FILE):
        return set()
    
    blacklist = set()
    with open(BLACKLIST_FILE, 'r') as f:
        for line in f:
            line = line.strip()
            if line and line.isdigit():
                blacklist.add(int(line))
    
    if blacklist:
        print(f"[i] Загружен чёрный список: {len(blacklist)} ID")
    
    return blacklist


def detect_language(text: str) -> Optional[str]:
    """Определяет язык текста."""
    if not LANGDETECT_AVAILABLE or not text:
        return None
    
    try:
        return detect(text)
    except LangDetectException:
        return None


def get_last_seen(user: User) -> tuple[str, Optional[datetime]]:
    """Возвращает (строка, datetime)."""
    status = user.status
    
    if isinstance(status, UserStatusOnline):
        return "Online", datetime.now(timezone.utc)
    
    if isinstance(status, UserStatusOffline):
        dt = status.was_online
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.strftime("%Y-%m-%d %H:%M:%S"), dt
    
    if isinstance(status, UserStatusRecently):
        return "Recently", datetime.now(timezone.utc) - timedelta(days=1)
    
    if isinstance(status, UserStatusLastWeek):
        return "Last week", datetime.now(timezone.utc) - timedelta(days=7)
    
    if isinstance(status, UserStatusLastMonth):
        return "Last month", datetime.now(timezone.utc) - timedelta(days=30)
    
    return "Hidden", None


def calculate_score(user_data: dict, config: configparser.ConfigParser) -> tuple[int, str]:
    """Вычисляет скор пользователя."""
    score = 0
    sc = config['scoring']
    
    if user_data.get('username'):
        score += int(sc['has_username'])
    
    if user_data.get('bio'):
        score += int(sc['has_bio'])

    if user_data.get('is_premium'):
        # Используем .get с дефолтом 0, на случай если в конфиге еще нет этого ключа
        score += int(sc.get('is_premium', 0)) 
        
        keywords = config['filters']['keywords_bio'].split(',')
        keywords = [k.strip().lower() for k in keywords if k.strip()]
        if keywords:
            bio_lower = user_data['bio'].lower()
            if any(kw in bio_lower for kw in keywords):
                score += int(sc['keyword_in_bio'])
    
    if user_data.get('has_photo'):
        score += int(sc['has_photo'])
    
    last_seen_dt = user_data.get('last_seen_datetime')
    if last_seen_dt:
        days_ago = (datetime.now(timezone.utc) - last_seen_dt).days
        if days_ago <= 3:
            score += int(sc['active_3_days'])
        elif days_ago <= 7:
            score += int(sc['active_7_days'])
    
    msg_count = user_data.get('msg_count', 0)
    if msg_count > 0:
        msg_score = msg_count * int(sc['per_message'])
        msg_score = min(msg_score, int(sc['per_message_max']))
        score += msg_score
    
    hot = int(sc['threshold_hot'])
    warm = int(sc['threshold_warm'])
    cold = int(sc['threshold_cold'])
    
    if score >= hot:
        category = SCORE_HOT
    elif score >= warm:
        category = SCORE_WARM
    elif score >= cold:
        category = SCORE_COLD
    else:
        category = SCORE_DEAD
    
    return score, category


def passes_filters(user_data: dict, config: configparser.ConfigParser, 
                  blacklist: Set[int]) -> tuple[bool, str]:
    """Проверяет все фильтры."""
    f = config['filters']
    
    # Чёрный список
    if user_data['user_id'] in blacklist:
        return False, "blacklisted"
    
    # Активность
    active_days = int(f['active_days'])
    if active_days > 0:
        last_seen_dt = user_data.get('last_seen_datetime')
        if not last_seen_dt:
            return False, "no_activity_data"
        cutoff = datetime.now(timezone.utc) - timedelta(days=active_days)
        if last_seen_dt < cutoff:
            return False, "inactive"
    
    # Username
    if f['has_username'].lower() == 'yes':
        if not user_data.get('username'):
            return False, "no_username"
    
    # Photo
    if f['has_photo'].lower() == 'yes':
        if not user_data.get('has_photo'):
            return False, "no_photo"
    
    # Bio
    if f['has_bio'].lower() == 'yes':
        if not user_data.get('bio'):
            return False, "no_bio"
    
    # Мин. длина bio
    min_bio_len = int(f.get('min_bio_length', 0))
    if min_bio_len > 0:
        bio = user_data.get('bio', '')
        if len(bio) < min_bio_len:
            return False, "bio_too_short"
    
    # Язык
    languages = [l.strip().lower() for l in f['languages'].split(',') if l.strip()]
    if languages and LANGDETECT_AVAILABLE:
        user_lang = user_data.get('language', '').lower()
        if user_lang and user_lang not in languages:
            return False, "wrong_language"
    
    # Ключевые слова в bio
    keywords = [k.strip().lower() for k in f['keywords_bio'].split(',') if k.strip()]
    if keywords:
        bio = user_data.get('bio', '').lower()
        first_name = user_data.get('first_name', '').lower()
        last_name = user_data.get('last_name', '').lower()
        text = f"{bio} {first_name} {last_name}"
        if not any(kw in text for kw in keywords):
            return False, "no_keywords"
    
    # Исключающие слова
    exclude = [k.strip().lower() for k in f['keywords_exclude'].split(',') if k.strip()]
    if exclude:
        bio = user_data.get('bio', '').lower()
        first_name = user_data.get('first_name', '').lower()
        last_name = user_data.get('last_name', '').lower()
        text = f"{bio} {first_name} {last_name}"
        if any(kw in text for kw in exclude):
            return False, "excluded_keyword"
    
    # Regex фильтры
    regex_bio = f.get('regex_bio', '').strip()
    if regex_bio:
        bio = user_data.get('bio', '')
        try:
            if not re.search(regex_bio, bio, re.IGNORECASE):
                return False, "regex_bio_no_match"
        except re.error:
            pass
    
    regex_username = f.get('regex_username', '').strip()
    if regex_username:
        username = user_data.get('username', '')
        try:
            if not re.search(regex_username, username, re.IGNORECASE):
                return False, "regex_username_no_match"
        except re.error:
            pass
    
    # Мин. сообщений
    min_msg = int(f['min_messages'])
    if min_msg > 0:
        if user_data.get('msg_count', 0) < min_msg:
            return False, "not_enough_messages"
    
    return True, ""


async def get_bio_safe(client: TelegramClient, user_id: int, delay: float) -> str:
    """Получает bio с обработкой ошибок."""
    try:
        full = await client(GetFullUserRequest(user_id))
        await asyncio.sleep(delay)
        return full.full_user.about or ""
    except errors.FloodWaitError as e:
        print(f"\n[!] FloodWait {e.seconds}с при получении bio user_id={user_id}")
        await asyncio.sleep(e.seconds + 1)
        try:
            full = await client(GetFullUserRequest(user_id))
            await asyncio.sleep(delay)
            return full.full_user.about or ""
        except Exception:
            return ""
    except Exception:
        return ""


# ==================== GRACEFUL SHUTDOWN ====================

def signal_handler(sig, frame):
    """Обработчик Ctrl+C."""
    global shutdown_requested
    print("\n\n[!] Получен сигнал прерывания (Ctrl+C)")
    print("[i] Сохраняю текущий прогресс...")
    shutdown_requested = True


signal.signal(signal.SIGINT, signal_handler)


# ==================== ПАРСИНГ ====================

async def parse_participants(client: TelegramClient, entity, db: Database, 
                            config: configparser.ConfigParser, session_id: int):
    """Режим: список участников."""
    print("[…] Получаю список участников...\n")
    
    participants = []
    try:
        async for user in client.iter_participants(entity, aggressive=True):
            participants.append(user)
            if shutdown_requested:
                break
    except errors.ChatAdminRequiredError:
        print("[✗] Список участников скрыт (нужны права админа)")
        return None
    except errors.FloodWaitError as e:
        print(f"[!] FloodWait {e.seconds}с")
        await asyncio.sleep(e.seconds + 1)
        async for user in client.iter_participants(entity, aggressive=True):
            participants.append(user)
            if shutdown_requested:
                break
    
    print(f"[✓] Получено: {len(participants)} участников\n")
    db.update_session(session_id, total_users=len(participants))
    
    return participants


async def parse_messages(client: TelegramClient, entity, db: Database,
                        config: configparser.ConfigParser, session_id: int):
    """Режим: сканирование сообщений."""
    print("[…] Сканирую историю сообщений...\n")
    
    limit = int(config['parsing']['scan_messages_limit']) or None
    days = int(config['parsing']['scan_messages_days'])
    offset_date = None
    if days > 0:
        offset_date = datetime.now(timezone.utc) - timedelta(days=days)
    
    users_cache = {}
    user_stats = {}
    scanned = 0
    
    try:
        async for msg in client.iter_messages(entity, limit=limit):
            if shutdown_requested:
                break
            
            if offset_date and msg.date:
                msg_date = msg.date
                if msg_date.tzinfo is None:
                    msg_date = msg_date.replace(tzinfo=timezone.utc)
                if msg_date < offset_date:
                    break
            
            scanned += 1
            if scanned % 500 == 0:
                sys.stdout.write(f"\r  Сообщений: {scanned} | Авторов: {len(users_cache)}")
                sys.stdout.flush()
            
            if not msg.sender_id:
                continue
            
            sender = msg.sender
            if not sender or getattr(sender, 'bot', False):
                continue
            if not hasattr(sender, 'first_name'):
                continue
            
            uid = sender.id
            users_cache[uid] = sender
            
            if uid not in user_stats:
                user_stats[uid] = {
                    'msg_count': 0,
                    'last_msg_date': None,
                    'samples': [],
                    'keyword_matched': False
                }
            
            stats = user_stats[uid]
            stats['msg_count'] += 1
            
            if stats['last_msg_date'] is None or msg.date > stats['last_msg_date']:
                stats['last_msg_date'] = msg.date
            
            text = msg.text or msg.message or ""
            if text and len(stats['samples']) < 3:
                stats['samples'].append(text[:150].replace("\n", " "))
            
            keywords = config['filters']['keywords_messages'].split(',')
            keywords = [k.strip().lower() for k in keywords if k.strip()]
            if keywords and not stats['keyword_matched']:
                if any(kw in text.lower() for kw in keywords):
                    stats['keyword_matched'] = True
    
    except errors.FloodWaitError as e:
        print(f"\n[!] FloodWait {e.seconds}с")
        await asyncio.sleep(e.seconds + 1)
    
    print(f"\r  Сообщений: {scanned} | Авторов: {len(users_cache)}")
    print()
    
    db.update_session(session_id, total_users=len(users_cache))
    
    return users_cache, user_stats


async def process_users(client: TelegramClient, users, user_stats, 
                       chat_id: int, db: Database, config: configparser.ConfigParser,
                       session_id: int, blacklist: Set[int]):
    """Обрабатывает пользователей."""
    if isinstance(users, dict):
        user_list = list(users.values())
    else:
        user_list = users
    
    total = len(user_list)
    delay = float(config['parsing']['request_delay'])
    
    print(f"[…] Обрабатываю {total} пользователей...\n")
    
    stats_counters = {
        'processed': 0,
        'saved': 0,
        'skipped_inactive': 0,
        'skipped_filters': 0,
        'skipped_bots': 0,
        'skipped_blacklist': 0,
    }
    
    for idx, user in enumerate(user_list, start=1):
        if shutdown_requested:
            print("\n[!] Прерывание — сохраняю обработанное...")
            break
        
        if user.bot:
            stats_counters['skipped_bots'] += 1
            continue
        
        uid = user.id
        msg_stats = user_stats.get(uid) if user_stats else None
        
        last_seen_str, last_seen_dt = get_last_seen(user)
        
        if not last_seen_dt and msg_stats and msg_stats.get('last_msg_date'):
            dt = msg_stats['last_msg_date']
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            last_seen_dt = dt
            last_seen_str = f"Msg: {dt.strftime('%Y-%m-%d %H:%M')}"
        
        bio = await get_bio_safe(client, uid, delay)
        
        # Определяем язык
        language = None
        if LANGDETECT_AVAILABLE:
            text_for_lang = f"{user.first_name or ''} {user.last_name or ''} {bio}"
            language = detect_language(text_for_lang)
        
        has_photo = 1 if user.photo else 0
        is_premium = 1 if getattr(user, 'premium', False) else 0
        
        user_data = {
            'user_id': uid,
            'username': user.username or '',
            'first_name': user.first_name or '',
            'last_name': user.last_name or '',
            'phone': user.phone or '',
            'bio': bio,
            'language': language or '',
            'has_photo': has_photo,
            'is_premium': is_premium,
            'last_seen_status': last_seen_str,
            'last_seen_date': last_seen_dt.isoformat() if last_seen_dt else '',
            'last_seen_datetime': last_seen_dt,
            'msg_count': msg_stats['msg_count'] if msg_stats else 0,
            'has_photo': has_photo,
            'is_premium': 1 if getattr(user, 'premium', False) else 0,
        }
        
        score, category = calculate_score(user_data, config)
        user_data['score'] = score
        user_data['category'] = category
        
        passes, reason = passes_filters(user_data, config, blacklist)
        
        if not passes:
            if reason == 'inactive':
                stats_counters['skipped_inactive'] += 1
            elif reason == 'blacklisted':
                stats_counters['skipped_blacklist'] += 1
            else:
                stats_counters['skipped_filters'] += 1
        else:
            db.upsert_user(user_data)
            
            last_msg_date = None
            if msg_stats and msg_stats.get('last_msg_date'):
                dt = msg_stats['last_msg_date']
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                last_msg_date = dt.isoformat()
            
            db.add_chat_member(
                uid, chat_id,
                msg_count=user_data['msg_count'],
                last_msg_date=last_msg_date
            )
            
            stats_counters['saved'] += 1
        
        stats_counters['processed'] += 1
        
        progress = idx / total * 100
        sys.stdout.write(
            f"\r  [{idx}/{total}] {progress:.1f}% | "
            f"Сохранено: {stats_counters['saved']} | "
            f"Пропущено: {stats_counters['skipped_inactive'] + stats_counters['skipped_filters']}"
        )
        sys.stdout.flush()
    
    print("\n")
    
    db.update_session(
        session_id,
        processed_users=stats_counters['processed'],
        saved_users=stats_counters['saved']
    )
    
    return stats_counters


# ==================== АНАЛИТИКА ====================

def show_analytics(db: Database, chat_ids: List[int]):
    """Показывает аналитику в терминале."""
    analytics = db.get_analytics(chat_ids)
    
    print("\n" + "═" * 70)
    print("  📊 АНАЛИТИКА")
    print("═" * 70)
    
    total = analytics['total_users']
    with_username = analytics['with_username']
    with_bio = analytics['with_bio']
    with_photo = analytics['with_photo']
    
    print(f"\n  Всего пользователей:      {total}")
    print(f"  С username:               {with_username} ({with_username/total*100:.1f}%)")
    print(f"  С заполненным bio:        {with_bio} ({with_bio/total*100:.1f}%)")
    print(f"  С фото профиля:           {with_photo} ({with_photo/total*100:.1f}%)")
    
    avg_msg = analytics.get('avg_messages') or 0
    total_msg = analytics.get('total_messages') or 0
    print(f"\n  Всего сообщений:          {total_msg}")
    print(f"  Среднее на человека:      {avg_msg:.1f}")
    
    # Категории
    print("\n  Распределение по категориям:")
    categories = analytics.get('categories', {})
    for cat in [SCORE_HOT, SCORE_WARM, SCORE_COLD, SCORE_DEAD]:
        count = categories.get(cat, 0)
        if total > 0:
            print(f"    {cat:12} {count:5} ({count/total*100:5.1f}%)")
    
    # Пересечения (если несколько чатов)
    if len(chat_ids) > 1:
        intersections = db.get_chat_intersections(chat_ids)
        print(f"\n  Пересечения чатов:")
        print(f"    Пользователей в >1 чате:  {len(intersections)}")
        
        # Распределение по кол-ву чатов
        chat_counts = Counter([u['chats_count'] for u in intersections])
        for count in sorted(chat_counts.keys(), reverse=True):
            num = chat_counts[count]
            print(f"      В {count} чатах:              {num}")
    
    # Топ активных
    top = analytics.get('top_active', [])
    if top:
        print("\n  Топ-10 активных пользователей:")
        for i, u in enumerate(top, 1):
            username = f"@{u['username']}" if u['username'] else '—'
            name = f"{u['first_name']} {u['last_name']}".strip() or '—'
            print(f"    {i:2}. {username:20} {name:25} ({u['total_msg']} сообщ.)")
    
    print("\n" + "═" * 70 + "\n")


# ==================== ЭКСПОРТ ====================

def export_csv(data: List[dict], filepath: str, config: configparser.ConfigParser):
    """Экспорт в CSV."""
    delimiter = config['export']['csv_delimiter']
    
    if not data:
        return
    
    with open(filepath, 'w', newline='', encoding='utf-8-sig') as f:
        writer = csv.DictWriter(f, fieldnames=data[0].keys(), delimiter=delimiter)
        writer.writeheader()
        writer.writerows(data)
    
    print(f"[✓] CSV: {filepath}")


def export_excel(data: List[dict], filepath: str):
    """Экспорт в Excel."""
    if not EXCEL_AVAILABLE:
        print("[!] openpyxl не установлен")
        return
    
    if not data:
        return
    
    wb = Workbook()
    ws = wb.active
    ws.title = "Users"
    
    headers = list(data[0].keys())
    ws.append(headers)
    
    header_fill = PatternFill(start_color="366092", end_color="366092", fill_type="solid")
    header_font = Font(bold=True, color="FFFFFF")
    
    for cell in ws[1]:
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center", vertical="center")
    
    for row_data in data:
        ws.append(list(row_data.values()))
    
    for column in ws.columns:
        max_length = 0
        column_letter = column[0].column_letter
        for cell in column:
            try:
                if len(str(cell.value)) > max_length:
                    max_length = len(str(cell.value))
            except:
                pass
        adjusted_width = min(max_length + 2, 50)
        ws.column_dimensions[column_letter].width = adjusted_width
    
    wb.save(filepath)
    print(f"[✓] Excel: {filepath}")


def export_json(data: List[dict], filepath: str):
    """Экспорт в JSON."""
    if not data:
        return
    
    with open(filepath, 'w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    
    print(f"[✓] JSON: {filepath}")


def export_google_sheets(data: List[dict], config: configparser.ConfigParser):
    """Экспорт в Google Sheets."""
    if not GSPREAD_AVAILABLE:
        print("[!] gspread не установлен")
        return
    
    if not os.path.exists(GOOGLE_CREDS_FILE):
        print(f"[!] Файл {GOOGLE_CREDS_FILE} не найден")
        return
    
    if not data:
        return
    
    try:
        scopes = [
            'https://www.googleapis.com/auth/spreadsheets',
            'https://www.googleapis.com/auth/drive'
        ]
        
        creds = Credentials.from_service_account_file(GOOGLE_CREDS_FILE, scopes=scopes)
        client = gspread.authorize(creds)
        
        sheet_name = config['export']['google_sheet_name'] or f"Telegram Parser {datetime.now().strftime('%Y-%m-%d %H:%M')}"
        
        sh = client.create(sheet_name)
        worksheet = sh.sheet1
        
        # Заголовки
        headers = list(data[0].keys())
        worksheet.append_row(headers)
        
        # Данные (пакетами по 100 строк)
        for i in range(0, len(data), 100):
            batch = data[i:i+100]
            rows = [list(row.values()) for row in batch]
            worksheet.append_rows(rows)
        
        # Форматирование заголовков
        worksheet.format('1', {
            'backgroundColor': {'red': 0.2, 'green': 0.4, 'blue': 0.6},
            'textFormat': {'bold': True, 'foregroundColor': {'red': 1, 'green': 1, 'blue': 1}}
        })
        
        print(f"[✓] Google Sheets: {sh.url}")
        
    except Exception as e:
        print(f"[✗] Ошибка экспорта в Google Sheets: {e}")


def export_intersections(db: Database, chat_ids: List[int], config: configparser.ConfigParser):
    """Экспортирует отчёт по пересечениям."""
    if len(chat_ids) < 2:
        return
    
    intersections = db.get_chat_intersections(chat_ids)
    
    if not intersections:
        return
    
    export_data = []
    for u in intersections:
        export_data.append({
            'user_id': u['user_id'],
            'username': u['username'],
            'first_name': u['first_name'],
            'last_name': u['last_name'],
            'chats_count': u['chats_count'],
            'chats': u['chats'],
            'score': u['score'],
            'category': u['category'],
        })
    
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    
    os.makedirs(OUTPUT_DIR, exist_ok=True)
    
    # CSV
    filepath = f"{OUTPUT_DIR}/intersections_{timestamp}.csv"
    export_csv(export_data, filepath, config)
    
    # Excel
    if EXCEL_AVAILABLE:
        filepath = f"{OUTPUT_DIR}/intersections_{timestamp}.xlsx"
        export_excel(export_data, filepath)
    
    print(f"\n[✓] Отчёт по пересечениям: {len(export_data)} пользователей")


def export_all(db: Database, chat_ids: List[int], config: configparser.ConfigParser):
    """Экспортирует данные во все форматы."""
    users = db.get_users_in_chats(chat_ids)
    
    if not users:
        print("[!] Нет данных для экспорта")
        return
    
    export_data = []
    for u in users:
        export_data.append({
            'user_id': u['user_id'],
            'username': u['username'],
            'profile_link': f"https://t.me/{u['username']}" if u['username'] else '',
            'first_name': u['first_name'],
            'last_name': u['last_name'],
            'phone': u['phone'],
            'bio': u['bio'],
            'language': u['language'],
            'has_photo': u['has_photo'],
            'is_premium': u.get('is_premium', 0),
            'last_seen': u['last_seen_status'],
            'chats': u['chats'],
            'chats_count': u['chats_count'],
            'total_messages': u['total_messages'] or 0,
            'score': u['score'],
            'category': u['category'],
        })
    
    os.makedirs(OUTPUT_DIR, exist_ok=True)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    base_name = f"export_{timestamp}"
    
    formats = config['export']['formats'].split(',')
    
    for fmt in formats:
        fmt = fmt.strip().lower()
        if fmt == 'csv':
            export_csv(export_data, f"{OUTPUT_DIR}/{base_name}.csv", config)
        elif fmt == 'excel':
            export_excel(export_data, f"{OUTPUT_DIR}/{base_name}.xlsx")
        elif fmt == 'json':
            export_json(export_data, f"{OUTPUT_DIR}/{base_name}.json")
        elif fmt == 'google_sheets':
            export_google_sheets(export_data, config)
    
    # Отдельный отчёт по пересечениям
    if len(chat_ids) > 1:
        export_intersections(db, chat_ids, config)
    
    print(f"\n[✓] Экспортировано {len(export_data)} пользователей")


# ==================== MAIN ====================

async def main():
    global shutdown_requested
    
    print(f"\n{'=' * 60}")
    print(f"  Telegram Parser v{VERSION}")
    print(f"{'=' * 60}\n")
    
    config = load_config()
    
    if not config['telegram']['api_id']:
        print("Настройка Telegram API:\n")
        config['telegram']['api_id'] = input("api_id: ").strip()
        config['telegram']['api_hash'] = input("api_hash: ").strip()
        config['telegram']['phone'] = input("Телефон: ").strip()
        save_config(config)
    
    interactive_config(config)
    
    db = Database()
    blacklist = load_blacklist()
    
    incomplete = db.get_incomplete_sessions()
    if incomplete:
        print(f"\n[!] Найдено {len(incomplete)} незавершённых парсингов:\n")
        for i, sess in enumerate(incomplete, 1):
            started = datetime.fromisoformat(sess['started_at']).strftime('%Y-%m-%d %H:%M')
            print(f"  {i}. {sess['title']} ({sess['mode']}) — {started}")
            print(f"     Обработано: {sess['processed_users'] or 0}/{sess['total_users'] or '?'}")
        
        print(f"\n  {len(incomplete) + 1}. Начать новый парсинг")
        
        choice = input("\nВыбор: ").strip()
        try:
            choice = int(choice)
            if 1 <= choice <= len(incomplete):
                print("\n[i] Продолжение незавершённых сессий в разработке.")
                print("    Начинаю новый парсинг...\n")
        except:
            pass
    
    os.makedirs(SESSIONS_DIR, exist_ok=True)
    phone = config['telegram']['phone']
    session_file = f"{SESSIONS_DIR}/session_{phone.replace('+', '')}"
    
    client = TelegramClient(
        session_file,
        int(config['telegram']['api_id']),
        config['telegram']['api_hash']
    )
    
    print("[…] Подключение к Telegram...")
    await client.start(phone=phone)
    me = await client.get_me()
    print(f"[✓] Авторизован: {me.first_name} (@{me.username or '—'})\n")
    
    print("[…] Загружаю список групп...\n")
    dialogs = await client.get_dialogs()
    groups = [d for d in dialogs if d.is_group or d.is_channel]
    
    if not groups:
        print("[✗] Вы не состоите ни в одной группе")
        await client.disconnect()
        db.close()
        return
    
    print(f"{'#':>4}  {'Название':<45} {'Участников'}")
    print("-" * 70)
    for i, g in enumerate(groups, start=1):
        count = getattr(g.entity, 'participants_count', '?')
        title = (g.title or "Без названия")[:43]
        print(f"{i:>4}  {title:<45} {count}")
    
    print("\n[Можно выбрать несколько: 1,3,5 или диапазон: 1-10]")
    selection = input("Номера групп: ").strip()
    
    selected_indices = set()
    for part in selection.split(','):
        part = part.strip()
        if '-' in part:
            start, end = part.split('-')
            selected_indices.update(range(int(start), int(end) + 1))
        else:
            selected_indices.add(int(part))
    
    selected_groups = [groups[i - 1] for i in sorted(selected_indices) if 1 <= i <= len(groups)]
    
    if not selected_groups:
        print("[✗] Ничего не выбрано")
        await client.disconnect()
        db.close()
        return
    
    print(f"\n[✓] Выбрано групп: {len(selected_groups)}\n")
    
    print("Режим парсинга:")
    print("  1 — Список участников")
    print("  2 — Сканирование сообщений")
    print("  3 — Оба режима")
    
    mode_choice = int(input("\nРежим: ").strip())
    
    for group in selected_groups:
        if shutdown_requested:
            break
        
        entity = group.entity
        chat_id = entity.id
        
        print("\n" + "=" * 70)
        print(f"  {group.title}")
        print("=" * 70 + "\n")
        
        db.upsert_chat({
            'chat_id': chat_id,
            'title': group.title,
            'username': getattr(entity, 'username', None),
            'chat_type': 'channel' if getattr(entity, 'broadcast', False) else 'group',
            'members_count': getattr(entity, 'participants_count', None),
        })
        
        all_users = []
        all_stats = {}
        
        if mode_choice in (1, 3):
            session_id = db.create_session(chat_id, 'participants')
            users = await parse_participants(client, entity, db, config, session_id)
            
            if users:
                stats = await process_users(client, users, None, chat_id, db, config, session_id, blacklist)
                db.update_session(session_id, status='completed', 
                                completed_at=datetime.now(timezone.utc).isoformat())
                all_users.extend(users)
        
        if mode_choice in (2, 3):
            session_id = db.create_session(chat_id, 'messages')
            users_cache, user_stats = await parse_messages(client, entity, db, config, session_id)
            
            if users_cache:
                existing_ids = {u.id for u in all_users}
                new_users = {uid: u for uid, u in users_cache.items() if uid not in existing_ids}
                new_stats = {uid: user_stats[uid] for uid in new_users}
                
                stats = await process_users(client, new_users, new_stats, chat_id, db, config, session_id, blacklist)
                db.update_session(session_id, status='completed',
                                completed_at=datetime.now(timezone.utc).isoformat())
    
    if shutdown_requested:
        print("\n[i] Парсинг прерван. Данные сохранены в базу.")
    
    # Аналитика
    chat_ids = [g.entity.id for g in selected_groups]
    show_analytics(db, chat_ids)
    
    # Экспорт
    export_all(db, chat_ids, config)
    
    await client.disconnect()
    db.close()
    
    print(f"\n{'=' * 60}")
    print("  ✅ Готово!")
    print(f"{'=' * 60}\n")


if __name__ == "__main__":
    asyncio.run(main())