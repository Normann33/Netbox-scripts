import io
import os
import base64
import pynetbox
import requests
import keyring
from dotenv import load_dotenv

load_dotenv()

# ================= НАСТРОЙКИ =================
PREPROD_URL = os.environ.get("NETBOX_PREPROD_URL", "").rstrip("/")
PREPROD_TOKEN = keyring.get_password("Netbox", "nb-apimaster")

PROD_URL = os.environ.get("NETBOX_PROD_URL", "").rstrip("/")
PROD_TOKEN = keyring.get_password("Netbox", "nb-apimaster")

DRY_RUN = True  # Поставьте True для тестового прогона без реальной загрузки на прод
# =============================================

nb_pre = pynetbox.api(PREPROD_URL, token=PREPROD_TOKEN)
nb_prod = pynetbox.api(PROD_URL, token=PROD_TOKEN)

nb_pre.http_session.verify = "./cacert.crt"
nb_prod.http_session.verify = "./cacert.crt"

# Сессии для прямого скачивания файлов с препрода (с авторизацией по токену)
pre_session = requests.Session()
pre_session.headers.update({'Authorization': f'Token {PREPROD_TOKEN}'})
pre_session.verify = "./cacert.crt"

def build_prod_device_index(prod_devices):
    """Индексирует устройства прода для быстрого и точного поиска."""
    by_serial = {}
    by_asset = {}
    by_name = {}
    for d in prod_devices:
        if d.serial:
            by_serial[d.serial.strip()] = d
        if d.asset_tag:
            by_asset[d.asset_tag.strip()] = d
        if d.name:
            by_name[d.name.strip()] = d
    return by_serial, by_asset, by_name


def find_matching_prod_device(pre_dev, by_serial, by_asset, by_name):
    """Находит соответствующее устройство на проде."""
    if pre_dev.serial and pre_dev.serial.strip() in by_serial:
        return by_serial[pre_dev.serial.strip()]
    if pre_dev.asset_tag and pre_dev.asset_tag.strip() in by_asset:
        return by_asset[pre_dev.asset_tag.strip()]
    if pre_dev.name and pre_dev.name.strip() in by_name:
        return by_name[pre_dev.name.strip()]
    return None


def download_file_bytes(file_url: str) -> bytes:
    """Скачивает файл по URL с препрода (поддерживает относительные и абсолютные пути)."""
    if file_url.startswith('/'):
        file_url = PREPROD_URL.rstrip('/') + file_url
    resp = pre_session.get(file_url, timeout=30)
    resp.raise_for_status()
    return resp.content


def sync_attachments():
    print("Загрузка списков устройств с препрода и прода...")
    pre_devices = {d.id: d for d in nb_pre.dcim.devices.all()}
    prod_devices = list(nb_prod.dcim.devices.all())
    by_serial, by_asset, by_name = build_prod_device_index(prod_devices)

    # ---------------------------------------------------------
    # 1. СИНХРОНИЗАЦИЯ ИЗОБРАЖЕНИЙ (extras.image_attachments)
    # ---------------------------------------------------------
    print("\n--- Синхронизация изображений устройств ---")
    pre_images = list(nb_pre.extras.image_attachments.filter(object_type='dcim.device'))
    prod_images = list(nb_prod.extras.image_attachments.filter(object_type='dcim.device'))

    # Множество кортежей (prod_device_id, image_name) для проверки дубликатов
    existing_prod_images = {(img.object_id, img.name) for img in prod_images}

    for img in pre_images:
        pre_dev = pre_devices.get(img.object_id)
        if not pre_dev:
            print(f"[SKIP] Устройство ID {img.object_id} не найдено на препроде для фото '{img.name}'")
            continue

        prod_dev = find_matching_prod_device(pre_dev, by_serial, by_asset, by_name)
        if not prod_dev:
            print(f"[SKIP] Устройство '{pre_dev.name}' не найдено на проде для фото '{img.name}'")
            continue

        if (prod_dev.id, img.name) in existing_prod_images:
            print(f"[EXISTS] Фото '{img.name}' уже есть у '{prod_dev.name}', пропускаем.")
            continue

        print(f"[UPLOAD] Копируем фото '{img.name}' -> устройство '{prod_dev.name}'...")
        if not DRY_RUN:
            try:
                raw_bytes = download_file_bytes(img.image)
                file_obj = io.BytesIO(raw_bytes)
                # Берем оригинальное имя файла из URL или формируем из img.name
                filename = img.image.split('/')[-1] or f"{img.name}.jpg"
                file_obj.name = filename

                nb_prod.extras.image_attachments.create(
                    object_type='dcim.device',
                    object_id=prod_dev.id,
                    image=file_obj,
                    name=img.name,
                )
                existing_prod_images.add((prod_dev.id, img.name))
            except Exception as e:
                print(f"[ERROR] Ошибка загрузки фото '{img.name}' для '{prod_dev.name}': {e}")

    # ---------------------------------------------------------
    # 2. СИНХРОНИЗАЦИЯ ДОКУМЕНТОВ (netbox-documents)
    # ---------------------------------------------------------
    print("\n--- Синхронизация документов устройств (netbox-documents) ---")
    def is_device_doc(doc):
        """Проверяет, привязан ли документ к модели dcim.device."""
        ct = getattr(doc, 'content_type', None)
        if isinstance(ct, str):
            return ct == 'dcim.device'
        if isinstance(ct, dict):
            return ct.get('value') == 'dcim.device' or (ct.get('app_label') == 'dcim' and ct.get('model') == 'device')
        return False

    pre_docs = [d for d in nb_pre.plugins.documents.documents.all() if is_device_doc(d)]
    prod_docs = [d for d in nb_prod.plugins.documents.documents.all() if is_device_doc(d)]


    # Множество кортежей (prod_device_id, doc_name) для проверки дубликатов
    existing_prod_docs = {(doc.object_id, doc.name) for doc in prod_docs}

    for doc in pre_docs:
        pre_dev = pre_devices.get(doc.object_id)
        if not pre_dev:
            print(f"[SKIP] Устройство ID {doc.object_id} не найдено на препроде для документа '{doc.name}'")
            continue

        prod_dev = find_matching_prod_device(pre_dev, by_serial, by_asset, by_name)
        if not prod_dev:
            print(f"[SKIP] Устройство '{pre_dev.name}' не найдено на проде для документа '{doc.name}'")
            continue

        if (prod_dev.id, doc.name) in existing_prod_docs:
            print(f"[EXISTS] Документ '{doc.name}' уже есть у '{prod_dev.name}', пропускаем.")
            continue

        # Извлекаем строковое значение document_type (в API может вернуться словарем {'value': ..., 'label': ...})
        doc_type = doc.document_type['value'] if isinstance(doc.document_type, dict) else doc.document_type

        print(f"[UPLOAD] Копируем документ '{doc.name}' (тип: {doc_type}) -> устройство '{prod_dev.name}'...")
        if not DRY_RUN:
            try:
                raw_bytes = download_file_bytes(doc.document)
                b64_content = base64.b64encode(raw_bytes).decode('utf-8')

                nb_prod.plugins.documents.documents.create(
                    name=doc.name,
                    document_type=doc_type or 'other',
                    document=b64_content,
                    content_type='dcim.device',
                    object_id=prod_dev.id,
                )
                existing_prod_docs.add((prod_dev.id, doc.name))
            except Exception as e:
                print(f"[ERROR] Ошибка загрузки документа '{doc.name}' для '{prod_dev.name}': {e}")

    print("\nСинхронизация завершена!")


if __name__ == '__main__':
    sync_attachments()
