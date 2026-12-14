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

def export_ipam():
    conn = pymysql.connect(**DB_CONFIG)
    export_data = {
        "prefixes": [],
        "ip_addresses": []
    }

    try:
        with conn.cursor() as cursor:
            # 1. Выгружаем префиксы и привязанные к ним VLAN (если есть)
            sql_prefixes = """
                SELECT 
                    n.id,
                    INET_NTOA(n.ip) AS network,
                    n.mask,
                    n.name,
                    n.comment,
                    v.vlan_id,
                    vd.description AS vlan_domain
                FROM IPv4Network n
                LEFT JOIN VLANIPv4 v ON n.id = v.ipv4net_id
                LEFT JOIN VLANDomain vd ON v.domain_id = vd.id
            """
            cursor.execute(sql_prefixes)
            for row in cursor.fetchall():
                export_data["prefixes"].append({
                    "prefix": f"{row['network']}/{row['mask']}",
                    "description": row['name'] or "",
                    "comments": row['comment'] or "",
                    "vlan_id": row['vlan_id'],
                    "vlan_domain": row['vlan_domain']
                })

            # 2. Выгружаем только "живые" или подписанные IP-адреса + их привязки к объектам
            sql_ips = """
                SELECT 
                    INET_NTOA(a.ip) AS ip_address,
                    a.name AS ip_name,
                    a.comment AS ip_comment,
                    a.reserved,
                    al.name AS iface_name,
                    al.type AS alloc_type,
                    o.id AS object_id,
                    o.name AS object_name,
                    o.asset_no AS asset_tag
                FROM IPv4Address a
                LEFT JOIN IPv4Allocation al ON a.ip = al.ip
                LEFT JOIN Object o ON al.object_id = o.id
                WHERE 
                    (a.name IS NOT NULL AND a.name != '')
                    OR (a.comment IS NOT NULL AND a.comment != '')
                    OR a.reserved = 'yes'
                    OR al.object_id IS NOT NULL
            """
            cursor.execute(sql_ips)
            
            # Группируем, так как один IP в Rat может быть привязан к нескольким объектам (например, VIP/VRRP)
            ips_map = {}
            for row in cursor.fetchall():
                ip = row['ip_address']
                if ip not in ips_map:
                    ips_map[ip] = {
                        "address": ip,
                        "dns_name_or_desc": row['ip_name'] or "",
                        "comments": row['ip_comment'] or "",
                        "reserved": row['reserved'] == 'yes',
                        "allocations": []
                    }
                
                if row['object_id']:
                    ips_map[ip]["allocations"].append({
                        "object_id": row['object_id'],
                        "object_name": row['object_name'],
                        "asset_tag": row['asset_tag'],
                        "interface": row['iface_name'],
                        "type": row['alloc_type']  # regular, shared, virtual, router и т.д.
                    })

            export_data["ip_addresses"] = list(ips_map.values())

        with open("rat_ipam_export.json", "w", encoding="utf-8") as f:
            json.dump(export_data, f, ensure_ascii=False, indent=2)

        print(f"Готово! Выгружено префиксов: {len(export_data['prefixes'])}, IP-адресов: {len(export_data['ip_addresses'])}")

    finally:
        conn.close()

if __name__ == "__main__":
    export_ipam()
