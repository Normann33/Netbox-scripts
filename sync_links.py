import os
import re
import socket
import argparse
import keyring
import requests
import pynetbox
import yaml
from dotenv import load_dotenv

load_dotenv()

# --- НАСТРОЙКИ NETBOX ---
NETBOX_URL = os.getenv("NETBOX_URL")
NETBOX_TOKEN = keyring.get_password("Netbox", "netbox")

# --- НАСТРОЙКИ NETDISCO ---
NETDISCO_URL = os.getenv("NETDISCO_URL")
NETDISCO_USER = os.getenv("NETDISCO_USER")
NETDISCO_PASS = keyring.get_password("Netdisco", NETDISCO_USER)

# --- НАСТРОЙКИ ПАПОК ---
RAW_CONFIGS_DIR = "~/backbone/configs"
CONFIGS_DIR = os.path.expanduser(RAW_CONFIGS_DIR)
CONFIG_EXTENSION = ""

RAW_LIBRARY_DIR = "~/device-types/Cisco"
LIBRARY_DIR = os.path.expanduser(RAW_LIBRARY_DIR)
DNS_SUFFIX = os.getenv("DNS_SUFFIX", "").strip()

# Роли устройств, которые участвуют в построении топологии
TARGET_ROLES = ["switch", "router", "firewall"]


def get_netdisco_session():
    login_url = f"{NETDISCO_URL}/login"
    try:
        response = requests.post(
            login_url,
            auth=(NETDISCO_USER, NETDISCO_PASS),
            headers={"Accept": "application/json"},
            timeout=15
        )
        if response.status_code == 200:
            try:
                return response.json().get("api_key")
            except ValueError:
                return response.text.strip()
        print(f"❌ Ошибка авторизации в Netdisco: HTTP {response.status_code}")
        return None
    except requests.exceptions.RequestException as e:
        print(f"❌ Сетевая ошибка при подключении к Netdisco: {e}")
        return None


def resolve_dns(device_name):
    hostname = device_name
    if DNS_SUFFIX and not hostname.endswith(DNS_SUFFIX):
        suffix_clean = DNS_SUFFIX.lstrip(".")
        hostname = f"{device_name}.{suffix_clean}"

    try:
        return socket.gethostbyname(hostname)
    except socket.gaierror:
        if hostname != device_name:
            try:
                return socket.gethostbyname(device_name)
            except socket.gaierror:
                pass
        return None


def normalize_port_name(port_name):
    """
    Приводит имена портов из LLDP/CDP к стандартному виду NetBox.
    """
    if not port_name:
        return ""

    # Отсекаем упоминания VRF и лишние пробелы
    p_clean = re.split(r"\s+vrf\s+", port_name.strip(), flags=re.IGNORECASE)[0].strip()

    # Специфичные менеджмент-порты
    if re.match(r"^(mgmt|management)\s*0?$", p_clean, re.IGNORECASE):
        return "mgmt0"

    # Если передан голый индекс без букв (например, "1/10" от LLDP)
    if re.match(r"^\d+(?:/\d+)+$", p_clean):
        return p_clean

    match = re.search(r"^([A-Za-z-]+(?:\s*[A-Za-z-]+)*)\s*(\d+(?:/\d+)*)$", p_clean)
    if not match:
        return p_clean

    prefix = match.group(1).strip().lower().replace(" ", "")
    index = match.group(2).strip()

    mapping = {
        ("gigabitethernet", "gig", "gi", "g"): "GigabitEthernet",
        ("tengigabitethernet", "tengige", "ten", "te", "t"): "TenGigabitEthernet",
        ("twentyfivegige", "twentyfivegigabitethernet", "twe", "tf"): "TwentyFiveGigE",
        ("fortygigabitethernet", "fortygige", "fo", "fge"): "FortyGigabitEthernet",
        ("hundredgige", "hundredgigabitethernet", "hu", "hun"): "HundredGigE",
        ("fastethernet", "fast", "fa", "f"): "FastEthernet",
        ("ethernet", "eth", "et", "e"): "Ethernet",
        ("port-channel", "portchannel", "po"): "Port-channel",
        ("mgmt", "management"): "mgmt",
    }

    for aliases, canonical in mapping.items():
        if prefix in aliases:
            return f"{canonical}{index}"

    return f"{prefix}{index}"


