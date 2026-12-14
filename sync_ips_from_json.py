import os
import argparse
import json
import ipaddress
import pynetbox
import keyring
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
    LOG_FILE = "migration_ips_prod.log"
else:
    ENV_NAME = "TEST"
    NB_URL = os.environ.get("NETBOX_URL", "").rstrip("/")
    NB_TOKEN = keyring.get_password("Netbox", "netbox")
    LOG_FILE = "migration_ips_test.log"


nb = pynetbox.api(NB_URL, token=NB_TOKEN)
nb.http_session.verify = False


def get_mask_for_ip(ip_str, networks):
    """Находит самую специфичную маску подсети для IP из списка префиксов."""
    ip_obj = ipaddress.ip_address(ip_str)
    matched_nets = [net for net in networks if ip_obj in net]
    if matched_nets:
        best_net = max(matched_nets, key=lambda n: n.prefixlen)
        return best_net.prefixlen
    return 32


def merge_description(existing_desc, new_desc):
    """Безопасно объединяет описания без дублирования и потери данных."""
    existing_desc = (existing_desc or "").strip()
    new_desc = (new_desc or "").strip()

    if not new_desc:
        return existing_desc
    if not existing_desc:
        return new_desc[:200]
    if new_desc in existing_desc:
        return existing_desc

    merged = f"{existing_desc} | {new_desc}"
    return merged[:200]


def merge_comments(existing_comm, new_comm):
    """Дописывает новые комментарии в конец существующих с защитой от дублей."""
    existing_comm = (existing_comm or "").strip()
    new_comm = (new_comm or "").strip()

    if not new_comm:
        return existing_comm
    if not existing_comm:
        return new_comm
    if new_comm in existing_comm:
        return existing_comm

    return f"{existing_comm}\n\n--- Из RackTables ---\n{new_comm}"


