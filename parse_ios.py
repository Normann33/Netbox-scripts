#!/usr/bin/env python3
import ipaddress
import json
import re
import sys


def expand_vlan_list(vlan_str: str) -> list[int]:
    """Разворачивает строку VLAN Cisco ('10,20-22,100') в отсортированный список чисел."""
    vlans = set()
    for part in vlan_str.split(","):
        part = part.strip()
        if "-" in part:
            start_s, _, end_s = part.partition("-")
            if start_s.isdigit() and end_s.isdigit():
                start, end = int(start_s), int(end_s)
                if start <= end:
                    vlans.update(range(start, end + 1))
        elif part.isdigit():
            vlans.add(int(part))
    return sorted(vlans)


def parse_ios_config(filepath: str) -> dict:
    with open(filepath, "r", encoding="utf-8", errors="ignore") as f:
        lines = f.readlines()

    interfaces = {}
    current_iface = None
    in_banner = False
    banner_delim = None

    for raw_line in lines:
        line = raw_line.rstrip("\r\n")

        if in_banner:
            if banner_delim and banner_delim in line:
                in_banner = False
                banner_delim = None
            continue

        banner_match = re.match(r"^banner\s+\S+\s+(\S)", line)
        if banner_match:
            delim = banner_match.group(1)
            if line.count(delim) < 2:
                in_banner = True
                banner_delim = delim
            continue

        iface_match = re.match(r"^interface\s+(\S+)$", line)
        if iface_match:
            iface_name = iface_match.group(1)
            key = iface_name.lower()
            current_iface = {
                "name": iface_name,
                "description": "",
                "enabled": True,
                "mode": None,
                "access_vlan": None,
                "native_vlan": 1,
                "trunk_vlans": None,
                "ip_addresses": [],
            }
            interfaces[key] = current_iface
            continue

        if not line.startswith(" ") and not line.startswith("\t"):
            current_iface = None
            continue

        if current_iface is not None:
            stripped = line.strip()

            if stripped.startswith("description "):
                current_iface["description"] = stripped[len("description "):].strip()

            elif stripped == "shutdown":
                current_iface["enabled"] = False

            elif stripped == "switchport mode access":
                current_iface["mode"] = "access"

            elif stripped == "switchport mode trunk":
                current_iface["mode"] = "trunk"

            elif stripped.startswith("switchport access vlan "):
                vlan_str = stripped[len("switchport access vlan "):].strip()
                if vlan_str.isdigit():
                    current_iface["access_vlan"] = int(vlan_str)

            elif stripped.startswith("switchport trunk native vlan "):
                vlan_str = stripped[len("switchport trunk native vlan "):].strip()
                if vlan_str.isdigit():
                    current_iface["native_vlan"] = int(vlan_str)

            elif stripped.startswith("switchport trunk allowed vlan "):
                rest = stripped[len("switchport trunk allowed vlan "):].strip()
                if rest == "none":
                    current_iface["trunk_vlans"] = []
                elif rest == "all":
                    current_iface["trunk_vlans"] = None
                elif rest.startswith("add "):
                    added = expand_vlan_list(rest[len("add "):])
                    existing = current_iface["trunk_vlans"] or []
                    current_iface["trunk_vlans"] = sorted(set(existing) | set(added))
                elif rest.startswith("remove "):
                    removed = set(expand_vlan_list(rest[len("remove "):]))
                    if current_iface["trunk_vlans"] is not None:
                        current_iface["trunk_vlans"] = sorted(set(current_iface["trunk_vlans"]) - removed)
                else:
                    current_iface["trunk_vlans"] = expand_vlan_list(rest)

            elif stripped.startswith("ip address "):
                parts = stripped.split()
                if len(parts) >= 3:
                    _, _, addr_token, *extra_tokens = parts
                    try:
                        if "/" in addr_token:
                            iface_ip = ipaddress.IPv4Interface(addr_token)
                        elif extra_tokens and addr_token not in ("dhcp", "negotiated"):
                            mask_token, *_ = extra_tokens
                            iface_ip = ipaddress.IPv4Interface(f"{addr_token}/{mask_token}")
                        else:
                            iface_ip = None

                        if iface_ip is not None:
                            cidr_str = str(iface_ip)
                            if cidr_str not in current_iface["ip_addresses"]:
                                current_iface["ip_addresses"].append(cidr_str)
                    except ValueError:
                        pass

    return interfaces


if __name__ == "__main__":
    _, *cli_args = sys.argv
    if not cli_args:
        print("{}")
        sys.exit(0)
    target_file, *_ = cli_args
    result = parse_ios_config(target_file)
    print(json.dumps(result, ensure_ascii=False))
