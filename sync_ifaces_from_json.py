import os
import argparse
import ipaddress
import json
import keyring
import pynetbox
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
    LOG_FILE = "migration_ifaces_prod.log"
else:
    ENV_NAME = "TEST"
    NB_URL = os.environ.get("NETBOX_URL", "").rstrip("/")
    NB_TOKEN = keyring.get_password("Netbox", "netbox")
    LOG_FILE = "migration_ifaces_test.log"

# Целевая роль в NetBox (проверка без учета регистра)
TARGET_ROLE = ("server",)

nb = pynetbox.api(NB_URL, token=NB_TOKEN)
# nb.http_session.verify = False
nb.http_session.verify = "./cacert.crt"


def load_netbox_prefixes():
    """Загружает все префиксы из NetBox для точного определения маски новых IP."""
    networks = []
    for p in nb.ipam.prefixes.all():
        try:
            networks.append(ipaddress.ip_network(p.prefix, strict=False))
        except ValueError:
            pass
    return networks


def get_mask_for_ip(ip_str, networks):
    """Находит самую специфичную маску подсети для IP по префиксам NetBox."""
    ip_obj = ipaddress.ip_address(ip_str)
    matched_nets = [net for net in networks if ip_obj in net]
    if matched_nets:
        best_net = max(matched_nets, key=lambda n: n.prefixlen)
        return best_net.prefixlen
    return 32


def map_port_type(rat_type, iface_name):
    """Сопоставляет тип порта RackTables с типом интерфейса NetBox."""
    rt = (rat_type or "").lower()
    iname = (iface_name or "").lower()

    if "bond" in iname or "lag" in iname or "po" in iname or "port-channel" in iname:
        return "lag"
    if "." in iname or "vlan" in iname or "lo" == iname or "virtual" in rt:
        return "virtual"
    if "10gbase-sr" in rt or "sfp+" in rt:
        return "10gbase-x-sfpp"
    if "10gbase-t" in rt:
        return "10gbase-t"
    if "25g" in rt or "sfp28" in rt:
        return "25gbase-x-sfp28"
    if "40g" in rt or "qsfp+" in rt:
        return "40gbase-x-qsfpp"
    if "100g" in rt or "qsfp28" in rt:
        return "100gbase-x-qsfp28"
    if "1000base-sx" in rt or "1000base-lx" in rt or "sfp" in rt:
        return "1000base-x-sfp"
    if "100base" in rt:
        return "100base-tx"
    return "1000base-t"


def is_server_role(nb_obj, is_vm=False):
    """Проверяет, входит ли роль объекта в список TARGET_ROLE."""
    role = getattr(nb_obj, "role", None)
    if not role:
        return is_vm
    return role.name.strip().lower() in TARGET_ROLE or role.slug.strip().lower() in TARGET_ROLE


def find_netbox_server(obj_name, asset_tag):
    """Ищет Device или VirtualMachine в NetBox с проверкой роли."""
    if asset_tag:
        devs = list(nb.dcim.devices.filter(asset_tag=asset_tag))
        if len(devs) == 1:
            if is_server_role(devs[0]):
                return devs[0], "device", None
            return None, None, f"роль '{devs[0].role.name}' (не Server)"

    devs = list(nb.dcim.devices.filter(name__ie=obj_name))
    if len(devs) == 1:
        if is_server_role(devs[0]):
            return devs[0], "device", None
        return None, None, f"роль '{devs[0].role.name}' (не Server)"

    vms = list(nb.virtualization.virtual_machines.filter(name__ie=obj_name))
    if len(vms) == 1:
        if is_server_role(vms[0], is_vm=True):
            return vms[0], "vm", None
        return None, None, f"роль VM '{vms[0].role.name}' (не Server)"

    return None, None, "не найден в NetBox"


