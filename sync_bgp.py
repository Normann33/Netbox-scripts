import re
import os
import ipaddress
import pynetbox
import keyring
from dotenv import load_dotenv

load_dotenv()

# --- НАСТРОЙКИ ---
NETBOX_URL = os.environ.get("NETBOX_URL", "").rstrip("/")
NETBOX_TOKEN = keyring.get_password("Netbox", "netbox")
CONFIG_FILE = "mc-i-1"
DEVICE_NAME = "mc-i-1"

nb = pynetbox.api(NETBOX_URL, token=NETBOX_TOKEN)
bgp_api = nb.plugins.bgp


def parse_cisco_config(filepath):
    """Разбирает текстовый конфиг Cisco (интерфейсы, префикс-листы, роут-мапы, BGP)."""
    data = {
        "interfaces": {},     # {if_name: IPv4Interface('10.0.0.1/30')}
        "prefix_lists": {},   # {name: [{seq, action, prefix, ge, le}, ...]}
        "route_maps": {},     # {name: [{seq, action, continue_entry, match_pl, match_custom, set_actions}, ...]}
        "bgp": {
            "local_as": None,
            "neighbors": {}   # {ip: {remote_as, description, update_source, rm_in, rm_out}}
        }
    }

    current_block = None
    current_if = None
    current_rm = None

    pl_re = re.compile(
        r"^ip prefix-list (?P<name>\S+) (?:seq (?P<seq>\d+) )?(?P<action>permit|deny) (?P<prefix>\S+)"
        r"(?: ge (?P<ge>\d+))?(?: le (?P<le>\d+))?"
    )

    with open(filepath, "r", encoding="utf-8", errors="ignore") as f:
        for raw_line in f:
            line = raw_line.rstrip()
            if not line or line.startswith("!"):
                continue

            # Глобальные команды (без отступа)
            if not line.startswith(" "):
                current_block = None
                current_if = None
                current_rm = None

                # 1. Интерфейсы
                if line.startswith("interface "):
                    current_block = "interface"
                    _, if_name = line.split(maxsplit=1)
                    current_if = if_name.strip()
                    continue

                # 2. Prefix-list
                m_pl = pl_re.match(line)
                if m_pl:
                    d = m_pl.groupdict()
                    rules_list = data["prefix_lists"].setdefault(d["name"], [])
                    seq_num = int(d["seq"]) if d["seq"] else (len(rules_list) + 1) * 10
                    rules_list.append({
                        "seq": seq_num,
                        "action": d["action"],
                        "prefix": d["prefix"],
                        "ge": int(d["ge"]) if d["ge"] else None,
                        "le": int(d["le"]) if d["le"] else None,
                    })
                    continue

                # 3. Route-map (используем распаковку вместо индексов списка)
                if line.startswith("route-map "):
                    _, rm_name, action, *rest = line.split()
                    seq = int(rest.pop()) if rest and rest.copy().pop().isdigit() else 10
                    current_block = "route-map"
                    current_rm = {
                        "seq": seq,
                        "action": action,
                        "continue_entry": None,
                        "match_pl": [],
                        "match_custom": {},
                        "set_actions": {},
                    }
                    data["route_maps"].setdefault(rm_name, []).append(current_rm)
                    continue

                # 4. Router BGP
                if line.startswith("router bgp "):
                    data["bgp"]["local_as"] = line.split()[-1]
                    current_block = "bgp"
                    continue

            # Вложенные команды (с отступом)
            else:
                text = line.strip()

                if current_block == "interface" and current_if:
                    m_ip = re.match(r"^ip address (\d+\.\d+\.\d+\.\d+) (\d+\.\d+\.\d+\.\d+)$", text)
                    if m_ip:
                        ip, mask = m_ip.groups()
                        data["interfaces"][current_if] = ipaddress.IPv4Interface(f"{ip}/{mask}")

                elif current_block == "route-map" and current_rm:
                    if text.startswith("continue "):
                        val = text.split()[-1]
                        if val.isdigit():
                            current_rm["continue_entry"] = int(val)
                    elif text.startswith("match ip address prefix-list "):
                        pls = text.replace("match ip address prefix-list ", "").split()
                        current_rm["match_pl"].extend(pls)
                    elif text.startswith("match "):
                        parts = text.split(maxsplit=2)
                        if len(parts) == 3:
                            _, key, val = parts
                            current_rm["match_custom"][key] = val
                    elif text.startswith("set local-preference "):
                        val = text.split()[-1]
                        if val.isdigit():
                            current_rm["set_actions"]["local-preference"] = int(val)
                    elif text.startswith("set metric "):
                        val = text.split()[-1]
                        if val.isdigit():
                            current_rm["set_actions"]["med"] = int(val)
                    elif text.startswith("set weight "):
                        val = text.split()[-1]
                        if val.isdigit():
                            current_rm["set_actions"]["weight"] = int(val)
                    elif text.startswith("set community "):
                        current_rm["set_actions"]["community"] = text.replace("set community ", "").strip()
                    elif text.startswith("set as-path prepend "):
                        current_rm["set_actions"]["as-path-prepend"] = text.replace("set as-path prepend ", "").strip()
                    elif text.startswith("set ip next-hop "):
                        current_rm["set_actions"]["next-hop"] = text.replace("set ip next-hop ", "").strip()
                    elif text.startswith("set "):
                        parts = text.split(maxsplit=2)
                        if len(parts) == 3:
                            _, key, val = parts
                            current_rm["set_actions"][key] = val

                elif current_block == "bgp":
                    m_rem = re.match(r"^neighbor (\d+\.\d+\.\d+\.\d+) remote-as (\d+)", text)
                    if m_rem:
                        ip, ras = m_rem.groups()
                        data["bgp"]["neighbors"].setdefault(ip, {})["remote_as"] = ras

                    m_desc = re.match(r"^neighbor (\d+\.\d+\.\d+\.\d+) description (.+)", text)
                    if m_desc:
                        ip, desc = m_desc.groups()
                        data["bgp"]["neighbors"].setdefault(ip, {})["description"] = desc.strip()

                    m_src = re.match(r"^neighbor (\d+\.\d+\.\d+\.\d+) update-source (\S+)", text)
                    if m_src:
                        ip, src_if = m_src.groups()
                        data["bgp"]["neighbors"].setdefault(ip, {})["update_source"] = src_if

                    m_rm = re.match(r"^neighbor (\d+\.\d+\.\d+\.\d+) route-map (\S+) (in|out)", text)
                    if m_rm:
                        ip, rm_name, direction = m_rm.groups()
                        data["bgp"]["neighbors"].setdefault(ip, {})[f"rm_{direction}"] = rm_name

    return data


