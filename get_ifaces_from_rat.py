import os
import json
import pymysql
import keyring
from dotenv import load_dotenv

load_dotenv()

db_host = os.environ.get("RACKTABLES", "")
db_password = keyring.get_password("Rat", "rack")

DB_CONFIG = {
    'host': db_host,
    'user': 'rack',
    'password': db_password,
    'database': 'racktables',
    'charset': 'utf8mb4',
    'cursorclass': pymysql.cursors.DictCursor
}

def format_mac(raw_mac):
    """Приводит MAC из формата RackTables (AABBCCDDEEFF) к AA:BB:CC:DD:EE:FF."""
    if not raw_mac:
        return None
    clean = "".join(c for c in raw_mac if c in "0123456789abcdefABCDEF").upper()
    if len(clean) == 12:
        return ":".join(clean[i:i+2] for i in range(0, 12, 2))
    return None

def export_interfaces():
    conn = pymysql.connect(**DB_CONFIG)
    objects_map = {}

    try:
        with conn.cursor() as cursor:
            # 1. Выгружаем все объекты, у которых есть порты или IP-аллокации
            sql_ports = """
                SELECT 
                    o.id AS object_id,
                    o.name AS object_name,
                    o.asset_no AS asset_tag,
                    o.objtype_id,
                    p.name AS port_name,
                    p.label AS port_label,
                    p.l2address AS mac_address,
                    p.reservation_comment AS port_comment,
                    poi.oif_name AS port_type
                FROM Object o
                JOIN Port p ON o.id = p.object_id
                LEFT JOIN PortOuterInterface poi ON p.type = poi.id
                WHERE o.name IS NOT NULL AND o.name != ''
            """
            cursor.execute(sql_ports)
            for row in cursor.fetchall():
                oid = row['object_id']
                if oid not in objects_map:
                    objects_map[oid] = {
                        "object_id": oid,
                        "object_name": row['object_name'].strip(),
                        "asset_tag": (row['asset_tag'] or "").strip(),
                        "is_vm": row['objtype_id'] == 1504,  # 1504 — стандартный ID для VM в RackTables
                        "interfaces": {}
                    }
                
                pname = (row['port_name'] or "").strip()
                if pname:
                    objects_map[oid]["interfaces"][pname] = {
                        "name": pname,
                        "label": (row['port_label'] or "").strip(),
                        "mac_address": format_mac(row['mac_address']),
                        "rat_type": row['port_type'] or "",
                        "description": (row['port_comment'] or "").strip(),
                        "ips": []
                    }

            # 2. Выгружаем IP-аллокации и добавляем недостающие логические интерфейсы (bond, vlan, lo и т.д.)
            sql_allocs = """
                SELECT 
                    o.id AS object_id,
                    o.name AS object_name,
                    o.asset_no AS asset_tag,
                    o.objtype_id,
                    al.name AS iface_name,
                    al.type AS alloc_type,
                    INET_NTOA(al.ip) AS ip_address
                FROM IPv4Allocation al
                JOIN Object o ON al.object_id = o.id
                WHERE o.name IS NOT NULL AND o.name != ''
            """
            cursor.execute(sql_allocs)
            for row in cursor.fetchall():
                oid = row['object_id']
                if oid not in objects_map:
                    objects_map[oid] = {
                        "object_id": oid,
                        "object_name": row['object_name'].strip(),
                        "asset_tag": (row['asset_tag'] or "").strip(),
                        "is_vm": row['objtype_id'] == 1504,
                        "interfaces": {}
                    }

                # Если в RackTables IP привязан без имени интерфейса, называем его fallback-именем
                iname = (row['iface_name'] or "").strip() or "mgmt0"

                if iname not in objects_map[oid]["interfaces"]:
                    objects_map[oid]["interfaces"][iname] = {
                        "name": iname,
                        "label": "",
                        "mac_address": None,
                        "rat_type": "virtual",
                        "description": "",
                        "ips": []
                    }

                objects_map[oid]["interfaces"][iname]["ips"].append({
                    "ip": row['ip_address'],
                    "alloc_type": row['alloc_type']  # regular, shared, virtual, router и т.д.
                })

        # Преобразуем словари в списки для удобного JSON
        export_list = []
        for obj in objects_map.values():
            obj["interfaces"] = list(obj["interfaces"].values())
            export_list.append(obj)

        with open("rat_interfaces_export.json", "w", encoding="utf-8") as f:
            json.dump(export_list, f, ensure_ascii=False, indent=2)

        print(f"Готово! Выгружено объектов: {len(export_list)}")

    finally:
        conn.close()

if __name__ == "__main__":
    export_interfaces()