def import_interfaces_and_ips(json_path="rat_interfaces_export.json", dry_run=True):
    with open(json_path, "r", encoding="utf-8") as f:
        objects = json.load(f)

    print("Загрузка префиксов из NetBox для расчета масок...")
    nb_networks = load_netbox_prefixes()
    print(f"Загружено префиксов: {len(nb_networks)}\n")

    print(f"=== РЕЖИМ: {'ТЕСТОВЫЙ ПРОГОН (DRY-RUN)' if dry_run else 'БОЕВОЙ ИМПОРТ'} ===\n")

    skipped_by_role = []
    not_found_hosts = []

    for obj in objects:
        obj_name = obj["object_name"]
        asset_tag = obj.get("asset_tag", "")
        interfaces = obj.get("interfaces", [])

        if not interfaces:
            continue

        nb_host, host_kind, skip_reason = find_netbox_server(obj_name, asset_tag)
        if not nb_host:
            if skip_reason == "не найден в NetBox":
                not_found_hosts.append(f"{obj_name} (asset: {asset_tag})")
            else:
                skipped_by_role.append(f"{obj_name}: {skip_reason}")
            continue

        print(f"--- Сервер: {nb_host.name} [{host_kind.upper()}] ---")

        if host_kind == "device":
            iface_endpoint = nb.dcim.interfaces
            host_filter = {"device_id": nb_host.id}
            assigned_obj_type = "dcim.interface"
        else:
            iface_endpoint = nb.virtualization.interfaces
            host_filter = {"virtual_machine_id": nb_host.id}
            assigned_obj_type = "virtualization.vminterface"

        for iface in interfaces:
            iname = iface["name"]
            existing_iface = iface_endpoint.get(name=iname, **host_filter)

            if existing_iface:
                target_iface = existing_iface
                print(f"  [EXISTS] Интерфейс {iname} уже существует (ID: {target_iface.id})")
            else:
                payload = {
                    "name": iname,
                    "description": iface.get("description", "")[:200]
                }
                if host_kind == "device":
                    payload["device"] = nb_host.id
                    payload["type"] = map_port_type(iface.get("rat_type"), iname)
                    if iface.get("label"):
                        payload["label"] = iface["label"][:64]
                else:
                    payload["virtual_machine"] = nb_host.id

                if dry_run:
                    print(f"  [DRY-RUN CREATE] Интерфейс: {iname} (MAC: {iface.get('mac_address')})")
                    target_iface = None
                else:
                    try:
                        target_iface = iface_endpoint.create(payload)
                        print(f"  [CREATED] Интерфейс: {iname}")
                    except Exception as e:
                        print(f"  [ERROR] Не удалось создать интерфейс {iname}: {e}")
                        continue

            # Привязка MAC-адреса (для NetBox 4.7+)
            mac_str = iface.get("mac_address")
            if mac_str and target_iface and not dry_run:
                try:
                    if not target_iface.primary_mac_address:
                        mac_obj = nb.dcim.mac_addresses.create({
                            "mac_address": mac_str,
                            "assigned_object_type": assigned_obj_type,
                            "assigned_object_id": target_iface.id
                        })
                        target_iface.update({"primary_mac_address": mac_obj.id})
                        print(f"    [MAC] Привязан {mac_str} к {iname}")
                except Exception as e:
                    print(f"    [WARN] Не удалось привязать MAC {mac_str}: {e}")

            # Привязка (или создание + привязка) IP-адресов к интерфейсу
            for ip_info in iface.get("ips", []):
                raw_ip = ip_info["ip"]
                alloc_type = ip_info.get("alloc_type", "")
                nb_ips = list(nb.ipam.ip_addresses.filter(address=raw_ip))

                # Если IP-адреса еще нет в NetBox — создаем его и сразу привязываем
                if not nb_ips:
                    mask = get_mask_for_ip(raw_ip, nb_networks)
                    cidr_ip = f"{raw_ip}/{mask}"
                    role = "vip" if alloc_type in ("shared", "virtual") else None

                    if dry_run:
                        print(f"    [DRY-RUN CREATE & BIND] Новый IP {cidr_ip} -> {nb_host.name}:{iname}")
                        continue

                    if not target_iface:
                        continue

                    ip_payload = {
                        "address": cidr_ip,
                        "status": "active",
                        "assigned_object_type": assigned_obj_type,
                        "assigned_object_id": target_iface.id,
                        "comments": f"Создан из привязки RackTables: {nb_host.name} ({iname}) [{alloc_type}]"
                    }
                    if role:
                        ip_payload["role"] = role

                    try:
                        created_ip = nb.ipam.ip_addresses.create(ip_payload)
                        print(f"    [CREATED & BOUND] Новый IP {created_ip.address} -> {iname}")
                    except Exception as e:
                        print(f"    [ERROR] Не удалось создать IP {cidr_ip}: {e}")
                    continue

                # Если IP уже есть в NetBox — привязываем к интерфейсу
                nb_ip = nb_ips[0]

                if nb_ip.assigned_object_id:
                    if target_iface and nb_ip.assigned_object_id == target_iface.id:
                        print(f"    [SKIP IP] {nb_ip.address} уже привязан к {iname}")
                    else:
                        print(f"    [CONFLICT] IP {nb_ip.address} уже занят другим объектом (ID: {nb_ip.assigned_object_id}), пропускаем!")
                    continue

                if dry_run:
                    print(f"    [DRY-RUN BIND] Существующий IP {nb_ip.address} -> {nb_host.name}:{iname}")
                else:
                    if not target_iface:
                        continue
                    try:
                        nb_ip.update({
                            "assigned_object_type": assigned_obj_type,
                            "assigned_object_id": target_iface.id
                        })
                        print(f"    [BOUND] Существующий IP {nb_ip.address} привязан к {iname}")
                    except Exception as e:
                        print(f"    [ERROR] Ошибка привязки IP {nb_ip.address}: {e}")

    if skipped_by_role:
        print(f"\n=== Пропущено из-за другой роли ({len(skipped_by_role)} шт.) ===")
        for s in skipped_by_role:
            print(f" - {s}")

    if not_found_hosts:
        print(f"\n=== Не найдено в NetBox ({len(not_found_hosts)} шт.) ===")
        for h in not_found_hosts:
            print(f" - {h}")


if __name__ == "__main__":
    import_interfaces_and_ips("rat_interfaces_export.json", dry_run=True)