def find_interface_in_cache(nb_dev_id, raw_port_name, interfaces_cache):
    """
    Ищет интерфейс в локальном кэше NetBox с учетом нормализации и фоллбэков.
    """
    dev_ifaces = interfaces_cache.get(nb_dev_id, {})
    if not dev_ifaces:
        return None

    norm_name = normalize_port_name(raw_port_name)

    # 1. Точное совпадение (без учета регистра)
    for name_lower, iface_obj in dev_ifaces.items():
        if name_lower == norm_name.lower():
            return iface_obj

    # 2. Если LLDP отдал только индекс (например "1/10") или не совпал префикс (Gi vs Eth)
    idx_match = re.search(r"(\d+(?:/\d+)+)$", norm_name)
    if idx_match:
        idx = idx_match.group(1)
        candidates = [
            iface for name_l, iface in dev_ifaces.items()
            if name_l.endswith(idx) and not name_l.startswith(("vlan", "port-channel", "loopback", "lo"))
        ]
        if len(candidates) == 1:
            return candidates[0]

    return None


def index_yaml_templates():
    """
    Индексирует папку с YAML-шаблонами один раз при старте.
    """
    templates_map = {}
    if not os.path.exists(LIBRARY_DIR):
        return templates_map

    for root, _, files in os.walk(LIBRARY_DIR):
        for file in files:
            if file.endswith((".yaml", ".yml")):
                file_path = os.path.join(root, file)
                try:
                    with open(file_path, "r", encoding="utf-8", errors="ignore") as f:
                        tpl_data = yaml.safe_load(f)
                        if not tpl_data:
                            continue
                        pn = str(tpl_data.get("part_number", "")).strip().lower()
                        model = str(tpl_data.get("model", "")).strip().lower()
                        if pn:
                            templates_map[pn] = (tpl_data, file_path)
                        if model:
                            templates_map[model] = (tpl_data, file_path)
                except Exception:
                    continue
    return templates_map


def get_interface_from_config(device_name, management_ip):
    file_path = os.path.join(CONFIGS_DIR, f"{device_name}{CONFIG_EXTENSION}")
    if not os.path.exists(file_path):
        return None
    try:
        with open(file_path, "r", encoding="utf-8", errors="ignore") as f:
            config_text = f.read()
        lines = config_text.splitlines()
        for idx, line in enumerate(lines):
            if management_ip in line and "ip address" in line.lower():
                for i in range(idx - 1, -1, -1):
                    if lines[i].strip().lower().startswith("interface"):
                        return lines[i].replace("interface", "").strip()
    except Exception:
        pass
    return None


def extract_part_number_from_config(device_name):
    file_path = os.path.join(CONFIGS_DIR, f"{device_name}{CONFIG_EXTENSION}")
    try:
        with open(file_path, "r", encoding="utf-8", errors="ignore") as f:
            content = f.read()
        match = re.search(r"PID:\s*([A-Za-z0-9-]+)", content, re.IGNORECASE)
        if match:
            return match.group(1).strip()
        match_alt = re.search(r"Part\s*Number\s*:\s*([A-Za-z0-9-]+)", content, re.IGNORECASE)
        if match_alt:
            return match_alt.group(1).strip()
    except Exception:
        pass
    return None


