"""
Score Recalculator v1.0
Пересчитывает баллы пользователей с учетом возраста аккаунта (ID) и Premium.
"""

import sqlite3
import configparser
from datetime import datetime, timezone

# ==================== КОНФИГУРАЦИЯ ====================

DB_FILE = "parser.db"
CONFIG_FILE = "config.ini"

# Примерные границы ID по годам (очень грубая оценка)
ID_LIMITS = {
    "old": 1500000000,   # ~2020 год
    "medium": 5000000000 # ~2022 год
    # Всё что больше 5 млрд - это 2023-2025
}

def load_config():
    config = configparser.ConfigParser()
    config.read(CONFIG_FILE, encoding='utf-8')
    return config['scoring']

def estimate_age_score(user_id, scoring_config):
    """Определяет балл за возраст аккаунта."""
    if user_id < ID_LIMITS['old']:
        return int(scoring_config.get('id_old', 15))
    elif user_id < ID_LIMITS['medium']:
        return int(scoring_config.get('id_medium', 5))
    else:
        return int(scoring_config.get('id_new', 0))

def calculate_new_score(user, config):
    score = 0
    
    # 1. Базовые поля
    if user['username']: score += int(config['has_username'])
    if user['bio']: score += int(config['has_bio'])
    if user['has_photo']: score += int(config['has_photo'])
    
    # 2. Активность (проверяем last_seen)
    if user['last_seen_date']:
        try:
            last_seen = datetime.fromisoformat(user['last_seen_date'])
            # Если таймзона не указана, считаем UTC
            if last_seen.tzinfo is None:
                last_seen = last_seen.replace(tzinfo=timezone.utc)
            
            days_diff = (datetime.now(timezone.utc) - last_seen).days
            if days_diff <= 3:
                score += int(config['active_3_days'])
            elif days_diff <= 7:
                score += int(config['active_7_days'])
        except ValueError:
            pass

    # 3. Возраст аккаунта (НОВОЕ)
    score += estimate_age_score(user['user_id'], config)

    # 4. Premium (если есть колонка в будущем, пока считаем 0, если нет данных)
    # score += int(config['is_premium']) if user.get('is_premium') else 0

    # Определение категории
    hot = int(config['threshold_hot'])
    warm = int(config['threshold_warm'])
    cold = int(config['threshold_cold'])

    if score >= hot: category = "🔥 HOT"
    elif score >= warm: category = "✅ WARM"
    elif score >= cold: category = "🔸 COLD"
    else: category = "⚪ DEAD"

    return score, category

def main():
    print("[…] Подключение к базе...")
    conn = sqlite3.connect(DB_FILE)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()

    config = load_config()
    
    # Получаем всех пользователей
    cursor.execute("SELECT * FROM users")
    users = cursor.fetchall()
    
    print(f"[…] Пересчет для {len(users)} пользователей...")
    
    updated_count = 0
    
    for user in users:
        new_score, new_cat = calculate_new_score(user, config)
        
        # Обновляем только если изменилось
        if new_score != user['score'] or new_cat != user['category']:
            cursor.execute('''
                UPDATE users SET score = ?, category = ? WHERE user_id = ?
            ''', (new_score, new_cat, user['user_id']))
            updated_count += 1
            
    conn.commit()
    conn.close()
    
    print(f"[✓] Готово! Обновлено записей: {updated_count}")
    print(f"    Теперь 'старички' получили больше баллов.")

if __name__ == "__main__":
    main()