def import_ipam(json_path="rat_ipam_export.json", dry_run=True):
    with open(json_path, "r", encoding="utf-8") as f:
        data = json.load(f)

    parsed_networks = []
    for p in data.get("prefixes", []):
        try:
            parsed_networks.append(ipaddress.ip_network(p["prefix"], strict=False))
        except ValueError:
            pass

    print(f"=== РЕЖИМ: {'ТЕСТОВЫЙ ПРОГОН (DRY-RUN)' if dry_run else 'БОЕВОЙ ИМПОРТ'} ===\n")

    # 1. ИМПОРТ И ОБНОВЛЕНИЕ ПРЕФИКСОВ
    print("--- 1. Обработка префиксов ---")
    for p in data.get("prefixes", []):
        prefix_str = p["prefix"]
        existing = nb.ipam.prefixes.get(prefix=prefix_str, vrf_id="null")

        rat_desc = p.get("description", "")
        rat_comm = p.get("comments", "")

        # Подготовка VLAN
        vlan_id_to_set = None
        if p.get("vlan_id"):
            vlans = list(nb.ipam.vlans.filter(vid=p["vlan_id"]))
            if len(vlans) == 1:
                vlan_id_to_set = vlans[0].id
            elif len(vlans) > 1:
                rat_comm = f"{rat_comm}\n[RackTables] VLAN ID: {p['vlan_id']} (Domain: {p.get('vlan_domain')})".strip()

        if existing:
            updates = {}
            new_desc = merge_description(existing.description, rat_desc)
            new_comm = merge_comments(existing.comments, rat_comm)

            if new_desc != (existing.description or ""):
                updates["description"] = new_desc
            if new_comm != (existing.comments or ""):
                updates["comments"] = new_comm
            if not existing.vlan and vlan_id_to_set:
                updates["vlan"] = vlan_id_to_set

            if updates:
                if dry_run:
                    print(f"[DRY-RUN UPDATE] Префикс {prefix_str}: будут обновлены поля {list(updates.keys())}")
                else:
                    try:
                        existing.update(updates)
                        print(f"[UPDATED] Префикс {prefix_str}: обновлены {list(updates.keys())}")
                    except Exception as e:
                        print(f"[ERROR] Ошибка обновления {prefix_str}: {e}")
            else:
                print(f"[SKIP] Префикс {prefix_str}: новых данных для дополнения нет")
            continue

        # Создание нового префикса
        payload = {
            "prefix": prefix_str,
            "status": "active",
            "description": rat_desc[:200],
            "comments": rat_comm
        }
        if vlan_id_to_set:
            payload["vlan"] = vlan_id_to_set

        if dry_run:
            print(f"[DRY-RUN CREATE] Префикс: {prefix_str} | {payload['description']}")
        else:
            try:
                created = nb.ipam.prefixes.create(payload)
                print(f"[CREATED] Префикс: {created.prefix}")
            except Exception as e:
                print(f"[ERROR] Ошибка создания {prefix_str}: {e}")

    # 2. ИМПОРТ И ОБНОВЛЕНИЕ IP-АДРЕСОВ
    print("\n--- 2. Обработка IP-адресов ---")
    for item in data.get("ip_addresses", []):
        raw_ip = item["address"]
        mask = get_mask_for_ip(raw_ip, parsed_networks)
        cidr_ip = f"{raw_ip}/{mask}"

        # Собираем комментарии и временную инфу о привязках для 2-го этапа
        comments_parts = []
        if item.get("comments"):
            comments_parts.append(item["comments"])

        allocations = item.get("allocations", [])
        if allocations:
            alloc_lines = ["Привязки из RackTables:"]
            for a in allocations:
                obj = a.get("object_name") or f"ID:{a.get('object_id')}"
                iface = a.get("interface") or "без интерфейса"
                atype = a.get("type") or ""
                alloc_lines.append(f"- {obj} ({iface}) [{atype}]")
            comments_parts.append("\n".join(alloc_lines))

        rat_comm = "\n\n".join(comments_parts)

        # Разделяем DNS и Description
        raw_name = item.get("dns_name_or_desc", "").strip()
        rat_dns = ""
        rat_desc = ""
        if raw_name and " " not in raw_name and "." in raw_name:
            rat_dns = raw_name[:255]
        else:
            rat_desc = raw_name

        # Проверяем наличие IP в NetBox
        existing_ips = list(nb.ipam.ip_addresses.filter(address=raw_ip))

        if existing_ips:
            existing = existing_ips[0]
            updates = {}

            new_desc = merge_description(existing.description, rat_desc)
            new_comm = merge_comments(existing.comments, rat_comm)

            if new_desc != (existing.description or ""):
                updates["description"] = new_desc
            if new_comm != (existing.comments or ""):
                updates["comments"] = new_comm
            if not existing.dns_name and rat_dns:
                updates["dns_name"] = rat_dns

            if updates:
                if dry_run:
                    print(f"[DRY-RUN UPDATE] IP {existing.address}: будут обновлены {list(updates.keys())}")
                else:
                    try:
                        existing.update(updates)
                        print(f"[UPDATED] IP {existing.address}: обновлены {list(updates.keys())}")
                    except Exception as e:
                        print(f"[ERROR] Ошибка обновления {existing.address}: {e}")
            else:
                print(f"[SKIP] IP {existing.address}: новых данных нет")
            continue

        # Создание нового IP
        status = "reserved" if item.get("reserved") else "active"
        role = "vip" if any(a.get("type") in ("shared", "virtual") for a in allocations) else None

        payload = {
            "address": cidr_ip,
            "status": status,
            "dns_name": rat_dns,
            "description": rat_desc[:200],
            "comments": rat_comm
        }
        if role:
            payload["role"] = role

        if dry_run:
            print(f"[DRY-RUN CREATE] IP: {cidr_ip} | Status: {status} | Desc: {rat_desc or rat_dns}")
        else:
            try:
                created = nb.ipam.ip_addresses.create(payload)
                print(f"[CREATED] IP: {created.address}")
            except Exception as e:
                print(f"[ERROR] Ошибка создания {cidr_ip}: {e}")


if __name__ == "__main__":
    # Сначала прогоняем в тестовом режиме
    import_ipam("rat_ipam_export.json", dry_run=False)