def create_device_on_the_fly(nb, device_name, switch_role, templates_map, devices_cache, interfaces_cache):
    print(f"   🛠️  [Авто-Создание] Обнаружен конфиг для '{device_name}'. Запуск создания...")

    management_ip = resolve_dns(device_name)
    if not management_ip:
        print(f"     ❌ Устройство {device_name} не резолвится в DNS. Отмена.")
        return None

    part_number = extract_part_number_from_config(device_name)
    if not part_number:
        print(f"     ❌ Не удалось извлечь PID/Партномер из конфига {device_name}.")
        return None

    tpl_entry = templates_map.get(part_number.lower())
    if not tpl_entry:
        print(f"     ❌ YAML-шаблон для партномера '{part_number}' не найден в библиотеке.")
        return None

    yaml_data, yaml_path = tpl_entry
    vendor_name = os.path.basename(os.path.dirname(yaml_path)).title()
    model_name = yaml_data.get("model")

    existing_type = nb.dcim.device_types.get(model=model_name)
    if not existing_type:
        try:
            slug_vendor = vendor_name.lower().replace(" ", "-").replace(".", "")
            manufacturer = nb.dcim.manufacturers.get(slug=slug_vendor) or nb.dcim.manufacturers.create(
                name=vendor_name, slug=slug_vendor
            )
            type_payload = {
                "manufacturer": manufacturer.id,
                "model": model_name,
                "slug": yaml_data.get("slug") or model_name.lower().replace(" ", "-").replace("/", "-"),
                "part_number": yaml_data.get("part_number", ""),
            }
            existing_type = nb.dcim.device_types.create(**type_payload)

            if yaml_data.get("interfaces"):
                for iface in yaml_data["interfaces"]:
                    nb.dcim.interface_templates.create(
                        device_type=existing_type.id,
                        name=iface.get("name"),
                        type=iface.get("type", "1000base-t"),
                    )
        except Exception as e:
            print(f"     ❌ Не удалось зарегистрировать тип устройства {model_name}: {e}")
            return None

    sites = list(nb.dcim.sites.all())
    default_site_id = sites[0].id if sites else None

    try:
        new_dev = nb.dcim.devices.create(
            name=device_name,
            device_type=existing_type.id,
            role=switch_role.id,
            site=default_site_id,
            status="active",
        )
        print(f"     ✅ Карточка '{device_name}' создана.")

        target_iface_name = get_interface_from_config(device_name, management_ip) or "mgmt0"
        target_interface = nb.dcim.interfaces.get(device_id=new_dev.id, name=target_iface_name)
        if not target_interface:
            iface_type = "virtual" if any(kw in target_iface_name.lower() for kw in ["vlan", "loopback", "lo"]) else "1000base-t"
            target_interface = nb.dcim.interfaces.create(device=new_dev.id, name=target_iface_name, type=iface_type)

        ip_object = nb.ipam.ip_addresses.get(address=management_ip) or nb.ipam.ip_addresses.create(
            address=f"{management_ip}/32",
            assigned_object_type="dcim.interface",
            assigned_object_id=target_interface.id,
        )
        if ip_object:
            ip_object.assigned_object_type = "dcim.interface"
            ip_object.assigned_object_id = target_interface.id
            ip_object.save()
            new_dev.primary_ip4 = ip_object.id
            new_dev.save()

        # Обновляем локальные кэши
        created_dev = nb.dcim.devices.get(id=new_dev.id)
        devices_cache[created_dev.name.lower()] = created_dev
        dev_ifaces = nb.dcim.interfaces.filter(device_id=created_dev.id)
        interfaces_cache[created_dev.id] = {i.name.lower(): i for i in dev_ifaces}

        print(f"     ✅ IP {management_ip} привязан к '{target_iface_name}'.")
        return created_dev
    except Exception as e:
        print(f"     ❌ Ошибка создания объекта в API: {e}")
        return None


def is_interface_termination(term):
    """
    Универсальная проверка терминации кабеля в pynetbox (поддерживает как dict, так и Record).
    """
    if isinstance(term, dict):
        return term.get("object_type") == "dcim.interface"
    # Для объектов pynetbox Record
    obj_type = getattr(term, "object_type", None)
    if obj_type == "dcim.interface":
        return True
    # Если object_type не задан явно, проверяем url объекта
    obj_url = getattr(term, "url", "")
    return "/api/dcim/interfaces/" in str(obj_url)


def clear_existing_links(nb):
    """
    Удаляет существующие кабели в NetBox (только те, что соединяют интерфейсы устройств).
    """
    print("⚠️  ВНИМАНИЕ: Вы запустили скрипт с флагом --clear-links.")
    confirm = input("Вы уверены, что хотите удалить ВСЕ существующие линки между устройствами в NetBox? (yes/no): ")
    if confirm.strip().lower() != "yes":
        print("Отмена операции очистки.")
        return False

    print("🧹 Загрузка списка кабелей из NetBox...")
    cables = list(nb.dcim.cables.all())
    deleted_count = 0

    for cable in cables:
        a_terms = cable.a_terminations or []
        b_terms = cable.b_terminations or []
        is_device_link = (
            any(is_interface_termination(t) for t in a_terms)
            and any(is_interface_termination(t) for t in b_terms)
        )
        if is_device_link:
            try:
                cable.delete()
                deleted_count += 1
            except Exception as e:
                print(f"  ❌ Не удалось удалить кабель ID {cable.id}: {e}")

    print(f"✅ Очистка завершена. Удалено кабелей: {deleted_count}.\n")
    return True


