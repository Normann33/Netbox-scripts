#!/usr/bin/env python3
import argparse
import os
import sys
import pynetbox
import keyring
from dotenv import load_dotenv

load_dotenv()

# Импортируем наш парсер конфигов Cisco IOS
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from parse_ios import parse_ios_config


def find_vlan(nb, vid: int, site_id: int | None):
    """Ищет VLAN по номеру vid сначала в сайте устройства, затем среди глобальных VLAN."""
    if site_id:
        vlans = list(nb.ipam.vlans.filter(vid=vid, site_id=site_id))
        if vlans:
            return vlans[0]
    global_vlans = [v for v in nb.ipam.vlans.filter(vid=vid) if v.site is None]
    if global_vlans:
        return global_vlans[0]
    any_vlans = list(nb.ipam.vlans.filter(vid=vid))
    return any_vlans[0] if any_vlans else None


def sync_interface_ips(nb, device, iface, cfg_ips: list[str], dry_run: bool) -> bool:
    """Синхронизирует IP-адреса и исправляет маски (например, /32 -> /24) на интерфейсе."""
    changed = False
    nb_ip_objs = list(nb.ipam.ip_addresses.filter(interface_id=iface.id))

    nb_by_host = {}
    for ip_obj in nb_ip_objs:
        host_part, _, _ = ip_obj.address.partition("/")
        nb_by_host[host_part] = ip_obj

    for cidr in cfg_ips:
        host_part, _, _ = cidr.partition("/")

        if host_part in nb_by_host:
            ip_obj = nb_by_host[host_part]
            if ip_obj.address != cidr:
                print(f"[{device.name}] {iface.name} IP mask fix: {ip_obj.address} -> {cidr}")
                if not dry_run:
                    try:
                        ip_obj.update({"address": cidr})
                        changed = True
                    except pynetbox.RequestError as e:
                        print(f"  [ERROR] Не удалось обновить маску {ip_obj.address}: {e.error}")
        else:
            print(f"[{device.name}] {iface.name} IP attach: {cidr}")
            if not dry_run:
                try:
                    existing_list = list(nb.ipam.ip_addresses.filter(address=cidr, vrf_id="null"))
                    if not existing_list:
                        existing_list = list(nb.ipam.ip_addresses.filter(address=cidr))

                    if existing_list:
                        target_ip = next(iter(existing_list))
                        if target_ip.assigned_object_id and target_ip.assigned_object_id != iface.id:
                            print(f"  [INFO] Перепривязываем {cidr} со старого объекта ID={target_ip.assigned_object_id} на {iface.name}")
                        target_ip.update({
                            "assigned_object_type": "dcim.interface",
                            "assigned_object_id": iface.id,
                        })
                    else:
                        nb.ipam.ip_addresses.create({
                            "address": cidr,
                            "status": "active",
                            "assigned_object_type": "dcim.interface",
                            "assigned_object_id": iface.id,
                        })
                    changed = True
                except pynetbox.RequestError as e:
                    print(f"  [ERROR] Не удалось привязать IP {cidr}: {e.error}")

    return changed