def resolve_local_interface(peer_ip, pdata, interfaces):
    """Возвращает объект IPv4Interface локального адреса для сессии."""
    src_if = pdata.get("update_source")
    if src_if and src_if in interfaces:
        return interfaces[src_if]

    peer_addr = ipaddress.IPv4Address(peer_ip)
    for iface in interfaces.values():
        if peer_addr in iface.network:
            return iface

    return None


# --- ФУНКЦИИ ЗАГРУЗКИ В NETBOX ---

def get_or_create_asn(asn_num):
    asn_num = int(asn_num)
    asn_obj = nb.ipam.asns.get(asn=asn_num)
    if not asn_obj:
        rirs = list(nb.ipam.rirs.all())
        if rirs:
            rir = nb.ipam.rirs.get(slug="ripe") or next(iter(rirs))
        else:
            rir = nb.ipam.rirs.create(name="RIPE", slug="ripe")
        asn_obj = nb.ipam.asns.create(asn=asn_num, rir=rir.id)
    return asn_obj


def get_or_create_prefix(cidr):
    return nb.ipam.prefixes.get(prefix=cidr) or nb.ipam.prefixes.create(prefix=cidr, status="active")


def get_or_create_ip(cidr):
    if "/" not in cidr:
        cidr = f"{cidr}/32"
    return nb.ipam.ip_addresses.get(address=cidr) or nb.ipam.ip_addresses.create(address=cidr, status="active")


