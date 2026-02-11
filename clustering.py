"""
Telegram User Clustering v1.0
Два режима:
1. Rule-based: По ключевым словам из конфига.
2. ML (K-Means): Автоматическое выявление тематик по Bio.
"""

import sqlite3
import configparser
import os
import re
import pandas as pd
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.cluster import KMeans
from collections import Counter

# ==================== КОНФИГУРАЦИЯ ====================

DB_FILE = "parser.db"
CONFIG_FILE = "config.ini"
OUTPUT_DIR = "output"

# ==================== ЛОГИКА ====================

def load_config():
    config = configparser.ConfigParser()
    config.read(CONFIG_FILE, encoding='utf-8')
    return config

def get_users_from_db():
    """Загружает пользователей с непустым Bio."""
    conn = sqlite3.connect(DB_FILE)
    query = "SELECT user_id, username, first_name, last_name, bio, score FROM users"
    df = pd.read_sql_query(query, conn)
    conn.close()
    
    # Заполняем пустоты
    df['bio'] = df['bio'].fillna('')
    df['username'] = df['username'].fillna('')
    
    # Объединяем имя и bio для анализа
    df['full_text'] = df['first_name'] + " " + df['last_name'] + " " + df['bio']
    df['full_text'] = df['full_text'].str.lower()
    
    print(f"[✓] Загружено пользователей: {len(df)}")
    return df

def cluster_rule_based(df, config):
    """Кластеризация по ключевым словам из конфига."""
    print("\n[1] Запуск Rule-based кластеризации...")
    
    rules = {}
    if 'clustering' in config:
        for key in config['clustering']:
            if key.startswith('cluster_'):
                # Пример: "💎 Crypto: btc, eth"
                val = config['clustering'][key]
                parts = val.split(':')
                if len(parts) == 2:
                    name = parts[0].strip()
                    keywords = [k.strip().lower() for k in parts[1].split(',')]
                    rules[name] = keywords

    if not rules:
        print("[!] Правила не найдены в config.ini. Добавьте секцию [clustering].")
        return

    # Функция определения кластера
    def get_cluster(text):
        for name, keywords in rules.items():
            if any(k in text for k in keywords):
                return name
        return "Other"

    df['cluster_rule'] = df['full_text'].apply(get_cluster)
    
    # Статистика
    print("\n📊 Результаты (по правилам):")
    print(df['cluster_rule'].value_counts())
    
    save_results(df, 'cluster_rule', 'rules')

def cluster_ml(df, config):
    """Автоматическая кластеризация через K-Means."""
    print("\n[2] Запуск ML кластеризации (AI)...")
    
    # Берем только тех, у кого есть хоть какой-то текст
    mask = df['full_text'].str.len() > 3
    df_ml = df[mask].copy()
    
    if len(df_ml) < 10:
        print("[!] Слишком мало данных для ML (нужно хотя бы 10 пользователей с Bio).")
        return

    # Векторизация (превращаем слова в цифры)
    # stop_words='english' уберет слова типа "the", "is", "a"
    vectorizer = TfidfVectorizer(stop_words='english', max_features=1000)
    X = vectorizer.fit_transform(df_ml['full_text'])
    
    # Кластеризация
    n_clusters = int(config['clustering'].get('ml_clusters_count', 5))
    kmeans = KMeans(n_clusters=n_clusters, random_state=42, n_init=10)
    df_ml['cluster_ml'] = kmeans.fit_predict(X)
    
    # Анализ ключевых слов для каждого кластера
    print(f"\n📊 Результаты (ML - {n_clusters} групп):")
    order_centroids = kmeans.cluster_centers_.argsort()[:, ::-1]
    terms = vectorizer.get_feature_names_out()
    
    cluster_names = {}
    
    for i in range(n_clusters):
        # Берем топ-5 слов, определяющих этот кластер
        top_terms = [terms[ind] for ind in order_centroids[i, :5]]
        cluster_name = f"Group {i} ({', '.join(top_terms)})"
        cluster_names[i] = cluster_name
        
        count = len(df_ml[df_ml['cluster_ml'] == i])
        print(f"  📂 {cluster_name}: {count} чел.")
    
    # Заменяем цифры на понятные названия
    df_ml['cluster_ml_name'] = df_ml['cluster_ml'].map(cluster_names)
    
    save_results(df_ml, 'cluster_ml_name', 'ml')

def save_results(df, col_name, suffix):
    """Сохраняет результаты в CSV по папкам."""
    base_dir = os.path.join(OUTPUT_DIR, f"clustering_{suffix}")
    os.makedirs(base_dir, exist_ok=True)
    
    print(f"\n💾 Сохранение файлов в {base_dir}/ ...")
    
    grouped = df.groupby(col_name)
    for name, group in grouped:
        # Очищаем имя файла от спецсимволов
        safe_name = re.sub(r'[^\w\s-]', '', name).strip().replace(' ', '_')
        filename = f"{safe_name}.csv"
        
        # Сохраняем только нужные колонки
        out_df = group[['user_id', 'username', 'first_name', 'last_name', 'bio', 'score']]
        out_df.to_csv(os.path.join(base_dir, filename), index=False, sep=';', encoding='utf-8-sig')
        
    print("[✓] Экспорт завершен.")

def main():
    config = load_config()
    
    if not os.path.exists(DB_FILE):
        print("[!] База данных не найдена.")
        return

    df = get_users_from_db()
    
    print("\nВыберите режим:")
    print("1. Rule-based (по ключевым словам из конфига)")
    print("2. ML (автоматический поиск тем)")
    print("3. Оба режима")
    
    mode = input("Ввод: ").strip()
    
    if mode in ['1', '3']:
        cluster_rule_based(df, config)
    
    if mode in ['2', '3']:
        cluster_ml(df, config)

if __name__ == "__main__":
    main()