def sync_device(nb, device, configs_dir: str, dry_run: bool, only_empty_desc: bool):
    cfg_path = os.path.join(configs_dir, device.name.lower())
    if not os.path.isfile(cfg_path):
        print(f"[SKIP] {device.name}: файл конфига {cfg_path} не найден.")
        return

    parsed_ifaces = parse_ios_config(cfg_path)
    if not parsed_ifaces:
        print(f"[WARN] {device.name}: не удалось распарсить интерфейсы.")
        return

    nb_interfaces = list(nb.dcim.interfaces.filter(device_id=device.id))
    site_id = device.site.id if device.site else None
    updated_count = 0

    for iface in nb_interfaces:
        key = iface.name.lower()
        if key not in parsed_ifaces:
            continue

        actual = parsed_ifaces[key]
        changes = {}

        # 1. Синхронизация Description
        nb_desc = (iface.description or "").strip()
        cfg_desc = (actual.get("description") or "").strip()
        if nb_desc != cfg_desc:
            if not only_empty_desc or nb_desc == "":
                changes["description"] = cfg_desc

        # 2. Синхронизация Admin State (enabled)
        cfg_enabled = bool(actual.get("enabled", True))
        if bool(iface.enabled) != cfg_enabled:
            changes["enabled"] = cfg_enabled

        # 3. Синхронизация Mode, Access VLAN, Trunk VLANs и Native VLAN
        cfg_mode = actual.get("mode")
        cfg_vlan_vid = actual.get("access_vlan")

        if cfg_mode == "access":
            current_mode = iface.mode.value if iface.mode else None
            if current_mode != "access":
                changes["mode"] = "access"
            if iface.tagged_vlans:
                changes["tagged_vlans"] = []

            if cfg_vlan_vid is not None:
                current_vid = iface.untagged_vlan.vid if iface.untagged_vlan else None
                if current_vid != cfg_vlan_vid:
                    vlan_obj = find_vlan(nb, cfg_vlan_vid, site_id)
                    if vlan_obj:
                        changes["untagged_vlan"] = vlan_obj.id
                    else:
                        print(f"  [WARN] {device.name} ({iface.name}): Access VLAN {cfg_vlan_vid} не найден в IPAM NetBox.")

        elif cfg_mode == "trunk":
            cfg_trunk_vlans = actual.get("trunk_vlans")
            cfg_native_vid = actual.get("native_vlan", 1)
            # Если на Cisco разрешены все VLAN или широкий диапазон (> 20 шт., например 1-1000) -> ставим tagged-all
            is_wide_trunk = (cfg_trunk_vlans is None) or (len(cfg_trunk_vlans) > 20)
            target_mode = "tagged-all" if is_wide_trunk else "tagged"

            current_mode = iface.mode.value if iface.mode else None
            if current_mode != target_mode:
                changes["mode"] = target_mode

            current_untagged = iface.untagged_vlan.vid if iface.untagged_vlan else None
            if cfg_native_vid == 1:
                # Если на Cisco дефолтный Native VLAN 1, а в NetBox висит другой Untagged VLAN — очищаем его (если VLAN 1 не заведен явно)
                if current_untagged is not None and current_untagged != 1:
                    vlan1_obj = find_vlan(nb, 1, site_id)
                    changes["untagged_vlan"] = vlan1_obj.id if vlan1_obj else None
            else:
                if current_untagged != cfg_native_vid:
                    native_obj = find_vlan(nb, cfg_native_vid, site_id)
                    if native_obj:
                        changes["untagged_vlan"] = native_obj.id
                    else:
                        print(f"  [WARN] {device.name} ({iface.name}): Native VLAN {cfg_native_vid} не найден в IPAM NetBox.")


            if target_mode == "tagged" and cfg_trunk_vlans is not None:
                current_tagged_vids = sorted([v.vid for v in (iface.tagged_vlans or [])])
                if current_tagged_vids != sorted(cfg_trunk_vlans):
                    tagged_ids = []
                    for vid in cfg_trunk_vlans:
                        v_obj = find_vlan(nb, vid, site_id)
                        if v_obj:
                            tagged_ids.append(v_obj.id)
                        else:
                            print(f"  [WARN] {device.name} ({iface.name}): Trunk VLAN {vid} не найден в IPAM NetBox.")
                    changes["tagged_vlans"] = tagged_ids
            elif target_mode == "tagged-all" and iface.tagged_vlans:
                changes["tagged_vlans"] = []


        # Применяем L1/L2 изменения к интерфейсу
        iface_updated = False
        if changes:
            print(f"[{device.name}] {iface.name}: {changes}")
            if not dry_run:
                try:
                    iface.update(changes)
                    iface_updated = True
                except pynetbox.RequestError as e:
                    print(f"  [ERROR] Не удалось обновить {iface.name}: {e.error}")

        # 4. Синхронизация L3 IP-адресов и исправление масок
        cfg_ips = actual.get("ip_addresses") or []
        ip_updated = sync_interface_ips(nb, device, iface, cfg_ips, dry_run=dry_run)

        if iface_updated or ip_updated:
            updated_count += 1

    mode_str = "DRY-RUN" if dry_run else "APPLIED"
    print(f"Итого по {device.name} [{mode_str}]: обновлено интерфейсов = {updated_count}\n")


def main():
    parser = argparse.ArgumentParser(description="Hydration интерфейсов и IP NetBox из конфигов Cisco IOS в Git")
    parser.add_argument("--device", help="Имя конкретного устройства для синхронизации")
    parser.add_argument("--tag", help="Фильтр по slug тега в NetBox")
    parser.add_argument("--pending-sync", action="store_true", help="Найти в NetBox все устройства со статусом SyncFromGit и синхронизировать пачкой")
    parser.add_argument("--all", action="store_true", help="Обработать все активные устройства Cisco")
    parser.add_argument("--apply", action="store_true", help="Применить изменения в NetBox")
    parser.add_argument("--only-empty-desc", action="store_true", help="Заполнять description только если в NetBox оно пустое")
    parser.add_argument("--configs-dir", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "configs"), help="Путь к папке configs")

    args = parser.parse_args()

    if not any([args.device, args.tag, args.pending_sync, args.all]):
        parser.error("Укажите фильтр: --device, --tag, --pending-sync или --all")

    nb_url = os.environ.get("NETBOX_URL", "").rstrip("/")
    nb_token = keyring.get_password("Netbox", "netbox")
    if not nb_url or not nb_token:
        print("[ERROR] Задайте переменные окружения NETBOX_URL и NETBOX_TOKEN.")
        sys.exit(1)

    nb = pynetbox.api(nb_url, token=nb_token)
    nb.http_session.verify = False

    filters = {"status": "active", "manufacturer": "cisco"}
    if args.device:
        filters["name"] = args.device
    if args.tag:
        filters["tag"] = args.tag
    if args.pending_sync:
        # Фильтр по Custom Field в API NetBox 4.x пишется через префикс cf_
        filters["cf_config_compliance"] = "SyncFromGit"

    devices = list(nb.dcim.devices.filter(**filters))
    if not devices:
        print("Устройств для синхронизации не найдено (очередь пуста).")
        sys.exit(0)

    dry_run = not args.apply
    device_names = [d.name for d in devices]
    print(f"Найдено устройств для синхронизации ({len(devices)}): {', '.join(device_names)}\n")

    for dev in devices:
        sync_device(nb, dev, args.configs_dir, dry_run=dry_run, only_empty_desc=args.only_empty_desc)

    # Сохраняем список обработанных хостов для передачи в --limit Ansible
    with open("/tmp/synced_devices.txt", "w", encoding="utf-8") as f:
        f.write(",".join(device_names))


if __name__ == "__main__":
    main()