def clean_neighbor_hostname(raw_remote_id):
    """
    Очищает имя соседа из LLDP/CDP от доменных суффиксов, серийников в скобках и мусора.
    """
    if not raw_remote_id:
        return None

    name = raw_remote_id.strip()
    # Убираем серийный номер в скобках, который часто шлет Cisco CDP: switch1.domain.local(FOC12345)
    name = re.sub(r"\([^)]*\)", "", name).strip()
    # Берем короткое имя до первой точки (если это не IP-адрес)
    if not re.match(r"^\d+\.\d+\.\d+\.\d+$", name):
        name = name.split(".")[0].strip()

    # Отсекаем явный мусор или MAC-адреса вместо имени
    if len(name) < 3 or re.match(r"^([0-9a-fA-F]{2}[:-]){5}[0-9a-fA-F]{2}$", name):
        return None

    return name


def main():
    parser = argparse.ArgumentParser(description="Синхронизация топологии LLDP/CDP из Netdisco в NetBox")
    parser.add_argument("--clear-links", action="store_true", help="Очистить существующие линки перед построением")
    args = parser.parse_args()

    nb = pynetbox.api(NETBOX_URL, token=NETBOX_TOKEN)

    if args.clear_links:
        if not clear_existing_links(nb):
            return

    api_token = get_netdisco_session()
    if not api_token:
        return
    req_headers = {"Authorization": api_token, "Accept": "application/json"}

    print("⏳ Кэширование устройств, интерфейсов и YAML-шаблонов...")
    templates_map = index_yaml_templates()
    switch_role = nb.dcim.device_roles.get(slug="switch")

    all_devices = list(nb.dcim.devices.all())
    devices_cache = {d.name.strip().lower(): d for d in all_devices}

    # Загружаем все интерфейсы одним запросом и раскладываем по device_id
    all_interfaces = list(nb.dcim.interfaces.all())
    interfaces_cache = {}
    for iface in all_interfaces:
        if iface.device:
            interfaces_cache.setdefault(iface.device.id, {})[iface.name.lower()] = iface

    target_devices = [
        d for d in all_devices
        if d.status and d.status.value == "active"
        and d.role and d.role.slug in TARGET_ROLES
        and d.primary_ip4
    ]

    print(f"🔄 Активных сетевых устройств для опроса: {len(target_devices)}. Запуск прокладки линков...")
    processed_links = set()

    for nb_dev in target_devices:
        device_name = nb_dev.name.strip()
        management_ip = nb_dev.primary_ip4.address.split("/")[0]

        print(f"\n🔎 [Опрос портов LLDP/CDP] {device_name} ({management_ip})...")
        ports_url = f"{NETDISCO_URL}/api/v1/object/device/{management_ip}/ports"

        try:
            res = requests.get(ports_url, headers=req_headers, timeout=15)
            if res.status_code != 200:
                print(f"  ⚠️ Netdisco вернул статус {res.status_code} для {device_name}")
                continue

            ports_data = res.json()
            if isinstance(ports_data, dict):
                ports_list = ports_data.get("ports") or ports_data.get("data") or []
            else:
                ports_list = ports_data

            for port_info in ports_list:
                raw_local_port = port_info.get("port")
                raw_remote_id = port_info.get("remote_id") or port_info.get("remote_ip")
                raw_remote_port = port_info.get("remote_port")

                # Пропускаем порты без обнаруженных соседей
                if not raw_local_port or not raw_remote_id or not raw_remote_port:
                    continue

                local_port_norm = normalize_port_name(raw_local_port)
                remote_port_norm = normalize_port_name(raw_remote_port)

                # Пропускаем агрегированные каналы Port-Channel и VLAN
                if local_port_norm.lower().startswith(("port-channel", "po", "vlan")) or \
                   remote_port_norm.lower().startswith(("port-channel", "po", "vlan")):
                    continue

                remote_device_name = clean_neighbor_hostname(raw_remote_id)
                if not remote_device_name:
                    continue

                # Игнорируем петли на самого себя
                if remote_device_name.lower() == device_name.lower():
                    continue

                # 1. Поиск соседа в кэше NetBox (с учетом возможного префикса ag-)
                nb_neighbor_dev = devices_cache.get(remote_device_name.lower())
                if not nb_neighbor_dev:
                    alt_name = f"ag-{remote_device_name}"
                    nb_neighbor_dev = devices_cache.get(alt_name.lower())
                    if nb_neighbor_dev:
                        remote_device_name = nb_neighbor_dev.name

                # 2. Авто-создание устройства, если его нет в NetBox, но есть локальный конфиг
                if not nb_neighbor_dev:
                    if os.path.exists(os.path.join(CONFIGS_DIR, remote_device_name)):
                        nb_neighbor_dev = create_device_on_the_fly(
                            nb, remote_device_name, switch_role, templates_map, devices_cache, interfaces_cache
                        )
                    elif os.path.exists(os.path.join(CONFIGS_DIR, f"ag-{remote_device_name}")):
                        nb_neighbor_dev = create_device_on_the_fly(
                            nb, f"ag-{remote_device_name}", switch_role, templates_map, devices_cache, interfaces_cache
                        )
                        if nb_neighbor_dev:
                            remote_device_name = nb_neighbor_dev.name

                if not nb_neighbor_dev:
                    print(f"    skip: Сосед '{remote_device_name}' не найден в NetBox и нет конфига.")
                    continue

                # 3. Фильтруем нецелевые устройства
                if not nb_neighbor_dev.role or nb_neighbor_dev.role.slug not in TARGET_ROLES:
                    continue

                # 4. Поиск интерфейсов в кэше
                local_iface = find_interface_in_cache(nb_dev.id, raw_local_port, interfaces_cache)
                remote_iface = find_interface_in_cache(nb_neighbor_dev.id, raw_remote_port, interfaces_cache)

                if not local_iface:
                    print(f"    ❌ На локальном '{nb_dev.name}' не найден порт '{raw_local_port}' (norm: {local_port_norm})")
                    continue
                if not remote_iface:
                    print(f"    ❌ На удаленном '{nb_neighbor_dev.name}' не найден порт '{raw_remote_port}' (norm: {remote_port_norm})")
                    continue

                # 5. Корректная дедупликация двусторонних линков
                link_hash = tuple(sorted([
                    (nb_dev.id, local_iface.id),
                    (nb_neighbor_dev.id, remote_iface.id)
                ]))
                if link_hash in processed_links:
                    continue
                processed_links.add(link_hash)

                # 6. Проверка занятости портов кабелями
                if local_iface.cable or remote_iface.cable:
                    is_already_connected = False
                    if local_iface.link_peers:
                        peer_ids = (
                            [p.id for p in local_iface.link_peers]
                            if isinstance(local_iface.link_peers, list)
                            else [local_iface.link_peers.id]
                        )
                        if remote_iface.id in peer_ids:
                            is_already_connected = True

                    if is_already_connected:
                        print(f"    🔹 {nb_dev.name} [{local_iface.name}] <---> [{remote_iface.name}] {nb_neighbor_dev.name} уже соединены.")
                        continue
                    else:
                        print(f"    ⚠️  Конфликт: порт {local_iface.name} ({nb_dev.name}) или {remote_iface.name} ({nb_neighbor_dev.name}) занят другим кабелем.")
                        continue

                # 7. Создание кабеля
                print(f"    🔗 Прокладка кабеля: {nb_dev.name} [{local_iface.name}] <---> [{remote_iface.name}] {nb_neighbor_dev.name}...")
                try:
                    nb.dcim.cables.create(
                        a_terminations=[{"object_type": "dcim.interface", "object_id": local_iface.id}],
                        b_terminations=[{"object_type": "dcim.interface", "object_id": remote_iface.id}],
                        status="connected",
                    )
                    print("       ✅ Успешно создан!")
                except Exception as e:
                    print(f"       ❌ Ошибка API NetBox: {e}")

        except Exception as e:
            print(f"  ⚠️  Ошибка при опросе {nb_dev.name}: {e}")

    print("\n🎉 Построение сетевой топологии успешно завершено!")


if __name__ == "__main__":
    main()
