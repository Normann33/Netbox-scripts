import re
import os
import keyring
import pynetbox
from dotenv import load_dotenv


load_dotenv()

netbox_url = os.getenv("NETBOX_URL")
netbox_token = keyring.get_password("Netbox", "netbox")

# --- НАСТРОЙКИ NETBOX ---
NETBOX_URL = netbox_url
NETBOX_TOKEN = netbox_token

# Включите False, чтобы применить изменения (True = только просмотр)
DRY_RUN = True

# Словарь замен для Cisco IOS
PREFIX_MAP = [
    (r"^Gi(\d+)", r"GigabitEthernet\1"),
    (r"^Gig(\d+)", r"GigabitEthernet\1"),
    (r"^Fa(\d+)", r"FastEthernet\1"),
    (r"^Fas(\d+)", r"FastEthernet\1"),
    (r"^Te(\d+)", r"TenGigabitEthernet\1"),
    (r"^Ten(\d+)", r"TenGigabitEthernet\1"),
    (r"^Twe(\d+)", r"TwentyFiveGigE\1"),
    (r"^Fo(\d+)", r"FortyGigabitEthernet\1"),
    (r"^Hu(\d+)", r"HundredGigE\1"),
    (r"^Po(\d+)", r"Port-channel\1"),
    (r"^Port-Channel(\d+)", r"Port-channel\1"),  # В IOS буква 'c' строчная
    (r"^Vl(\d+)", r"Vlan\1"),
    (r"^Lo(\d+)", r"Loopback\1"),
    (r"^Tu(\d+)", r"Tunnel\1"),
]

nb = pynetbox.api(NETBOX_URL, token=NETBOX_TOKEN)
# Раскомментируйте строку ниже, если используется самоподписанный SSL-сертификат
# nb.http_session.verify = False


def normalize_name(name: str) -> str:
    clean_name = name.strip()
    for pattern, replacement in PREFIX_MAP:
        if re.match(pattern, clean_name, re.IGNORECASE):
            return re.sub(pattern, replacement, clean_name, flags=re.IGNORECASE)
    return clean_name


def main():
    # Можно отфильтровать только Cisco, например: nb.dcim.interfaces.filter(manufacturer="cisco")
    interfaces = nb.dcim.interfaces.all()

    updated_count = 0
    for iface in interfaces:
        old_name = iface.name
        new_name = normalize_name(old_name)

        if old_name != new_name:
            device_name = iface.device.name if iface.device else "Unknown"
            print(f"[{device_name}] {old_name} -> {new_name}")

            if not DRY_RUN:
                try:
                    iface.name = new_name
                    iface.save()
                    updated_count += 1
                except pynetbox.RequestError as e:
                    print(f"  [ОШИБКА] Не удалось обновить {old_name}: {e.error}")

    mode = "DRY-RUN (без изменений)" if DRY_RUN else "ПРИМЕНЕНО"
    print(f"\nГотово [{mode}]. Изменено интерфейсов: {updated_count}")


if __name__ == "__main__":
    main()
