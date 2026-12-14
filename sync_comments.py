import argparse
import csv
import logging
import os
import sys
import keyring
import pynetbox
import requests
import urllib3
from dotenv import load_dotenv

load_dotenv()

def parse_args():
    parser = argparse.ArgumentParser(description="Миграция комментариев из RackTables в NetBox")
    parser.add_argument(
        "--prod",
        action="store_true",
        help="Запустить миграцию на боевой (Production) сервер NetBox"
    )
    return parser.parse_args()

args = parse_args()

# Выбор окружения в зависимости от флага --prod
if args.prod:
    ENV_NAME = "PROD"
    NB_URL = os.environ.get("NETBOX_PROD_URL", "").rstrip("/")
    NB_TOKEN = keyring.get_password("Netbox", "nb-apimaster")
    LOG_FILE = "migration_comments_prod.log"
else:
    ENV_NAME = "TEST"
    NB_URL = os.environ.get("NETBOX_URL", "").rstrip("/")
    NB_TOKEN = keyring.get_password("Netbox", "netbox")
    LOG_FILE = "migration_comments_test.log"

TSV_FILE = "comments.tsv"

# Настройка логирования
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.FileHandler(LOG_FILE, encoding="utf-8"),
        logging.StreamHandler()
    ]
)

# Проверка, что URL и токен успешно загрузились
if not NB_URL or not NB_TOKEN:
    logging.error(f"[{ENV_NAME}] Не удалось получить URL или токен из .env / keyring. Проверьте настройки.")
    sys.exit(1)

logging.info(f"=== Запуск миграции в окружении {ENV_NAME} ({NB_URL}) ===")

# --- ВРЕМЕННО: отключаем проверку SSL ---
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
_insecure_session = requests.Session()
_insecure_session.verify = False
# ----------------------------------------

nb = pynetbox.api(NB_URL, token=NB_TOKEN)
nb.http_session = _insecure_session   # <-- подменяем сессию

def find_device(asset_tag, serial, name):
    """Каскадный поиск устройства в NetBox."""
    if asset_tag:
        devices = list(nb.dcim.devices.filter(asset_tag=asset_tag))
        if len(devices) == 1:
            return devices[0], f"asset_tag={asset_tag}"
        elif len(devices) > 1:
            logging.warning(f"Найдено несколько устройств с asset_tag='{asset_tag}'. Пробуем искать дальше.")

    if serial:
        devices = list(nb.dcim.devices.filter(serial=serial))
        if len(devices) == 1:
            return devices[0], f"serial={serial}"
        elif len(devices) > 1:
            logging.warning(f"Найдено несколько устройств с serial='{serial}'. Пробуем искать дальше.")

    if name:
        devices = list(nb.dcim.devices.filter(name=name))
        if len(devices) == 1:
            return devices[0], f"name={name}"
        elif len(devices) > 1:
            logging.warning(f"Найдено несколько устройств с name='{name}'. Неоднозначное совпадение.")

    return None, None

def format_as_code_block(text):
    """Оборачивает текст в блок кода Markdown, экранируя внутренние тройные кавычки."""
    safe_text = text.replace("```", "'''")
    return f"```text\n{safe_text}\n```"

def main():
    with open(TSV_FILE, encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f, delimiter="\t", quoting=csv.QUOTE_NONE)
        
        for row in reader:
            if None in row or row.get("comment") is None:
                logging.error(f"[PARSE ERROR] Сбита структура строки TSV: {row}")
                continue

            rat_id = (row.get("rat_id") or "").strip()
            name = "" if row.get("name") in (None, "NULL") else row["name"].strip()
            asset_tag = "" if row.get("asset_tag") in (None, "NULL") else row["asset_tag"].strip()
            serial = "" if row.get("serial") in (None, "NULL") else row["serial"].strip()
            
            raw_comment = row.get("comment") or ""
            if raw_comment in ("", "NULL"):
                continue

            # Восстанавливаем переносы и табуляции из mysql --batch
            clean_comment = (
                raw_comment
                .replace("\\r\\n", "\n")
                .replace("\\n", "\n")
                .replace("\\r", "\n")
                .replace("\\t", "\t")
                .strip()
            )

            # Оборачиваем в блок кода для сохранения форматирования в NetBox
            formatted_comment = format_as_code_block(clean_comment)

            device, match_reason = find_device(asset_tag, serial, name)

            if device:
                try:
                    device.comments = formatted_comment
                    device.save()
                    logging.info(f"[OK] RAT_ID={rat_id} -> NetBox ID={device.id} ({device.name}) | Найдено по: {match_reason}")
                except Exception as e:
                    logging.error(f"[ERROR] Ошибка сохранения для RAT_ID={rat_id} (NetBox ID={device.id}): {e}")
            else:
                logging.warning(
                    f"[NOT FOUND] Устройство не найдено в NetBox. "
                    f"RAT_ID={rat_id}, Name='{name}', Asset='{asset_tag}', Serial='{serial}'"
                )

if __name__ == "__main__":
    main()