def sync_to_netbox(parsed_data, device_name):
    device = nb.dcim.devices.get(name=device_name)
    if not device:
        raise ValueError(f"Устройство '{device_name}' не найдено в NetBox!")

    # 1. Prefix-lists (создание или обновление)
    pl_cache = {}
    for pl_name, rules in parsed_data["prefix_lists"].items():
        pl_obj = bgp_api.prefix_list.get(name=pl_name, family="ipv4") or bgp_api.prefix_list.create(
            name=pl_name,
            family="ipv4",
        )
        pl_cache[pl_name] = pl_obj

        for r in rules:
            if r["prefix"].endswith("/0"):
                prefix_id = None
                prefix_custom = r["prefix"]
            else:
                prefix_id = get_or_create_prefix(r["prefix"]).id
                prefix_custom = None

            pl_payload = {
                "prefix_list": pl_obj.id,
                "index": r["seq"],
                "action": r["action"],
                "prefix": prefix_id,
                "prefix_custom": prefix_custom,
                "ge": r["ge"],
                "le": r["le"],
            }

            existing_pl_rules = list(bgp_api.prefix_list_rule.filter(prefix_list_id=pl_obj.id, index=r["seq"]))
            if existing_pl_rules:
                next(iter(existing_pl_rules)).update(pl_payload)
            else:
                bgp_api.prefix_list_rule.create(**pl_payload)

    # 2. Route-maps -> Routing Policies (создание или обновление)
    rp_cache = {}
    for rm_name, rules in parsed_data["route_maps"].items():
        rp_obj = bgp_api.routing_policy.get(name=rm_name) or bgp_api.routing_policy.create(name=rm_name)
        rp_cache[rm_name] = rp_obj

        for r in rules:
            match_pl_ids = [pl_cache[pn].id for pn in r["match_pl"] if pn in pl_cache]
            rp_payload = {
                "routing_policy": rp_obj.id,
                "index": r["seq"],
                "action": r["action"],
                "continue_entry": r.get("continue_entry"),
                "match_ip_address": match_pl_ids,
                "match_custom": r["match_custom"] or None,
                "set_actions": r["set_actions"] or None,
            }

            existing_rp_rules = list(bgp_api.routing_policy_rule.filter(routing_policy_id=rp_obj.id, index=r["seq"]))
            if existing_rp_rules:
                next(iter(existing_rp_rules)).update(rp_payload)
            else:
                bgp_api.routing_policy_rule.create(**rp_payload)

    # 3. BGP Sessions (создание или обновление)
    local_as_num = parsed_data["bgp"]["local_as"]
    if not local_as_num:
        print(f"[-] {device_name}: секция 'router bgp' не найдена.")
        return

    local_asn_obj = get_or_create_asn(local_as_num)

    for peer_ip, pdata in parsed_data["bgp"]["neighbors"].items():
        if "remote_as" not in pdata:
            continue

        local_iface = resolve_local_interface(peer_ip, pdata, parsed_data["interfaces"])
        if local_iface:
            local_ip_obj = get_or_create_ip(str(local_iface))
            peer_mask = local_iface.network.prefixlen if local_iface.network.prefixlen < 32 else 32
        elif device.primary_ip4:
            local_ip_obj = device.primary_ip4
            peer_mask = 32
        else:
            print(f"[!] {device_name}: пропуск соседа {peer_ip} — не удалось определить local_address.")
            continue

        remote_asn_obj = get_or_create_asn(pdata["remote_as"])
        remote_ip_obj = get_or_create_ip(f"{peer_ip}/{peer_mask}")

        imp = [rp_cache[pdata["rm_in"]].id] if pdata.get("rm_in") in rp_cache else []
        exp = [rp_cache[pdata["rm_out"]].id] if pdata.get("rm_out") in rp_cache else []

        session_payload = {
            "name": f"{device_name}_AS{pdata['remote_as']}_{peer_ip}",
            "device": device.id,
            "local_as": local_asn_obj.id,
            "remote_as": remote_asn_obj.id,
            "local_address": local_ip_obj.id,
            "remote_address": remote_ip_obj.id,
            "description": pdata.get("description", ""),
            "status": "active",
            "import_policies": imp,
            "export_policies": exp,
        }

        existing_session = bgp_api.session.get(device_id=device.id, remote_address_id=remote_ip_obj.id)
        if existing_session:
            existing_session.update(session_payload)
            print(f"[*] {device_name}: сессия {local_ip_obj.address} <-> {remote_ip_obj.address} (AS{pdata['remote_as']}) обновлена")
        else:
            bgp_api.session.create(**session_payload)
            print(f"[+] {device_name}: сессия {local_ip_obj.address} <-> {remote_ip_obj.address} (AS{pdata['remote_as']}) добавлена")


if __name__ == "__main__":
    parsed = parse_cisco_config(CONFIG_FILE)
    sync_to_netbox(parsed, DEVICE_NAME)

