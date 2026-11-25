import os
import subprocess
import keyring
import pynetbox
from dotenv import load_dotenv

load_dotenv()

# --- НАСТРОЙКИ ---
NETBOX_URL = os.environ.get("NETBOX_URL", "").rstrip("/")
NETBOX_TOKEN = keyring.get_password("Netbox", "netbox")
OUTPUT_DOT = "bgp_topology.dot"
OUTPUT_SVG = "bgp_topology.svg"


nb = pynetbox.api(NETBOX_URL, token=NETBOX_TOKEN)
bgp_api = nb.plugins.bgp


def clean_id(text):
    return "node_" + "".join(c if c.isalnum() else "_" for c in str(text))


def esc(text):
    return str(text).replace('"', '\\"').replace("\n", " ")


def strip_mask(ip_obj):
    if not ip_obj:
        return "?"
    return str(ip_obj.address).split("/").pop(0)


def build_policy_metrics_map():
    """Собирает карту {policy_id: {lp, weight, med, prepend}} из правил Routing Policy Rules."""
    rules = list(bgp_api.routing_policy_rule.all())
    metrics_map = {}

    for r in rules:
        d = dict(r)
        rp = d.get("routing_policy")
        if not rp or d.get("action") != "permit":
            continue

        pid = rp["id"] if isinstance(rp, dict) else rp.id
        entry = metrics_map.setdefault(pid, {"lp": None, "weight": None, "med": None, "prepend": None})
        actions = d.get("set_actions") or {}
        if not isinstance(actions, dict):
            actions = dict(actions)

        if "local-preference" in actions:
            val = int(actions["local-preference"])
            if entry["lp"] is None or val > entry["lp"]:
                entry["lp"] = val

        if "weight" in actions:
            val = int(actions["weight"])
            if entry["weight"] is None or val > entry["weight"]:
                entry["weight"] = val

        if "med" in actions:
            val = int(actions["med"])
            if entry["med"] is None or val > entry["med"]:
                entry["med"] = val

        if "as-path-prepend" in actions:
            entry["prepend"] = str(actions["as-path-prepend"])

    return metrics_map


def analyze_session_priority(session, metrics_map):
    """Определяет стиль линии и текстовые бейджи приоритета на основе import и export политик."""
    status = session.status.value if session.status else "active"
    if status in ("offline", "decommissioning"):
        return 'color="#d32f2f", penwidth=1.5, style="dotted"', [f"STATUS: {status.upper()}"]

    lp = 100
    weight = 0
    med = 0
    prepend = None

    # Анализируем import_policies (влияют на наш исходящий трафик)
    for p in (session.import_policies or []):
        m = metrics_map.get(p.id, {})
        if m.get("lp") is not None:
            lp = m["lp"]
        if m.get("weight") is not None:
            weight = max(weight, m["weight"])

    # Анализируем export_policies (влияют на входящий к нам трафик)
    for p in (session.export_policies or []):
        m = metrics_map.get(p.id, {})
        if m.get("med") is not None:
            med = max(med, m["med"])
        if m.get("prepend"):
            prepend = m["prepend"]

    badges = []
    if lp != 100:
        badges.append(f"LP:{lp}")
    if weight > 0:
        badges.append(f"W:{weight}")
    if prepend:
        badges.append(f"Prepend:({prepend})")
    if med > 0:
        badges.append(f"MED:{med}")

    # Определяем визуальный приоритет канала
    is_out_primary = (lp > 100) or (weight > 0)
    is_out_backup = (lp < 100)
    is_in_backup = bool(prepend) or (med > 0)

    if is_out_primary and not is_in_backup:
        badges.insert(0, "[PRIMARY]")
        style = 'color="#2e7d32", penwidth=3.2, style="solid"'
    elif is_out_primary and is_in_backup:
        badges.insert(0, "[OUT:PRIMARY / IN:BACKUP]")
        style = 'color="#2e7d32", penwidth=2.5, style="dashed"'
    elif is_out_backup or is_in_backup:
        badges.insert(0, "[BACKUP]")
        style = 'color="#757575", penwidth=1.3, style="dashed"'
    else:
        style = 'color="#f57c00", penwidth=1.6, style="solid"'

    return style, badges


