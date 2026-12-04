import base64
import re
import os
import json
import socket
import requests
import time
import subprocess
from concurrent.futures import ThreadPoolExecutor, as_completed

# === НАСТРОЙКИ ===
SOURCE_URL = os.environ.get("SOURCE_URL")
if not SOURCE_URL:
    raise ValueError("Не задана переменная окружения SOURCE_URL")

# Страны для поиска
FILTER_WORDS = [
    "poland", "germany", "finland", "sweden", "lithuania", 
    "norway", "estonia", "belarus", "kazakhstan", "uzbekistan", 
    "israel", "azerbaijan", "ukraine", "russia"
]

# Специальные сервера Telegram
TELEGRAM_SERVERS = ["Доступ к Telegram-1", "Доступ к Telegram-2"]

OUTPUT_FILE = "filtered.txt"
HEADERS = {"User-Agent": "HAPP/1.0"}
TIMEOUT = 3
MAX_WORKERS = 15

# Приоритетные страны (Hys2 из них идет на самый верх)
TIER1_COUNTRIES = ["PL", "FI", "DE", "SE", "LT", "NO", "EE"]
# Страны, которые всегда отправляются в самый низ
TIER3_COUNTRIES = ["BY", "KZ", "UZ", "IL", "AZ", "UA"]

# Словарь стран
COUNTRY_MAP = {
    "poland": ("PL", "🇵🇱"), "germany": ("DE", "🇩🇪"), "finland": ("FI", "🇫🇮"),
    "sweden": ("SE", "🇸🇪"), "lithuania": ("LT", "🇱🇹"), "norway": ("NO", "🇳🇴"),
    "estonia": ("EE", "🇪🇪"), "belarus": ("BY", "🇧🇾"), "kazakhstan": ("KZ", "🇰🇿"),
    "uzbekistan": ("UZ", "🇺🇿"), "israel": ("IL", "🇮🇱"), "azerbaijan": ("AZ", "🇦🇿"),
    "ukraine": ("UA", "🇺🇦"), "russia": ("RU", "🇷🇺"), "usa": ("US", "🇺🇸"),
}
# =================

def fetch_raw_sub(url: str) -> str:
    print("  Скачивание подписки...")
    resp = requests.get(url, headers=HEADERS, timeout=30)
    resp.raise_for_status()
    return resp.text.strip()

def get_protocol_and_transport(item):
    try:
        for ob in item.get("outbounds", []):
            proto = ob.get("protocol", "").lower()
            stream = ob.get("streamSettings", {})
            network = stream.get("network", "tcp").lower()
            
            if proto == "vless":
                if network == "ws": return "WebSocket"
                if network == "grpc": return "gRPC"
                if network == "xhttp": return "xhttp"
                if network == "tcp": return "TCP"
                return network.upper()
            if proto == "vmess": return "VMESS"
            if proto == "trojan": return "TROJAN"
            if proto == "shadowsocks": return "SS"
            if proto in ["hysteria", "hysteria2"]: return "Hys2"
    except Exception:
        pass
    return "VPN"

def get_host_port(item):
    try:
        for ob in item.get("outbounds", []):
            settings = ob.get("settings", {})
            if "vnext" in settings and settings["vnext"]:
                return settings["vnext"][0].get("address"), settings["vnext"][0].get("port")
            if "servers" in settings and settings["servers"]:
                return settings["servers"][0].get("address"), settings["servers"][0].get("port")
            if "address" in settings:
                return settings.get("address"), settings.get("port", 443)
    except Exception:
        pass
    return None, None

def check_ping(host, port):
    if not host:
        return None
    try:
        ip = socket.gethostbyname(host)
    except Exception:
        ip = host

    try:
        res = subprocess.run(["ping", "-c", "1", "-W", str(TIMEOUT), ip], capture_output=True, text=True)
        if res.returncode == 0:
            match = re.search(r"time=([\d.]+)", res.stdout)
            if match:
                return int(float(match.group(1)))
    except Exception:
        pass

    if port:
        try:
            start = time.time()
            with socket.create_connection((ip, int(port)), timeout=TIMEOUT):
                return int((time.time() - start) * 1000)
        except Exception:
            return None
    return None

def clean_telegram_tunnel(item):
    """Убирает маршрутизацию только для ТГ и направляет весь трафик через прокси."""
    # Ищем тег нашего прокси-аутбаунда
    proxy_tag = "proxy"
    for ob in item.get("outbounds", []):
        if ob.get("protocol") in ["vless", "vmess", "trojan", "shadowsocks", "hysteria", "hysteria2"]:
            proxy_tag = ob.get("tag", "proxy")
            break
            
    # Если есть блок routing, очищаем его от правил Telegram
    if "routing" in item and "rules" in item["routing"]:
        new_rules = []
        for rule in item["routing"]["rules"]:
            rule_str = json.dumps(rule).lower()
            # Пропускаем правила, где есть слово telegram
            if "telegram" in rule_str:
                continue
            new_rules.append(rule)
        
        # Добавляем правило, которое пускает ВЕСЬ трафик через прокси
        new_rules.append({
            "type": "field",
            "network": "tcp,udp",
            "outboundTag": proxy_tag
        })
        item["routing"]["rules"] = new_rules
    else:
        # Если routing не было, создаем его для полного туннеля
        item["routing"] = {
            "domainStrategy": "AsIs",
            "rules": [{"type": "field", "network": "tcp,udp", "outboundTag": proxy_tag}]
        }
    return item

