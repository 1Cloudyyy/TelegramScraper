"""
Telegram Graph Builder v1.0
Строит интерактивный граф связей между чатами на основе пересечения аудитории.
"""

import sqlite3
import os
import networkx as nx
from pyvis.network import Network
import webbrowser

# ==================== КОНФИГУРАЦИЯ ====================

DB_FILE = "parser.db"
OUTPUT_FILE = "graph_chats.html"

# Настройки визуализации
MIN_INTERSECTION = 1    # Минимальное кол-во общих участников для связи
MIN_CHAT_SIZE = 0       # Не показывать чаты меньше N участников
THEME_BG_COLOR = "#222222"
THEME_TEXT_COLOR = "#ffffff"

# ==================== ЛОГИКА ====================

def get_db_connection():
    if not os.path.exists(DB_FILE):
        print(f"[!] База данных {DB_FILE} не найдена. Сначала запустите парсер.")
        exit()
    conn = sqlite3.connect(DB_FILE)
    conn.row_factory = sqlite3.Row
    return conn

def fetch_data(conn):
    """Загружает данные о чатах и пересечениях."""
    print("[…] Загружаю данные из базы...")
    cursor = conn.cursor()

    # 1. Получаем список чатов
    cursor.execute('''
        SELECT chat_id, title, members_count 
        FROM chats 
        WHERE members_count >= ?
    ''', (MIN_CHAT_SIZE,))
    chats = {row['chat_id']: dict(row) for row in cursor.fetchall()}
    
    if not chats:
        print("[!] В базе нет чатов. Запустите start.py и спарсите хотя бы одну группу.")
        exit()

    print(f"[✓] Чатов загружено: {len(chats)}")

    # 2. Ищем пересечения (общих пользователей)
    # Это SQL-магия: соединяем таблицу саму с собой по user_id
    print("[…] Анализирую пересечения аудиторий (может занять время)...")
    
    cursor.execute('''
        SELECT 
            t1.chat_id as chat_a, 
            t2.chat_id as chat_b, 
            COUNT(t1.user_id) as weight
        FROM chat_members t1
        JOIN chat_members t2 ON t1.user_id = t2.user_id
        WHERE t1.chat_id < t2.chat_id  -- Чтобы избежать дублей (A-B и B-A)
        GROUP BY t1.chat_id, t2.chat_id
        HAVING weight >= ?
    ''', (MIN_INTERSECTION,))
    
    edges = [dict(row) for row in cursor.fetchall()]
    print(f"[✓] Найдено связей: {len(edges)}")
    
    return chats, edges

def build_graph(chats, edges):
    """Строит граф NetworkX и конвертирует в PyVis."""
    print("[…] Генерация графа...")
    
    # Инициализация PyVis
    net = Network(height="750px", width="100%", bgcolor=THEME_BG_COLOR, font_color=THEME_TEXT_COLOR)
    
    # Настройка физики (чтобы узлы красиво отталкивались)
    net.barnes_hut(gravity=-2000, central_gravity=0.3, spring_length=200)

    # Добавляем узлы (Чаты)
    for chat_id, data in chats.items():
        # Размер узла зависит от логарифма кол-ва участников (чтобы большие не перекрывали всё)
        # Если participants_count нет в базе, берем дефолтное
        count = data['members_count'] or 10
        label = data['title']
        
        # Подсказка при наведении
        title_html = f"<b>{label}</b><br>ID: {chat_id}<br>Users saved: {count}"
        
        net.add_node(
            chat_id, 
            label=label, 
            title=title_html,
            value=count, # Размер кружка
            color="#0088cc" # Цвет Telegram
        )

    # Добавляем связи (Ребра)
    for edge in edges:
        chat_a = edge['chat_a']
        chat_b = edge['chat_b']
        weight = edge['weight']
        
        # Если чат был отфильтрован настройкой MIN_CHAT_SIZE, пропускаем связь
        if chat_a not in chats or chat_b not in chats:
            continue

        net.add_edge(
            chat_a, 
            chat_b, 
            value=weight, # Толщина линии
            title=f"Общих участников: {weight}",
            color="#555555"
        )

    return net

def main():
    conn = get_db_connection()
    chats, edges = fetch_data(conn)
    conn.close()

    if not edges:
        print("[!] Не найдено пересечений между чатами.")
        print("    Совет: Спарсите больше групп схожей тематики.")
        return

    net = build_graph(chats, edges)
    
    # Добавляем кнопки управления физикой
    net.show_buttons(filter_=['physics'])
    
    print(f"[…] Сохраняю в {OUTPUT_FILE}...")
    net.save_graph(OUTPUT_FILE)
    
    print(f"[✓] Готово! Открываю в браузере...")
    
    # Открываем файл, учитывая путь (для Linux/Windows)
    file_path = os.path.abspath(OUTPUT_FILE)
    webbrowser.open(f"file://{file_path}")

if __name__ == "__main__":
    main()