def generate_graphviz():
    sessions = list(bgp_api.session.all())
    if not sessions:
        print("В NetBox не найдено ни одной BGP-сессии.")
        return

    metrics_map = build_policy_metrics_map()
    print(f"Загружено политик с метриками приоритета: {len(metrics_map)}")

    ip_to_device = {}
    local_as_devices = {}

    for s in sessions:
        if s.device and s.local_address:
            ip_to_device[strip_mask(s.local_address)] = s.device.name
        if s.device and s.local_as:
            local_as_devices.setdefault(s.local_as.asn, {})[s.device.id] = s.device.name

    external_as_peers = {}
    edges = []
    seen_internal_pairs = set()

    for s in sessions:
        if not s.device:
            continue

        src_id = clean_id(s.device.name)
        local_ip = strip_mask(s.local_address)
        remote_ip = strip_mask(s.remote_address)
        remote_asn = s.remote_as.asn if s.remote_as else "Unknown"

        imp_list = [esc(p.name) for p in (s.import_policies or [])]
        exp_list = [esc(p.name) for p in (s.export_policies or [])]
        edge_style, badges = analyze_session_priority(s, metrics_map)

        label_lines = [f"{local_ip} <-> {remote_ip}"]
        if badges:
            label_lines.append(" ".join(badges))
        if imp_list:
            label_lines.append(f"IN: {', '.join(imp_list)}")
        if exp_list:
            label_lines.append(f"OUT: {', '.join(exp_list)}")
        edge_label = "\\n".join(label_lines)

        if remote_ip in ip_to_device:
            dst_id = clean_id(ip_to_device[remote_ip])
            pair_key = tuple(sorted([src_id, dst_id])) + (min(local_ip, remote_ip),)
            if pair_key in seen_internal_pairs:
                continue
            seen_internal_pairs.add(pair_key)
            edges.append(f'    {src_id} -> {dst_id} [dir=both, label="{local_ip} <-> {remote_ip}", color="#0288d1", penwidth=1.8];')
        else:
            peer_desc = f"\\n({esc(s.description)})" if s.description else ""
            peer_node_id = clean_id(f"ext_{remote_asn}_{remote_ip}")
            peer_label = f"{remote_ip}{peer_desc}"
            external_as_peers.setdefault(remote_asn, {})[peer_node_id] = peer_label
            edges.append(f'    {src_id} -> {peer_node_id} [dir=none, label="{edge_label}", {edge_style}];')

    dot = [
        "digraph BGP {",
        '    rankdir=LR;',
        '    splines=true;',
        '    nodesep=0.6;',
        '    ranksep=1.3;',
        '    fontname="Sans";',
        '    node [fontname="Sans", fontsize=11, style="filled,rounded"];',
        '    edge [fontname="Sans", fontsize=9];',
    ]

    for asn, devs in sorted(local_as_devices.items(), key=lambda x: str(x)):
        dot.append(f'    subgraph cluster_local_{clean_id(asn)} {{')
        dot.append(f'        label="Local AS {esc(asn)}";')
        dot.append('        style="filled,rounded"; color="#81d4fa"; fillcolor="#f1f8fe";')
        for dev_name in sorted(devs.values()):
            dot.append(f'        {clean_id(dev_name)} [label="{esc(dev_name)}", shape=box, fillcolor="#b3e5fc", color="#0288d1"];')
        dot.append("    }")

    for asn, peers in sorted(external_as_peers.items(), key=lambda x: str(x)):
        dot.append(f'    subgraph cluster_ext_{clean_id(asn)} {{')
        dot.append(f'        label="Remote AS {esc(asn)}";')
        dot.append('        style="dashed,rounded"; color="#ffb74d"; fillcolor="#fff8e1";')
        for pid, plabel in sorted(peers.items()):
            dot.append(f'        {pid} [label="{plabel}", shape=ellipse, fillcolor="#ffe0b2", color="#f57c00"];')
        dot.append("    }")

    dot.extend(edges)
    dot.append("}")

    with open(OUTPUT_DOT, "w", encoding="utf-8") as f:
        f.write("\n".join(dot))

    subprocess.run(["dot", "-Tsvg", OUTPUT_DOT, "-o", OUTPUT_SVG], check=True)
    print(f"[+] Готово! Откройте в браузере файл: {OUTPUT_SVG}")


if __name__ == "__main__":
    generate_graphviz()