def main():
    print("[1/4] Загрузка подписки...")
    try:
        raw = fetch_raw_sub(SOURCE_URL)
    except Exception as e:
        print(f"  Ошибка при скачивании: {e}")
        return

    print(f"[2/4] Поиск серверов...")
    matched_items = []
    
    if raw.startswith("[") and raw.endswith("]"):
        try:
            data = json.loads(raw)
            for item in data:
                remarks = item.get("remarks", "")
                
                # 1. Проверяем на Telegram сервера
                is_telegram = False
                for tg_name in TELEGRAM_SERVERS:
                    if tg_name.lower() in remarks.lower():
                        item["_is_telegram"] = True
                        matched_items.append(item)
                        is_telegram = True
                        print(f"  [DEBUG] Найден TG сервер: {remarks}")
                        break
                
                if is_telegram:
                    continue # Если это ТГ сервер, переходим к следующему

                # 2. Проверяем на обычные страны
                for word in FILTER_WORDS:
                    if word.lower() in remarks.lower():
                        item["_matched_word"] = word
                        matched_items.append(item)
                        break 
        except json.JSONDecodeError as e:
            print(f"  [DEBUG] Ошибка парсинга JSON: {e}")

    print(f"  Найдено серверов: {len(matched_items)}")
    if not matched_items:
        with open(OUTPUT_FILE, "w", encoding="utf-8") as f:
            f.write("")
        return

    print(f"[3/4] Проверка пинга (ICMP/TCP)...")
    alive_items = []
    
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
        future_to_item = {}
        for idx, item in enumerate(matched_items):
            host, port = get_host_port(item)
            future = executor.submit(check_ping, host, port)
            future_to_item[future] = item
            
        for future in as_completed(future_to_item):
            item = future_to_item[future]
            remarks = item.get("remarks", "Unknown")
            ping = future.result()
            
            if ping is not None:
                print(f"  ✅ РАБОТАЕТ (пинг: {ping} ms): {remarks}")
                alive_items.append((ping, item))
            else:
                print(f"  ❌ НЕ РАБОТАЕТ: {remarks}")

    print(f"[4/4] Сортировка и сохранение...")
    
    processed_items = []
    for ping, item in alive_items:
        is_telegram = item.pop("_is_telegram", False)
        
        if is_telegram:
            # Изменяем туннель на полный
            item = clean_telegram_tunnel(item)
            
            code = "EU"
            flag = "🇪🇺"
            transport = "Free Server Random"
            priority = 1 # Высокий приоритет
            # Формируем красивое имя
            base_name = f"{flag} {code} {transport}"
            
        else:
            matched_word = item.pop("_matched_word", "poland")
            code, flag = COUNTRY_MAP.get(matched_word.lower(), ("XX", "🏴‍☠️"))
            transport = get_protocol_and_transport(item)
            
            # === ЛОГИКА ПРИОРИТЕТОВ ДЛЯ ОБЫЧНЫХ ===
            if code in TIER3_COUNTRIES:
                priority = 4
            elif transport == "Hys2":
                if code in TIER1_COUNTRIES:
                    priority = 1
                else:
                    priority = 2
            else:
                priority = 3
                
            base_name = f"{flag} {code} {transport}"

        processed_items.append({
            "ping": ping, "item": item, "code": code, 
            "flag": flag, "transport": transport, "priority": priority,
            "base_name": base_name
        })

    # Сортировка: сначала по Приоритету, затем по Пингу
    processed_items.sort(key=lambda x: (x["priority"], x["ping"]))
    
    name_counts = {}
    alive_json = []

    print("\n--- ИТОГОВЫЙ СПИСОК В HAPP ---")
    for i, data in enumerate(processed_items):
        base_name = data["base_name"]
        
        if base_name not in name_counts:
            name_counts[base_name] = 1
        else:
            name_counts[base_name] += 1
            
        if name_counts[base_name] > 1:
            new_remarks = f"{base_name} #{name_counts[base_name]}"
        else:
            new_remarks = base_name
            
        data["item"]["remarks"] = new_remarks
        alive_json.append(data["item"])
        
        print(f"  [{data['priority']}] {i+1}. {new_remarks:<25} | {data['ping']} ms")

    if alive_json:
        with open(OUTPUT_FILE, "w", encoding="utf-8") as f:
            json.dump(alive_json, f, ensure_ascii=False, indent=2)
        print(f"\n  Сохранено рабочих серверов: {len(alive_json)}")
    else:
        print("\n  Все серверы оказались нерабочими. Создаю пустой файл.")
        with open(OUTPUT_FILE, "w", encoding="utf-8") as f:
            f.write("")

if __name__ == "__main__":
    main()
