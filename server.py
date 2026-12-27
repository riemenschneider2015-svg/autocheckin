#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
AutoCheckin Server & FHEM Reverse Proxy for StayInLeipzig (Mechlerstr.)
100% Python 3.5+ compatible.
Listens on port 8083 (target of Cloudflare Tunnel).
Provides CORS-enabled API for GitHub Pages and proxies /fhem to local FHEM on port 8086.
"""

import base64
import binascii
import calendar
import hashlib
import http.server
import html as html_lib
import json
import os
import re
import socket
import socketserver
import ssl
import struct
import subprocess
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta

PORT = 8083
FHEM_PORT = 8086
DEFAULT_TV_IP = "192.168.8.113"
DEFAULT_TV_MACS = ("74:6D:FA:7B:B0:3B", "94:E6:BA:B1:04:D2")
ALLOWED_TV_APPS = {
    "3202010022079": "Samsung Browser",
    "3201907018807": "Netflix",
    "111299001912": "YouTube",
    "xvvl3S1TT1.TizenTubeStandalone": "TizenTube",
    "3201910019365": "Prime Video",
    "3201606009684": "Spotify",
    "3201901017640": "Disney+"
}
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
os.chdir(BASE_DIR)

PINS_FILE = os.path.join(BASE_DIR, "pins.json")
LOG_FILE = os.path.join(BASE_DIR, "access_log.json")
RATE_FILE = os.path.join(BASE_DIR, "ratelimit.json")
CONSUMPTION_FILE = os.path.join(BASE_DIR, "consumption.json")
GIGACUBE_STATE_FILE = "/home/pi/gigacube_monitor/data/gigacube_state_0152.json"

DEFAULT_TARIFFS = {
    "cold_water_eur": 4.80,
    "warm_water_eur": 0.16,
    "warm_water_unit": "kWh",
    "heat_eur": 0.16,
    "heat_unit": "kWh",
    "internet_eur": 0.0
}

def parse_iso(dt_str):
    if not dt_str:
        return datetime.now()
    clean = str(dt_str).strip().replace(" ", "T")
    if "T" in clean:
        parts = clean.split("T")
        date_part = parts[0]
        time_part = parts[1]
        t_sub = time_part.split(":")
        hh = t_sub[0].zfill(2)
        mm = t_sub[1].zfill(2) if len(t_sub) > 1 else "00"
        ss = t_sub[2][:2].zfill(2) if len(t_sub) > 2 else "00"
        return datetime.strptime("{0} {1}:{2}:{3}".format(date_part, hh, mm, ss), "%Y-%m-%d %H:%M:%S")
    return datetime.strptime(clean[:10], "%Y-%m-%d")

def load_data():
    if os.path.exists(PINS_FILE):
        try:
            with open(PINS_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {"settings": {}, "pins": []}

def save_data(data):
    with open(PINS_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)

def _to_float_or_none(val):
    if val is None or val == "":
        return None
    try:
        s = str(val).strip().replace(",", ".")
        if not s:
            return None
        return round(float(s), 4)
    except Exception:
        return None

def load_consumption():
    base = {"tariffs": dict(DEFAULT_TARIFFS), "readings": {}, "monthly": {}}
    if os.path.exists(CONSUMPTION_FILE):
        try:
            with open(CONSUMPTION_FILE, "r", encoding="utf-8") as f:
                raw = json.load(f)
            if isinstance(raw, dict):
                t = dict(DEFAULT_TARIFFS)
                if isinstance(raw.get("tariffs"), dict):
                    t.update(raw["tariffs"])
                base["tariffs"] = t
                if isinstance(raw.get("readings"), dict):
                    base["readings"] = raw["readings"]
                if isinstance(raw.get("monthly"), dict):
                    base["monthly"] = raw["monthly"]
        except Exception:
            pass
    return base

def save_consumption(cdata):
    with open(CONSUMPTION_FILE, "w", encoding="utf-8") as f:
        json.dump(cdata, f, indent=2, ensure_ascii=False)

def read_gigacube_live():
    out = {
        "available": False,
        "total_gb": None,
        "remaining_mb": None,
        "total_refills": None,
        "refills_today": None,
        "updated_at": None
    }
    try:
        if os.path.exists(GIGACUBE_STATE_FILE):
            with open(GIGACUBE_STATE_FILE, "r", encoding="utf-8") as f:
                st = json.load(f)
            rb = st.get("last_router_bytes")
            if rb is not None:
                out["total_gb"] = round(float(rb) / (1024.0 ** 3), 2)
                out["available"] = True
            if st.get("current_remaining_mb") is not None:
                out["remaining_mb"] = round(float(st.get("current_remaining_mb")), 1)
            if st.get("total_refills") is not None:
                out["total_refills"] = int(st.get("total_refills"))
            if st.get("refills_today") is not None:
                out["refills_today"] = int(st.get("refills_today"))
            mtime = os.path.getmtime(GIGACUBE_STATE_FILE)
            out["updated_at"] = datetime.fromtimestamp(mtime).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        pass
    return out

def auto_capture_checkin_internet(entry):
    """Silently record GigaCube total GB as start reading on a guest's first check-in."""
    gc = read_gigacube_live()
    if not gc.get("available") or gc.get("total_gb") is None:
        return
    bid = str(entry.get("booking_id") or ("PIN-" + str(entry.get("pin", "")))).strip()
    if not bid:
        return
    cdata = load_consumption()
    rec = cdata["readings"].get(bid) or {
        "booking_id": bid,
        "guest_name": entry.get("name", "Gast"),
        "valid_from": entry.get("valid_from", ""),
        "valid_until": entry.get("valid_until", ""),
        "start": {},
        "end": {},
        "note": ""
    }
    start = rec.setdefault("start", {})
    if start.get("internet_gb") is None:
        start["internet_gb"] = gc["total_gb"]
        start["internet_auto"] = True
        if not start.get("recorded_at"):
            start["recorded_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        cdata["readings"][bid] = rec
        save_consumption(cdata)

def compute_stay_metrics(entry, rec, tariffs, gigacube_live=None):
    now = datetime.now()
    vf = entry.get("valid_from", "")
    vu = entry.get("valid_until", "")
    nights = 1
    status = "planned"
    try:
        d1 = parse_iso(vf)
        d2 = parse_iso(vu)
        nights = max(1, (d2.date() - d1.date()).days)
        if d1 <= now <= d2:
            status = "active"
        elif now > d2:
            status = "completed"
        else:
            status = "planned"
    except Exception:
        pass

    start = (rec or {}).get("start") or {}
    end = (rec or {}).get("end") or {}

    def diff_metric(key, live_fallback=None):
        s_val = _to_float_or_none(start.get(key))
        e_val = _to_float_or_none(end.get(key))
        is_live = False
        if e_val is None and live_fallback is not None and s_val is not None and status == "active":
            e_val = live_fallback
            is_live = True
        if s_val is not None and e_val is not None:
            delta = round(e_val - s_val, 3)
            if delta < 0:
                delta = 0.0
            return delta, is_live
        return None, False

    cold_used, _ = diff_metric("cold_water")
    warm_used, _ = diff_metric("warm_water")
    heat_used, _ = diff_metric("heat")
    live_gb = (gigacube_live or {}).get("total_gb") if status == "active" else None
    net_used, net_is_live = diff_metric("internet_gb", live_fallback=live_gb)

    c_rate = float(tariffs.get("cold_water_eur", DEFAULT_TARIFFS["cold_water_eur"]) or 0.0)
    w_rate = float(tariffs.get("warm_water_eur", DEFAULT_TARIFFS["warm_water_eur"]) or 0.0)
    h_rate = float(tariffs.get("heat_eur", DEFAULT_TARIFFS["heat_eur"]) or 0.0)
    n_rate = float(tariffs.get("internet_eur", DEFAULT_TARIFFS["internet_eur"]) or 0.0)

    cost_cold = round(cold_used * c_rate, 2) if cold_used is not None else None
    cost_warm = round(warm_used * w_rate, 2) if warm_used is not None else None
    cost_heat = round(heat_used * h_rate, 2) if heat_used is not None else None
    cost_net = round(net_used * n_rate, 2) if (net_used is not None and n_rate > 0) else (0.0 if net_used is not None else None)

    cost_parts = [x for x in (cost_cold, cost_warm, cost_heat, cost_net) if x is not None]
    total_cost = round(sum(cost_parts), 2) if cost_parts else None
    cost_per_night = round(total_cost / float(nights), 2) if total_cost is not None else None

    water_total = None
    if cold_used is not None or warm_used is not None:
        water_total = round((cold_used or 0.0) + (warm_used or 0.0), 3)

    return {
        "booking_id": str(entry.get("booking_id") or ("PIN-" + str(entry.get("pin", "")))),
        "guest_name": entry.get("name", "Gast"),
        "salutation": entry.get("salutation", "auto"),
        "valid_from": vf,
        "valid_until": vu,
        "checked_in_at": entry.get("checked_in_at"),
        "nights": nights,
        "status": status,
        "start": start,
        "end": end,
        "note": (rec or {}).get("note", ""),
        "usage": {
            "cold_water": cold_used,
            "warm_water": warm_used,
            "water_total": water_total,
            "heat": heat_used,
            "internet_gb": net_used,
            "internet_is_live": net_is_live
        },
        "per_night": {
            "cold_water": round(cold_used / float(nights), 3) if cold_used is not None else None,
            "warm_water": round(warm_used / float(nights), 3) if warm_used is not None else None,
            "water_total": round(water_total / float(nights), 3) if water_total is not None else None,
            "heat": round(heat_used / float(nights), 2) if heat_used is not None else None,
            "internet_gb": round(net_used / float(nights), 2) if net_used is not None else None
        },
        "costs": {
            "cold_water": cost_cold,
            "warm_water": cost_warm,
            "heat": cost_heat,
            "internet": cost_net,
            "total": total_cost,
            "per_night": cost_per_night
        }
    }

def ensure_ical_token(data=None):
    own_load = (data is None)
    if own_load:
        data = load_data()
    settings = data.setdefault("settings", {})
    tok = str(settings.get("ical_token", "")).strip()
    if len(tok) < 16:
        tok = binascii.hexlify(os.urandom(16)).decode("ascii")
        settings["ical_token"] = tok
        try:
            save_data(data)
        except Exception:
            pass
    return tok

def log_access(ip, pin, guest, door, success, message):
    logs = []
    if os.path.exists(LOG_FILE):
        try:
            with open(LOG_FILE, "r", encoding="utf-8") as f:
                logs = json.load(f)
        except Exception:
            logs = []
    logs.append({
        "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "ip": ip,
        "pin": pin[:2] + "***" if len(pin) > 2 else "***",
        "guest": guest or "Unbekannt",
        "door": door,
        "success": success,
        "message": message
    })
    if len(logs) > 500:
        logs = logs[-500:]
    try:
        with open(LOG_FILE, "w", encoding="utf-8") as f:
            json.dump(logs, f, indent=2, ensure_ascii=False)
    except Exception:
        pass

def check_rate_limit(ip, max_attempts=5, lockout_minutes=10):
    rates = {}
    if os.path.exists(RATE_FILE):
        try:
            with open(RATE_FILE, "r", encoding="utf-8") as f:
                rates = json.load(f)
        except Exception:
            rates = {}
    now = time.time()
    if ip in rates:
        entry = rates[ip]
        if entry.get("locked_until", 0) > now:
            rem = int((entry["locked_until"] - now) // 60) + 1
            return False, "Zu viele Fehlversuche. Gesperrt für {0} Minute(n). Bitte Falko anrufen (+49 152 53453390).".format(rem)
    return True, ""

def record_attempt(ip, success, max_attempts=5, lockout_minutes=10):
    rates = {}
    if os.path.exists(RATE_FILE):
        try:
            with open(RATE_FILE, "r", encoding="utf-8") as f:
                rates = json.load(f)
        except Exception:
            rates = {}
    now = time.time()
    if success:
        rates.pop(ip, None)
    else:
        if ip not in rates:
            rates[ip] = {"attempts": 1, "first": now, "locked_until": 0}
        else:
            rates[ip]["attempts"] += 1
        if rates[ip]["attempts"] >= max_attempts:
            rates[ip]["locked_until"] = now + (lockout_minutes * 60)
    try:
        with open(RATE_FILE, "w", encoding="utf-8") as f:
            json.dump(rates, f)
    except Exception:
        pass

def find_pin(pin_code, pins, settings):
    now = datetime.now()
    grace_before = timedelta(minutes=settings.get("grace_period_minutes_before", 0))
    grace_after = timedelta(minutes=settings.get("grace_period_minutes_after", 60))

    matching_entries = []
    for p in pins:
        if str(p.get("pin", "")).strip() == str(pin_code).strip() and p.get("active", True):
            try:
                valid_from = parse_iso(p.get("valid_from")) - grace_before
                valid_until = parse_iso(p.get("valid_until")) + grace_after
                matching_entries.append((p, valid_from, valid_until))
            except Exception:
                continue

    if not matching_entries:
        return False, None, "not_found"

    # 1. Check if any matching entry is CURRENTLY active
    for p, v_from, v_until in matching_entries:
        if v_from <= now <= v_until:
            return True, p, "active"

    # 2. Check future bookings (closest upcoming first)
    future_entries = [(p, v_from, v_until) for (p, v_from, v_until) in matching_entries if now < v_from]
    if future_entries:
        future_entries.sort(key=lambda x: x[1])
        return False, future_entries[0][0], "future"

    # 3. All matching bookings are expired (most recently ended)
    expired_entries = [(p, v_from, v_until) for (p, v_from, v_until) in matching_entries if now > v_until]
    if expired_entries:
        expired_entries.sort(key=lambda x: x[2], reverse=True)
        return False, expired_entries[0][0], "expired"

    return False, None, "not_found"

def trigger_door(door, settings):
    # 1. Try direct hardware GPIO script
    script = "/opt/fhem/door.sh" if door == "haustuer" else "/opt/fhem/wohnungstuer.sh"
    if os.path.exists(script):
        try:
            subprocess.Popen(["sudo", script])
            return True, "Relay geschaltet"
        except Exception as e:
            pass

    # 2. Try FHEM on port 8086 or 8083
    cmd = "set%20Tuer%20on" if door == "haustuer" else "set%20Wohnungstuer%20on"
    urls = [
        "http://127.0.0.1:{0}".format(FHEM_PORT),
        "http://127.0.0.1:8084",
        "http://127.0.0.1:8085"
    ]
    user = settings.get("fhem_user", "admin")
    password = settings.get("fhem_pass", "octasias")

    import base64
    auth_str = "{0}:{1}".format(user, password)
    auth_header = "Basic " + base64.b64encode(auth_str.encode()).decode()

    for base_url in urls:
        target_url = "{0}/fhem?cmd={1}&room=all&XHR=1".format(base_url, cmd)
        try:
            req = urllib.request.Request(target_url, headers={"Authorization": auth_header})
            with urllib.request.urlopen(req, timeout=3) as resp:
                if resp.status == 200:
                    return True, "FHEM OK"
        except Exception:
            continue
    return False, "Fehler beim Auslösen der Tür"

def send_wol_magic_packet(mac_address, ip_hint=""):
    if not mac_address:
        return False, "Keine TV MAC-Adresse konfiguriert"
    clean_mac = re.sub(r"[^0-9A-Fa-f]", "", str(mac_address))
    if len(clean_mac) != 12:
        return False, "Ungültige MAC-Adresse: {0}".format(mac_address)
    try:
        mac_bytes = bytes.fromhex(clean_mac)
    except Exception:
        return False, "MAC-Konvertierungsfehler"
    magic_packet = (b"\xff" * 6) + (mac_bytes * 16)

    targets = ["255.255.255.255", "192.168.8.255", "192.168.178.255", "192.168.1.255"]
    if ip_hint and "." in str(ip_hint):
        parts = str(ip_hint).strip().split(".")
        if len(parts) == 4:
            sub_bcast = "{0}.{1}.{2}.255".format(parts[0], parts[1], parts[2])
            if sub_bcast not in targets:
                targets.insert(0, sub_bcast)
            targets.append(str(ip_hint).strip())

    sent = 0
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.settimeout(1.0)
        for host in targets:
            for port in (9, 7, 2304):
                try:
                    sock.sendto(magic_packet, (host, port))
                    sent += 1
                except Exception:
                    pass
        sock.close()
    except Exception as e:
        return False, str(e)
    return (sent > 0), "Wake-on-LAN Magic Packet gesendet ({0} Pakete an {1})".format(sent, mac_address)

def read_arp_table():
    entries = {}
    if os.path.exists("/proc/net/arp"):
        try:
            with open("/proc/net/arp", "r", encoding="utf-8") as f:
                for line in f.read().splitlines()[1:]:
                    cols = line.split()
                    if len(cols) >= 4 and cols[3] != "00:00:00:00:00:00":
                        entries[cols[0]] = cols[3].upper()
        except Exception:
            pass
    return entries

def probe_samsung_tv_ip(ip_addr, timeout=1.0):
    url = "http://{0}:8001/api/v2/".format(ip_addr)
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "StayInLeipzig-AutoCheckin/1.0"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="ignore")
            info = json.loads(raw)
            dev = info.get("device", {})
            mac = dev.get("wifiMac") or dev.get("mac") or ""
            name = dev.get("name") or info.get("name") or dev.get("modelName") or "Samsung Smart TV"
            name = html_lib.unescape(str(name))
            model = dev.get("modelName") or ""
            power_state = str(dev.get("PowerState") or "").strip().lower()
            return {"ip": ip_addr, "mac": mac.upper(), "name": name, "model": model, "power_state": power_state}
    except Exception:
        return None

def discover_samsung_tv():
    arp = read_arp_table()
    candidate_ips = list(arp.keys())
    data = load_data()
    settings = data.get("settings", {})
    saved_ip = str(settings.get("tv_ip", "")).strip()
    if saved_ip and saved_ip not in candidate_ips:
        candidate_ips.insert(0, saved_ip)

    # Probe ARP candidates first
    for ip_addr in candidate_ips:
        res = probe_samsung_tv_ip(ip_addr, timeout=1.0)
        if res:
            if not res.get("mac") and ip_addr in arp:
                res["mac"] = arp[ip_addr]
            return res

    # Fast parallel scan of common GigaCube subnet 192.168.8.x
    found = []
    lock = threading.Lock()
    def worker(ip_list):
        for ip_addr in ip_list:
            if found:
                return
            r = probe_samsung_tv_ip(ip_addr, timeout=0.65)
            if r:
                with lock:
                    found.append(r)
                return

    subnet_ips = ["192.168.8.{0}".format(i) for i in range(100, 255)] + ["192.168.8.{0}".format(i) for i in range(2, 100)]
    threads = []
    chunk_size = 16
    for idx in range(0, len(subnet_ips), chunk_size):
        t = threading.Thread(target=worker, args=(subnet_ips[idx:idx + chunk_size],))
        t.daemon = True
        threads.append(t)
        t.start()
    for t in threads:
        t.join(timeout=2.5)

    if found:
        res = found[0]
        arp_now = read_arp_table()
        if not res.get("mac") and res["ip"] in arp_now:
            res["mac"] = arp_now[res["ip"]]
        return res
    return None

def is_guest_booking(entry):
    if not isinstance(entry, dict) or not entry.get("active", True):
        return False
    role = str(entry.get("role", "")).strip().lower()
    name = str(entry.get("name", "")).strip().lower()
    if role in ("admin", "administrator", "master", "owner", "host"):
        return False
    if entry.get("is_master") or entry.get("is_admin"):
        return False
    return bool(name) and not re.match(
        r"^(?:master(?:[\s_-]?(?:login|pin))?|admin(?:istrator)?|gastgeber)(?:$|[\s:_-])",
        name
    )

_GENDER_DETECTOR = None
_GENDER_DETECTOR_TRIED = False

def get_gender_detector():
    global _GENDER_DETECTOR, _GENDER_DETECTOR_TRIED
    if not _GENDER_DETECTOR_TRIED:
        _GENDER_DETECTOR_TRIED = True
        try:
            import gender_guesser.detector as gd
            _GENDER_DETECTOR = gd.Detector(case_sensitive=False)
        except Exception:
            _GENDER_DETECTOR = None
    return _GENDER_DETECTOR

def resolve_guest_salutation(raw_name, manual_salutation="auto"):
    """Resolve ('herr'|'frau'|'firma'|'familie'|'neutral', clean_full_name, source) using offline gender-guesser."""
    name = re.sub(r"\s+", " ", str(raw_name or "").strip())
    if not name:
        return "neutral", "", "empty"

    # Strip explicit leading salutation if already typed into the name field
    prefix_sal = None
    clean = name
    prefix_patterns = (
        ("herr", r"^(?:herr|hr\.?|mr\.?)\s+(.+)$"),
        ("frau", r"^(?:frau|fr\.?|mrs\.?|ms\.?)\s+(.+)$"),
        ("familie", r"^(?:familie|fam\.?)\s+(.+)$"),
        ("firma", r"^(?:firma|fa\.?|company)\s+(.+)$"),
    )
    for sal_key, pat in prefix_patterns:
        m = re.match(pat, name, re.I)
        if m:
            prefix_sal = sal_key
            clean = m.group(1).strip()
            break

    man = str(manual_salutation or "auto").strip().lower()
    if man in ("herr", "frau", "firma", "familie", "neutral"):
        return man, clean, "manual"

    if prefix_sal:
        return prefix_sal, clean, "prefix"

    # Company / business detection
    if re.search(
        r"\b(?:gmbh|ug|ag|kg|ohg|gbr|e\.v\.|e\.k\.|ltd\.?|llc|inc\.?|corp\.?|s\.a\.|s\.l\.|srl|b\.v\.|"
        r"sp\.\s*z\s*o\.o\.|bau|montage|service|transport|logistik|technik|consulting|studio|team|elektro|sanitär)\b",
        clean,
        re.I
    ):
        return "firma", clean, "company"

    # Couples / multiple guests (e.g. "Max & Anna Müller", "Anna und Peter")
    if re.search(r"(?:\s+(?:&|\+|und|and|/)\s+)", clean, re.I):
        return "neutral", clean, "multi"

    # Strip academic titles only for first-name lookup (keep them in displayed full name!)
    lookup_str = re.sub(r"^(?:(?:prof\.?|dr\.?|dipl\.-ing\.?|ing\.?|mag\.?)\s+)+", "", clean, flags=re.I).strip()
    tokens = [re.sub(r"[^A-Za-zÀ-ÖØ-öø-ÿĀ-žА-яЁёІіЇїЄєҐґ-]", "", t) for t in lookup_str.split()]
    tokens = [t for t in tokens if len(t) >= 2]

    # Single-word names are usually surnames (e.g. "Strangfeld", "Sonne") -> avoid guessing Herr/Frau
    if len(tokens) < 2:
        return "neutral", clean, "single_word"

    det = get_gender_detector()
    if det is None:
        return "neutral", clean, "no_detector"

    # Try first name (and sub-part if hyphenated like Hans-Peter / Anna-Lena), then middle name if 3+ words
    candidates = [tokens[0]]
    if "-" in tokens[0]:
        candidates.extend([part for part in tokens[0].split("-") if len(part) >= 2])
    if len(tokens) >= 3:
        candidates.append(tokens[1])

    for cand in candidates:
        g_de = det.get_gender(cand, "germany")
        if g_de in ("female", "mostly_female"):
            return "frau", clean, "gender-guesser"
        if g_de in ("male", "mostly_male"):
            return "herr", clean, "gender-guesser"
        g_intl = det.get_gender(cand)
        if g_intl in ("female", "mostly_female"):
            return "frau", clean, "gender-guesser"
        if g_intl in ("male", "mostly_male"):
            return "herr", clean, "gender-guesser"

    return "neutral", clean, "unknown"

def format_german_greeting(salutation_key, clean_name):
    if not clean_name:
        return "Willkommen in Leipzig"
    if salutation_key == "herr":
        return "Hallo Herr " + clean_name
    if salutation_key == "frau":
        return "Hallo Frau " + clean_name
    if salutation_key == "firma":
        return "Hallo Firma " + clean_name
    if salutation_key == "familie":
        return "Hallo Familie " + clean_name
    return "Hallo " + clean_name

def _ws_recv_exact(sock, buf, n):
    while len(buf) < n:
        chunk = sock.recv(max(4096, n - len(buf)))
        if not chunk:
            raise EOFError("WebSocket closed")
        buf.extend(chunk)
    out = bytes(buf[:n])
    del buf[:n]
    return out

def _ws_send_frame(sock, opcode, payload_bytes):
    n = len(payload_bytes)
    first = 0x80 | (opcode & 0x0F)
    if n < 126:
        header = struct.pack("!BB", first, 0x80 | n)
    elif n < 65536:
        header = struct.pack("!BBH", first, 0x80 | 126, n)
    else:
        header = struct.pack("!BBQ", first, 0x80 | 127, n)
    mask = os.urandom(4)
    masked = bytes(bytearray(b ^ mask[i & 3] for i, b in enumerate(payload_bytes)))
    sock.sendall(header + mask + masked)

def _ws_read_text_message(sock, buf):
    while True:
        hdr = _ws_recv_exact(sock, buf, 2)
        opcode = hdr[0] & 0x0F
        is_masked = bool(hdr[1] & 0x80)
        length = hdr[1] & 0x7F
        if length == 126:
            length = struct.unpack("!H", _ws_recv_exact(sock, buf, 2))[0]
        elif length == 127:
            length = struct.unpack("!Q", _ws_recv_exact(sock, buf, 8))[0]
        mask = _ws_recv_exact(sock, buf, 4) if is_masked else None
        payload = _ws_recv_exact(sock, buf, length) if length else b""
        if mask:
            payload = bytes(bytearray(b ^ mask[i & 3] for i, b in enumerate(payload)))
        if opcode == 0x09:  # PING -> PONG
            _ws_send_frame(sock, 0x0A, payload)
            continue
        if opcode == 0x08:  # CLOSE
            return None
        if opcode == 0x01:  # TEXT
            return payload.decode("utf-8", errors="ignore")

def samsung_ws_request(tv_ip, token="", app_url=None, key_code=None, timeout=6.0):
    """Pure Python 3.5+ RFC 6455 WSS client for Samsung Tizen TV port 8002."""
    if not tv_ip:
        return False, "", "Keine TV-IP"
    client_name = base64.b64encode(b"StayInLeipzig").decode("ascii")
    path = "/api/v2/channels/samsung.remote.control?name={0}".format(urllib.parse.quote(client_name))
    if token:
        path += "&token={0}".format(urllib.parse.quote(str(token)))

    ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
    req_lines = [
        "GET {0} HTTP/1.1".format(path),
        "Host: {0}:8002".format(tv_ip),
        "Upgrade: websocket",
        "Connection: Upgrade",
        "Sec-WebSocket-Key: {0}".format(ws_key),
        "Sec-WebSocket-Version: 13",
        "", ""
    ]
    raw_sock = None
    sock = None
    try:
        raw_sock = socket.create_connection((tv_ip, 8002), timeout=min(timeout, 5.0))
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        sock = ctx.wrap_socket(raw_sock, server_hostname=tv_ip)
        sock.settimeout(timeout)
        sock.sendall("\r\n".join(req_lines).encode("ascii"))

        buf = bytearray()
        while b"\r\n\r\n" not in buf:
            chunk = sock.recv(4096)
            if not chunk:
                return False, "", "Handshake fehlgeschlagen"
            buf.extend(chunk)
        sep = buf.index(b"\r\n\r\n")
        status_line = bytes(buf[:sep]).split(b"\r\n", 1)[0].decode("ascii", errors="ignore")
        del buf[:sep + 4]
        if "101" not in status_line:
            return False, "", "WS abgelehnt: " + status_line

        deadline = time.time() + timeout
        connected = False
        new_token = str(token or "")
        while time.time() < deadline:
            remaining = max(0.5, deadline - time.time())
            sock.settimeout(remaining)
            try:
                msg_text = _ws_read_text_message(sock, buf)
            except socket.timeout:
                return False, new_token, "Zeitüberschreitung beim Warten auf TV-Freigabe"
            if msg_text is None:
                return False, new_token, "TV hat Verbindung geschlossen"
            try:
                msg = json.loads(msg_text)
            except Exception:
                continue
            ev = msg.get("event", "")
            if ev == "ms.channel.connect":
                tok = (msg.get("data") or {}).get("token")
                if tok:
                    new_token = str(tok)
                connected = True
                break
            if ev == "ms.channel.timeOut":
                return False, new_token, "TV-Freigabe nicht rechtzeitig bestätigt"
            if ev == "ms.channel.unauthorized":
                # During pairing, Samsung may emit unauthorized before user accepts or if denied
                if token:
                    return False, "", "TV-Token abgelaufen/abgelehnt – bitte neu koppeln"
                continue

        if not connected:
            return False, new_token, "Keine TV-Verbindung erhalten"

        if key_code:
            key_cmd = {
                "method": "ms.remote.control",
                "params": {
                    "Cmd": "Click",
                    "DataOfCmd": str(key_code),
                    "Option": "false",
                    "TypeOfRemote": "SendRemoteKey"
                }
            }
            _ws_send_frame(sock, 0x01, json.dumps(key_cmd).encode("utf-8"))
            time.sleep(0.6)

        if app_url:
            for app_id, action_type in (
                ("3202010022079", "DEEP_LINK"),
                ("org.tizen.browser", "NATIVE_LAUNCH")
            ):
                cmd = {
                    "method": "ms.channel.emit",
                    "params": {
                        "event": "ed.apps.launch",
                        "to": "host",
                        "data": {
                            "appId": app_id,
                            "action_type": action_type,
                            "metaTag": app_url
                        }
                    }
                }
                _ws_send_frame(sock, 0x01, json.dumps(cmd).encode("utf-8"))
                time.sleep(1.8)
                try:
                    st_url = "http://{0}:8001/api/v2/applications/3202010022079".format(tv_ip)
                    with urllib.request.urlopen(st_url, timeout=1.5) as resp:
                        if json.loads(resp.read().decode("utf-8", "ignore")).get("visible"):
                            break
                except Exception:
                    pass
        try:
            _ws_send_frame(sock, 0x08, b"")
        except Exception:
            pass
        return True, new_token, "OK"
    except Exception as e:
        return False, "", str(e)
    finally:
        for s in (sock, raw_sock):
            if s is not None:
                try:
                    s.close()
                except Exception:
                    pass

def launch_samsung_tv_welcome(tv_ip, guest_pin="", settings=None):
    settings = settings or {}
    # Clean URL without PIN: tv.html automatically polls api.php?action=tv_status every 12s
    welcome_url = "https://checkin.stayinleipzig.de/tv.html"

    if not tv_ip:
        tv_ip = DEFAULT_TV_IP

    browser_status_url = "http://{0}:8001/api/v2/applications/3202010022079".format(tv_ip)

    def browser_visible():
        try:
            with urllib.request.urlopen(browser_status_url, timeout=2.0) as resp:
                return bool(json.loads(resp.read().decode("utf-8", "ignore")).get("visible"))
        except Exception:
            return False

    # 1. Preferred: paired Samsung WSS (port 8002) -> ed.apps.launch opens welcome_url directly
    ws_token = str(settings.get("tv_ws_token", "")).strip()
    if ws_token:
        for ws_attempt in range(2):
            ok_ws, new_tok, ws_msg = samsung_ws_request(tv_ip, token=ws_token, app_url=welcome_url, timeout=7.0)
            if new_tok and new_tok != ws_token:
                ws_token = new_tok
                try:
                    d = load_data()
                    d.setdefault("settings", {})["tv_ws_token"] = new_tok
                    save_data(d)
                except Exception:
                    pass
            if ok_ws:
                time.sleep(2.5)
                if browser_visible():
                    return True, "Browser mit Direkt-URL per WebSocket gestartet"
            if ws_attempt == 0:
                time.sleep(2.5)

    # 2. Fallback: REST port 8001 empty POST brings Samsung Browser to foreground (opens Browser homepage)
    for attempt in range(4):
        for app_id in ("3202010022079", "org.tizen.browser"):
            try:
                api_url = "http://{0}:8001/api/v2/applications/{1}".format(tv_ip, app_id)
                req = urllib.request.Request(api_url, data=b"", method="POST")
                with urllib.request.urlopen(req, timeout=2.0) as resp:
                    if resp.status in (200, 201):
                        break
            except Exception:
                pass
        time.sleep(2.5)
        if browser_visible():
            if ws_token:
                return True, "Browser-Startseite via REST geöffnet (WS-Fallback)"
            return True, "Browser-Startseite via REST geöffnet (für Direkt-URL TV einmalig im Admin koppeln)"
    return False, "Browser konnte nicht geöffnet werden (TV evtl. noch im Standby)"

def wake_and_greet_tv_async(entry, door="haustuer", manual=False):
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    guest_name = (entry or {}).get("name", "Gast")
    guest_pin = str((entry or {}).get("pin", ""))
    salutation = (entry or {}).get("salutation", "auto")

    # Never overwrite tv_last_guest with Admin / Master Falko entries
    if is_guest_booking(entry) or (manual and not re.match(r"^(?:master|admin)", str(guest_name).strip(), re.I)):
        data = load_data()
        settings = data.get("settings", {})
        settings["tv_last_guest"] = {
            "name": guest_name,
            "salutation": salutation,
            "pin": guest_pin,
            "valid_from": (entry or {}).get("valid_from", ""),
            "valid_until": (entry or {}).get("valid_until", ""),
            "woke_at": now_str,
            "door": door
        }
        data["settings"] = settings
        save_data(data)

    def bg_task():
        try:
            d = load_data()
            st = d.get("settings", {})
            tv_mac = str(st.get("tv_mac", "")).strip() or DEFAULT_TV_MACS[0]
            tv_ip = str(st.get("tv_ip", "")).strip() or DEFAULT_TV_IP
            ws_token = str(st.get("tv_ws_token", "")).strip()

            mac_list = []
            for m in [tv_mac] + list(DEFAULT_TV_MACS):
                if m and m not in mac_list:
                    mac_list.append(m)

            # Send Wake-on-LAN bursts while guest walks upstairs from Haustür
            wol_msg = "Wake-on-LAN gesendet"
            for delay_sec in (0, 2, 4):
                if delay_sec > 0:
                    time.sleep(delay_sec)
                for mac_addr in mac_list:
                    ok_w, msg_w = send_wol_magic_packet(mac_addr, tv_ip)
                    if ok_w and wol_msg == "Wake-on-LAN gesendet":
                        wol_msg = msg_w

            # Wait dynamically until TV truly reaches PowerState == 'on' (up to ~40s).
            # Samsung Crystal UHD often answers port 8001 with PowerState='standby' while still asleep!
            disc = None
            last_power = "unreachable"
            sent_ws_power = False
            for attempt in range(16):
                time.sleep(2.5)
                cand = probe_samsung_tv_ip(tv_ip, timeout=1.5)
                if not cand and attempt in (2, 6, 11):
                    cand = discover_samsung_tv()
                    if cand and cand.get("ip"):
                        tv_ip = cand["ip"]
                if cand:
                    disc = cand
                    pstate = str(cand.get("power_state") or "").strip().lower()
                    last_power = pstate or "unknown"
                    # Truly awake if PowerState is 'on' (or omitted by older models)
                    if pstate in ("on", ""):
                        break
                    # Still in standby/off: re-send WOL packets and optionally KEY_POWER via paired WS
                    if attempt % 2 == 0:
                        for mac_addr in mac_list:
                            send_wol_magic_packet(mac_addr, tv_ip)
                    if ws_token and not sent_ws_power and attempt >= 2:
                        sent_ws_power = True
                        samsung_ws_request(tv_ip, token=ws_token, key_code="KEY_POWER", timeout=4.0)
                else:
                    if attempt % 3 == 0:
                        for mac_addr in mac_list:
                            send_wol_magic_packet(mac_addr, tv_ip)

            if disc and disc.get("ip"):
                tv_ip = disc["ip"]
                d = load_data()
                st = d.get("settings", {})
                st["tv_ip"] = tv_ip
                if disc.get("mac"):
                    st["tv_mac"] = disc["mac"]
                if disc.get("name"):
                    st["tv_name"] = disc["name"]
                d["settings"] = st
                save_data(d)
                time.sleep(2.5)  # Let Tizen app launcher finish initializing after PowerState='on'

            ok_launch, launch_msg = launch_samsung_tv_welcome(tv_ip, guest_pin=guest_pin, settings=st)
            trig = "Manuell (Admin)" if manual else "Erster Gast-Check-in"
            log_access("127.0.0.1", guest_pin or "TV", guest_name, "tv", ok_launch,
                       "Smart-TV ({0}, Power={1}): {2} | {3}".format(trig, last_power, wol_msg, launch_msg))
        except Exception as e:
            log_access("127.0.0.1", guest_pin or "TV", guest_name, "tv", False,
                       "Smart-TV Wake-Fehler: " + str(e))

    t = threading.Thread(target=bg_task)
    t.daemon = True
    t.start()

class CheckinHandler(http.server.SimpleHTTPRequestHandler):
    timeout = 15

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

    def do_OPTIONS(self):
        self.send_response(200)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("X-Robots-Tag", "noindex, nofollow, noarchive, nosnippet")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization, X-Requested-With")
        self.send_header("Access-Control-Max-Age", "86400")
        self.end_headers()

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        # 1. Proxy to FHEM
        if parsed.path.startswith("/fhem"):
            self.proxy_to_fhem()
            return

        # 1b. Clean robots.txt allowing calendar fetchers (Google Calendar / Gmail) on /kalender/
        if parsed.path == "/robots.txt":
            self.send_robots_txt(head_only=False)
            return

        # 1c. Live Calendar ICS Feeds (/kalender/<token>.ics, /kalender/gaeste-public.ics, /kalender/putzplan.ics)
        if parsed.path.startswith("/kalender/") or parsed.path in ("/buchungen.ics", "/putzplan.ics", "/buchungen_stayinleipzig.ics", "/putzplan_stayinleipzig.ics"):
            self.route_calendar_path(parsed, head_only=False)
            return

        # 2. API Routes
        if parsed.path in ("/api.php", "/api/verify"):
            self.handle_verify(parsed)
        elif parsed.path in ("/api/admin_list",):
            self.handle_admin_list(parsed)
        elif parsed.path in ("/", "/mechler", "/mechler/"):
            self.path = "/index.html"
            super().do_GET()
        elif parsed.path in ("/tv", "/tv/", "/tv.html"):
            self.path = "/tv.html"
            super().do_GET()
        elif parsed.path in ("/gastgeber", "/gastgeber/", "/gastgeber.html"):
            self.path = "/gastgeber.html"
            super().do_GET()
        elif parsed.path in ("/admin", "/admin/", "/admin.html", "/admin.php"):
            qs_dict = urllib.parse.parse_qs(parsed.query)
            if qs_dict.get("code") or qs_dict.get("pin"):
                safe_query = parsed.query.replace("\r", "").replace("\n", "")
                self.send_response(302)
                self.send_header("Location", "/?" + safe_query)
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                return
            self.path = "/admin.html"
            super().do_GET()
        else:
            if not self.is_public_static(parsed.path):
                self.send_error(404, "Not Found")
                return
            super().do_GET()

    PUBLIC_EXTENSIONS = (".html", ".m3u", ".css", ".js", ".png", ".jpg", ".jpeg", ".gif",
                         ".svg", ".ico", ".webp", ".woff", ".woff2", ".txt", ".webmanifest")

    def send_robots_txt(self, head_only=False):
        body = (
            "User-agent: *\n"
            "Allow: /kalender/\n"
            "Allow: /api.php\n"
            "Disallow: /fhem\n"
            "Disallow: /admin\n"
            "Disallow: /gastgeber\n"
        ).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "public, max-age=3600")
        self.end_headers()
        if not head_only:
            self.wfile.write(body)

    def route_calendar_path(self, parsed, head_only=False):
        path = parsed.path
        if path in ("/kalender/putzplan.ics", "/putzplan.ics"):
            self.handle_cleaning_ical(parsed, head_only=head_only, public_safe=False)
            return
        if path in ("/kalender/putzplan-public.ics", "/putzplan_stayinleipzig.ics"):
            self.handle_cleaning_ical(parsed, head_only=head_only, public_safe=True)
            return
        if path in ("/kalender/gaeste-public.ics", "/buchungen_stayinleipzig.ics"):
            self.handle_ical(parsed, head_only=head_only, public_safe=True)
            return
        if path in ("/kalender/buchungen.ics", "/buchungen.ics"):
            self.handle_ical(parsed, head_only=head_only)
            return
        m = re.match(r"^/kalender/([A-Za-z0-9_-]+?)(-ganztags)?\.ics$", path)
        if m:
            tok = m.group(1)
            allday = bool(m.group(2))
            self.handle_ical(parsed, head_only=head_only, token_override=tok, allday_override=allday)
            return
        self.send_error(404, "Not Found")

    def do_HEAD(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/robots.txt":
            self.send_robots_txt(head_only=True)
            return
        if parsed.path.startswith("/kalender/") or parsed.path in ("/buchungen.ics", "/putzplan.ics", "/buchungen_stayinleipzig.ics", "/putzplan_stayinleipzig.ics"):
            self.route_calendar_path(parsed, head_only=True)
            return
        if parsed.path == "/api.php":
            qs = urllib.parse.parse_qs(parsed.query)
            action = qs.get("action", [""])[0]
            if action == "ical":
                self.handle_ical(parsed, head_only=True)
                return
            if action == "cleaning_ical":
                self.handle_cleaning_ical(parsed, head_only=True)
                return
        if parsed.path in ("/", "/mechler", "/mechler/", "/tv", "/tv/", "/admin", "/admin/", "/gastgeber", "/gastgeber/"):
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            return
        if not self.is_public_static(parsed.path):
            self.send_error(404, "Not Found")
            return
        super().do_HEAD()

    def is_public_static(self, url_path):
        # Only serve whitelisted static assets - never pins.json, logs, server.py, backups
        try:
            clean = urllib.parse.unquote(url_path or "")
        except Exception:
            return False
        if not clean or clean.endswith("/"):
            return False
        segments = [s for s in clean.split("/") if s]
        if not segments:
            return False
        for s in segments:
            if s.startswith(".") or s.startswith("__") or s.startswith("backup") or s == "..":
                return False
        name = segments[-1].lower()
        if ".bak" in name:
            return False
        return name.endswith(self.PUBLIC_EXTENSIONS)

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path.startswith("/fhem"):
            self.proxy_to_fhem()
            return

        length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(length).decode("utf-8") if length > 0 else ""
        try:
            payload = json.loads(body) if body else {}
        except Exception:
            payload = dict(urllib.parse.parse_qsl(body))

        if parsed.path in ("/api.php", "/api/open"):
            qs_dict = urllib.parse.parse_qs(parsed.query)
            action = payload.get("action", qs_dict.get("action", ["open"])[0])
            if action == "verify":
                self.handle_verify_payload(payload)
            elif action == "admin_save_pin":
                self.handle_admin_save(payload)
            elif action == "admin_delete_pin":
                self.handle_admin_delete(payload)
            elif action == "admin_wake_tv":
                self.handle_admin_wake_tv(payload)
            elif action == "admin_pair_tv":
                self.handle_admin_pair_tv(payload)
            elif action == "admin_discover_tv":
                self.handle_admin_discover_tv(payload)
            elif action == "admin_tv_settings":
                self.handle_admin_tv_settings(payload)
            elif action == "tv_launch_app":
                self.handle_tv_launch_app(payload)
            elif action == "host_save_reading":
                self.handle_host_save_reading(payload)
            elif action == "host_save_month":
                self.handle_host_save_month(payload)
            elif action == "host_delete_month":
                self.handle_host_delete_month(payload)
            elif action == "host_save_tariffs":
                self.handle_host_save_tariffs(payload)
            elif action == "host_delete_reading":
                self.handle_host_delete_reading(payload)
            else:
                self.handle_open(payload)
        else:
            self.send_error(404, "Not Found")

    def proxy_to_fhem(self):
        target_url = "http://127.0.0.1:{0}".format(FHEM_PORT) + self.path
        req = urllib.request.Request(target_url)
        for k, v in self.headers.items():
            if k.lower() not in ("host", "content-length"):
                req.add_header(k, v)

        data = None
        if self.command == "POST":
            length = int(self.headers.get("Content-Length", 0))
            if length > 0:
                data = self.rfile.read(length)

        try:
            with urllib.request.urlopen(req, data=data, timeout=8) as resp:
                self.send_response(resp.status)
                for k, v in resp.headers.items():
                    if k.lower() not in ("transfer-encoding",):
                        self.send_header(k, v)
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                self.wfile.write(resp.read())
        except urllib.error.HTTPError as e:
            self.send_response(e.code)
            for k, v in e.headers.items():
                if k.lower() not in ("transfer-encoding",):
                    self.send_header(k, v)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(e.read())
        except Exception as e:
            self.send_json({"error": "FHEM Proxy Error: " + str(e)}, code=502)

    def send_json(self, data, code=200):
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization, X-Requested-With")
        self.end_headers()
        self.wfile.write(json.dumps(data, ensure_ascii=False).encode("utf-8"))

    def get_client_ip(self):
        cf_ip = self.headers.get("CF-Connecting-IP")
        if cf_ip: return cf_ip
        xf = self.headers.get("X-Forwarded-For")
        if xf: return xf.split(",")[0].strip()
        return self.client_address[0]

    def handle_verify(self, parsed):
        qs = urllib.parse.parse_qs(parsed.query)
        action = qs.get("action", ["verify"])[0]
        if action == "admin_list":
            self.handle_admin_list(parsed)
            return
        if action == "ical":
            self.handle_ical(parsed)
            return
        if action == "cleaning_ical":
            self.handle_cleaning_ical(parsed)
            return
        if action == "tv_status":
            self.handle_tv_status(parsed)
            return
        if action == "host_dashboard":
            self.handle_host_dashboard(parsed)
            return
        if action == "host_export_csv":
            self.handle_host_export_csv(parsed)
            return
        pin = qs.get("pin", [""])[0].strip()
        self.verify_pin_response(pin)

    def handle_verify_payload(self, payload):
        pin = payload.get("pin", "").strip()
        self.verify_pin_response(pin)

    def verify_pin_response(self, pin):
        ip = self.get_client_ip()
        data = load_data()
        settings = data.get("settings", {})
        pins = data.get("pins", [])
        valid, entry, status = find_pin(pin, pins, settings)

        if valid:
            log_access(ip, pin, entry.get("name", "Gast"), "verify", True, "PIN geprüft: Aktiv für " + str(entry.get("name", "Gast")))
            self.send_json({
                "success": True,
                "status": "active",
                "guest": entry.get("name", "Gast"),
                "valid_from": entry.get("valid_from"),
                "valid_until": entry.get("valid_until"),
                "message": "PIN gueltig"
            })
        else:
            msg = "Falscher PIN"
            if status == "future":
                msg = "Check-in ist erst ab {0} moeglich.".format(entry.get("valid_from") if entry else "")
            elif status == "expired":
                msg = "PIN ist abgelaufen (Check-out war {0}).".format(entry.get("valid_until") if entry else "")
            log_access(ip, pin, entry.get("name") if entry else "", "verify", False, "PIN Pruefung: " + msg)
            self.send_json({
                "success": False,
                "status": status,
                "error": msg,
                "valid_from": entry.get("valid_from") if entry else None,
                "valid_until": entry.get("valid_until") if entry else None
            })

    def handle_open(self, payload):
        ip = self.get_client_ip()
        data = load_data()
        settings = data.get("settings", {})
        pins = data.get("pins", [])

        allowed, rmsg = check_rate_limit(ip, settings.get("max_failed_attempts", 5), settings.get("lockout_minutes", 10))
        if not allowed:
            log_access(ip, payload.get("pin", ""), "", payload.get("door", ""), False, "Gesperrt wegen Rate-Limit")
            self.send_json({"success": False, "error": rmsg, "locked": True}, code=429)
            return

        pin = str(payload.get("pin", "")).strip()
        door = str(payload.get("door", "haustuer")).strip()

        valid, entry, status = find_pin(pin, pins, settings)
        if not valid:
            record_attempt(ip, False, settings.get("max_failed_attempts", 5), settings.get("lockout_minutes", 10))
            msg = "Falscher PIN!"
            if status == "future":
                msg = "Ihr PIN ist noch nicht aktiv (ab {0}).".format(entry.get("valid_from") if entry else "")
            elif status == "expired":
                msg = "Ihr PIN ist abgelaufen (Check-out war {0}).".format(entry.get("valid_until") if entry else "")
            log_access(ip, pin, entry.get("name") if entry else "", door, False, msg)
            self.send_json({
                "success": False,
                "error": msg,
                "status": status,
                "contact": "+4915253453390",
                "valid_from": entry.get("valid_from") if entry else None,
                "valid_until": entry.get("valid_until") if entry else None
            })
            return

        record_attempt(ip, True)
        ok, res_msg = trigger_door(door, settings)
        door_name = "Haustür" if door == "haustuer" else "Wohnungstür"
        seconds = settings.get("door_open_seconds_house", 10) if door == "haustuer" else settings.get("door_open_seconds_apt", 30)

        if ok:
            directions = ("Bitte immer kräftig gegen die Haustür drücken, wenn es summt! Danach bis ins Dachgeschoss laufen (Tür in der Mitte mit dem grauen Willkommen-Schild)."
                          if door == "haustuer" else "Bitte immer kräftig gegen die Wohnungstür drücken, wenn es summt. Herzlich Willkommen!")
            
            # Record check-in timestamp on first successful door open (match exact booking)
            now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            is_first = not entry.get("checked_in_at")
            is_guest = is_guest_booking(entry)
            already_woken = bool(entry.get("tv_woken_at") or entry.get("checked_in_at"))
            should_wake_tv = is_guest and is_first and (not already_woken) and (settings.get("tv_auto_wake", True) is not False)

            if is_first or should_wake_tv:
                data = load_data()
                target_bid = entry.get("booking_id")
                for p in data.get("pins", []):
                    matched = (target_bid and p.get("booking_id") == target_bid) or (
                        str(p.get("pin", "")).strip() == pin and p.get("valid_from") == entry.get("valid_from")
                    )
                    if matched:
                        if is_first:
                            p["checked_in_at"] = now_str
                            p["first_door"] = door_name
                        if should_wake_tv:
                            p["tv_woken_at"] = now_str
                        break
                save_data(data)

            log_msg = "{0} geöffnet".format(door_name) + (" (Erster Check-in)" if is_first else "")
            log_access(ip, pin, entry.get("name", "Gast"), door, True, log_msg)

            # Auto-capture GigaCube router GB on first guest check-in (fully guarded)
            try:
                if is_guest and is_first:
                    auto_capture_checkin_internet(entry)
            except Exception:
                pass

            # Auto Wake-on-LAN & TV Welcome ONLY ONCE per guest booking on first check-in
            # Never wakes on repeat door opens, never wakes on Master/Admin PIN, and never breaks check-in
            try:
                if should_wake_tv:
                    wake_and_greet_tv_async(entry, door=door, manual=False)
            except Exception as tv_err:
                try:
                    log_access("127.0.0.1", pin, entry.get("name", "Gast"), "tv", False, "Smart-TV Fehler: " + str(tv_err))
                except Exception:
                    pass

            self.send_json({
                "success": True,
                "door": door,
                "door_name": door_name,
                "seconds": seconds,
                "message": "{0} wurde entriegelt!".format(door_name),
                "directions": directions,
                "guest": entry.get("name", "Gast")
            })
        else:
            log_access(ip, pin, entry.get("name", "Gast"), door, False, "Fehler Türsteuerung: " + res_msg)
            self.send_json({"success": False, "error": "Türsteuerung nicht erreichbar. Bitte Falko anrufen (+49 152 53453390).", "contact": "+4915253453390"})

    @staticmethod
    def fold_ical(line, max_len=75):
        enc = line.encode("utf-8")
        if len(enc) <= max_len:
            return enc + b"\r\n"
        parts = []
        idx = 0
        first = True
        while idx < len(enc):
            limit = max_len if first else (max_len - 1)
            end = min(idx + limit, len(enc))
            while end < len(enc) and (enc[end] & 0xC0) == 0x80:
                end -= 1
            chunk = enc[idx:end]
            if first:
                parts.append(chunk)
                first = False
            else:
                parts.append(b" " + chunk)
            idx = end
        return b"\r\n".join(parts) + b"\r\n"

    @staticmethod
    def escape_ical(text):
        if not text: return ""
        t = str(text).replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,")
        return t.replace("\r\n", "\\n").replace("\n", "\\n").replace("\r", "\\n")

    def handle_ical(self, parsed, head_only=False, token_override=None, allday_override=False, public_safe=False):
        qs = urllib.parse.parse_qs(parsed.query)
        admin_pin = qs.get("admin_pin", [""])[0].strip()
        req_token = (token_override or qs.get("token", [""])[0]).strip()
        if qs.get("public", [""])[0].lower() in ("1", "true", "yes"):
            public_safe = True
        data = load_data()
        expected_token = ensure_ical_token(data)

        authorized = public_safe or (admin_pin in ("04157", "octasias")) or (req_token and req_token == expected_token)
        if not authorized:
            self.send_response(403)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            if not head_only:
                self.wfile.write(b"403 Unauthorized: Invalid calendar token or admin_pin")
            return

        allday = allday_override or (qs.get("allday", [""])[0].lower() in ("1", "true", "yes")) or (qs.get("mode", [""])[0].lower() == "allday")
        pins = data.get("pins", [])
        now_stamp = datetime.utcnow().strftime("%Y%m%dT%H%M%SZ")
        cal_name = "StayInLeipzig Gaeste (Ganztags)" if allday else "StayInLeipzig Gaeste (Mechlerstr. 10)"
        lines = [
            "BEGIN:VCALENDAR",
            "PRODID:-//StayInLeipzig//AutoCheckin Mechlerstr 10//DE",
            "VERSION:2.0",
            "CALSCALE:GREGORIAN",
            "METHOD:PUBLISH",
            "NAME:{0}".format(cal_name),
            "X-WR-CALNAME:{0}".format(cal_name),
            "X-WR-TIMEZONE:Europe/Berlin",
            "X-WR-CALDESC:Live-Gaestekalender Ferienwohnung Mechlerstr. 10 Leipzig (Anreise, Abreise & Aufenthaltsdauer)",
            "REFRESH-INTERVAL;VALUE=DURATION:PT1H",
            "X-PUBLISHED-TTL:PT1H",
            "BEGIN:VTIMEZONE",
            "TZID:Europe/Berlin",
            "X-LIC-LOCATION:Europe/Berlin",
            "BEGIN:DAYLIGHT",
            "TZOFFSETFROM:+0100",
            "TZOFFSETTO:+0200",
            "TZNAME:CEST",
            "DTSTART:19700329T020000",
            "RRULE:FREQ=YEARLY;BYMONTH=3;BYDAY=-1SU",
            "END:DAYLIGHT",
            "BEGIN:STANDARD",
            "TZOFFSETFROM:+0200",
            "TZOFFSETTO:+0100",
            "TZNAME:CET",
            "DTSTART:19701025T030000",
            "RRULE:FREQ=YEARLY;BYMONTH=10;BYDAY=-1SU",
            "END:STANDARD",
            "END:VTIMEZONE"
        ]

        for p in pins:
            if p.get("role") == "admin" or p.get("active", True) is False:
                continue
            name = str(p.get("name", "Gast")).strip() or "Gast"
            pin = str(p.get("pin", "")).strip()
            booking_id = p.get("booking_id") or ("PIN-" + pin)
            valid_from = p.get("valid_from", "")
            valid_until = p.get("valid_until", "")
            if not valid_from or not valid_until:
                continue

            try:
                d_from = parse_iso(valid_from)
                d_until = parse_iso(valid_until)
            except Exception:
                continue
            if d_until <= d_from:
                d_until = d_from + timedelta(hours=1)

            nights = (d_until.date() - d_from.date()).days
            if nights == 1:
                duration_str = "1 Nacht"
            elif nights > 1:
                duration_str = "{0} Nächte".format(nights)
            else:
                hrs = max(1, int(round((d_until - d_from).total_seconds() / 3600.0)))
                duration_str = "{0} Std.".format(hrs)

            checked_in_raw = p.get("checked_in_at")
            if checked_in_raw:
                try:
                    ci_dt = datetime.strptime(str(checked_in_raw)[:19], "%Y-%m-%d %H:%M:%S")
                    ci_text = "Eingecheckt am {0} Uhr".format(ci_dt.strftime("%d.%m.%Y um %H:%M"))
                except Exception:
                    ci_text = "Eingecheckt ({0})".format(checked_in_raw)
                status_badge = " ✅"
            else:
                ci_text = "Reserviert (noch nicht eingecheckt)"
                status_badge = ""

            safe_bid = re.sub(r"[^A-Za-z0-9._-]", "-", str(booking_id))
            uid_suffix = "-allday" if allday else ""
            uid = "{0}{1}@stayinleipzig.de".format(safe_bid, uid_suffix)

            span_short = "{0} – {1}".format(
                d_from.strftime("%d.%m. %H:%M"),
                d_until.strftime("%d.%m. %H:%M")
            )
            if allday:
                end_date = d_until.date()
                if end_date <= d_from.date():
                    end_date = d_from.date() + timedelta(days=1)
                dtstart_line = "DTSTART;VALUE=DATE:{0}".format(d_from.strftime("%Y%m%d"))
                dtend_line = "DTEND;VALUE=DATE:{0}".format(end_date.strftime("%Y%m%d"))
                summary = "🏠 {0} ({1} · {2}){3}".format(
                    name, duration_str, span_short, status_badge
                )
            else:
                dtstart_line = "DTSTART;TZID=Europe/Berlin:{0}".format(d_from.strftime("%Y%m%dT%H%M%S"))
                dtend_line = "DTEND;TZID=Europe/Berlin:{0}".format(d_until.strftime("%Y%m%dT%H%M%S"))
                summary = "🏠 {0} ({1} · {2}){3}".format(
                    name, duration_str, span_short, status_badge
                )

            if public_safe:
                desc = (
                    "Gast: {0}\n"
                    "Aufenthalt: {1}\n"
                    "Start (Anreise): {2} Uhr\n"
                    "Ende (Abreise): {3} Uhr\n"
                    "Status: {4}\n"
                    "Wohnung: Mechlerstraße 10, Dachgeschoss Mitte, 04105 Leipzig\n"
                    "Admin: https://checkin.stayinleipzig.de/admin"
                ).format(
                    name,
                    duration_str,
                    d_from.strftime("%d.%m.%Y %H:%M"),
                    d_until.strftime("%d.%m.%Y %H:%M"),
                    ci_text
                )
                stable_stamp = str(p.get("updated_at") or d_from.strftime("%Y%m%dT%H%M%SZ"))
                ev_dtstamp = stable_stamp
                last_mod = stable_stamp
            else:
                desc = (
                    "Gast: {0}\n"
                    "Aufenthalt: {1}\n"
                    "Anreise: {2} Uhr\n"
                    "Abreise: {3} Uhr\n"
                    "Status: {4}\n"
                    "PIN: {5}\n"
                    "1-Klick Check-in: https://checkin.stayinleipzig.de/?code={5}\n"
                    "Buchungs-ID: {6}\n"
                    "Wohnung: Mechlerstraße 10, Dachgeschoss Mitte, 04105 Leipzig\n"
                    "WLAN: gigacube-EA6A (PW: Leipzig2025#)\n"
                    "Host Falko: +49 152 53453390"
                ).format(
                    name,
                    duration_str,
                    d_from.strftime("%d.%m.%Y %H:%M"),
                    d_until.strftime("%d.%m.%Y %H:%M"),
                    ci_text,
                    pin,
                    booking_id
                )
                ev_dtstamp = now_stamp
                last_mod = str(p.get("updated_at") or now_stamp)

            seq = int(p.get("ical_seq", 0))

            lines.extend([
                "BEGIN:VEVENT",
                "UID:{0}".format(uid),
                "DTSTAMP:{0}".format(ev_dtstamp),
                "LAST-MODIFIED:{0}".format(last_mod),
                "SEQUENCE:{0}".format(seq),
                dtstart_line,
                dtend_line,
                "SUMMARY:{0}".format(self.escape_ical(summary)),
                "DESCRIPTION:{0}".format(self.escape_ical(desc)),
                "LOCATION:{0}".format(self.escape_ical("Mechlerstraße 10, 04105 Leipzig, Deutschland")),
                "STATUS:CONFIRMED",
                "TRANSP:OPAQUE",
                "END:VEVENT"
            ])

        lines.append("END:VCALENDAR")

        out = bytearray()
        for l in lines:
            c = l.strip("\r\n")
            if c:
                out.extend(self.fold_ical(c))

        raw_bytes = bytes(out)
        etag = '"{0}"'.format(hashlib.md5(raw_bytes).hexdigest())
        fname = "stayinleipzig_gaeste_ganztags.ics" if allday else "stayinleipzig_gaeste.ics"

        self.send_response(200)
        self.send_header("Content-Type", "text/calendar; charset=utf-8")
        self.send_header("Content-Disposition", 'inline; filename="{0}"'.format(fname))
        self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
        self.send_header("Pragma", "no-cache")
        self.send_header("ETag", etag)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Content-Length", str(len(raw_bytes)))
        self.end_headers()
        if not head_only:
            self.wfile.write(raw_bytes)

    def handle_cleaning_ical(self, parsed, head_only=False, public_safe=False):
        qs = urllib.parse.parse_qs(parsed.query)
        if qs.get("public", [""])[0].lower() in ("1", "true", "yes"):
            public_safe = True
        data = load_data()
        pins = data.get("pins", [])

        guest_stays = []
        for p in pins:
            if p.get("role") == "admin" or p.get("active", True) is False:
                continue
            valid_from = p.get("valid_from", "")
            valid_until = p.get("valid_until", "")
            if not valid_from or not valid_until: continue
            try:
                d_from = parse_iso(valid_from)
                d_until = parse_iso(valid_until)
                guest_stays.append({
                    "name": p.get("name", "Gast"),
                    "pin": str(p.get("pin", "")),
                    "booking_id": p.get("booking_id", ""),
                    "from": d_from,
                    "until": d_until
                })
            except Exception: pass

        guest_stays.sort(key=lambda s: s["until"])
        now_stamp = datetime.utcnow().strftime("%Y%m%dT%H%M%SZ")

        lines = [
            "BEGIN:VCALENDAR",
            "PRODID:-//StayInLeipzig//Putzplan Mechlerstr 10//DE",
            "VERSION:2.0",
            "CALSCALE:GREGORIAN",
            "METHOD:PUBLISH",
            "NAME:Putzplan - Mechlerstr. 10 Leipzig",
            "X-WR-CALNAME:Putzplan - Mechlerstr. 10 Leipzig",
            "X-WR-TIMEZONE:Europe/Berlin",
            "X-WR-CALDESC:Reinigungsplan fuer Ferienwohnung Mechlerstrasse 10",
            "REFRESH-INTERVAL;VALUE=DURATION:PT1H",
            "X-PUBLISHED-TTL:PT1H",
            "BEGIN:VTIMEZONE",
            "TZID:Europe/Berlin",
            "X-LIC-LOCATION:Europe/Berlin",
            "BEGIN:DAYLIGHT",
            "TZOFFSETFROM:+0100",
            "TZOFFSETTO:+0200",
            "TZNAME:CEST",
            "DTSTART:19700329T020000",
            "RRULE:FREQ=YEARLY;BYMONTH=3;BYDAY=-1SU",
            "END:DAYLIGHT",
            "BEGIN:STANDARD",
            "TZOFFSETFROM:+0200",
            "TZOFFSETTO:+0100",
            "TZNAME:CET",
            "DTSTART:19701025T030000",
            "RRULE:FREQ=YEARLY;BYMONTH=10;BYDAY=-1SU",
            "END:STANDARD",
            "END:VTIMEZONE"
        ]

        def to_ical_dt(dt):
            return dt.strftime("%Y%m%dT%H%M%S")

        for stay in guest_stays:
            co = stay["until"]
            co_str = co.strftime("%d.%m.%Y um %H:%M Uhr")
            dtstart = to_ical_dt(co)
            clean_end = co + timedelta(hours=3)

            next_checkin = None
            for other in guest_stays:
                if other["from"] >= co:
                    if next_checkin is None or other["from"] < next_checkin["from"]:
                        next_checkin = other

            summary = "Reinigung Ferienwohnung (Wohnungswechsel)"
            buffer_info = "Keine direkte Folge-Buchung eingetragen (ausreichend Zeit)."

            if next_checkin:
                ci = next_checkin["from"]
                ci_str = ci.strftime("%d.%m.%Y um %H:%M Uhr")
                gap_hours = (ci - co).total_seconds() / 3600.0
                gap_days = int(gap_hours // 24)

                if co.date() == ci.date():
                    clean_end = ci
                    summary = "DRINGEND: Reinigung (Gaeste-Wechsel HEUTE!)"
                    buffer_info = "ACHTUNG: Neuer Gast reist HEUTE um {0} Uhr an! Bitte bis dahin fertig sein.".format(ci.strftime('%H:%M'))
                elif gap_days == 0:
                    summary = "Reinigung Ferienwohnung"
                    buffer_info = "Naechster Gast kommt in {0} Stunden ({1}).".format(int(gap_hours), ci_str)
                else:
                    buffer_info = "Wohnung ist frei bis zum {0} ({1} Tage Puffer).".format(ci.strftime('%d.%m.%Y'), gap_days)

            dtend = to_ical_dt(clean_end)
            bid = stay['booking_id'] if stay.get('booking_id') else stay['pin']
            uid = "clean-{0}-{1}@stayinleipzig.de".format(bid, dtstart[:8])

            wlan_line = "WLAN: gigacube-EA6A (Passwort siehe Gaestemappe)" if public_safe else "WLAN: gigacube-EA6A (Passwort: Leipzig2025#)"
            ev_stamp = co.strftime("%Y%m%dT%H%M%SZ") if public_safe else now_stamp
            desc = (
                "REINIGUNG & WOHNUNGSWECHSEL\n"
                "Abreise Gast: {0}\n"
                "Status: {1}\n\n"
                "Wo: Mechlerstraße 10, Dachgeschoss Mitte (StayInLeipzig)\n"
                "{2}\n"
                "Kontakt Falko: +49 152 53453390\n\n"
                "Aufgaben:\n"
                "- Bettwaesche abziehen & frisch beziehen\n"
                "- Handtuecher austauschen\n"
                "- Bad & Dusche gruendlich reinigen\n"
                "- Kueche (Kuehlschrank, Herd, Geschirr kontrollieren)\n"
                "- Boeden saugen und feucht wischen\n"
                "- Muell entsorgen"
            ).format(co_str, buffer_info, wlan_line)

            lines.extend([
                "BEGIN:VEVENT",
                "UID:{0}".format(uid),
                "DTSTAMP:{0}".format(ev_stamp),
                "DTSTART;TZID=Europe/Berlin:{0}".format(dtstart),
                "DTEND;TZID=Europe/Berlin:{0}".format(dtend),
                "SUMMARY:{0}".format(self.escape_ical(summary)),
                "DESCRIPTION:{0}".format(self.escape_ical(desc)),
                "LOCATION:{0}".format(self.escape_ical("Mechlerstraße 10, Dachgeschoss Mitte, 04105 Leipzig")),
                "STATUS:CONFIRMED",
                "TRANSP:OPAQUE",
                "END:VEVENT"
            ])

        lines.append("END:VCALENDAR")

        out = bytearray()
        for l in lines:
            c = l.strip("\r\n")
            if c: out.extend(self.fold_ical(c))

        raw_bytes = bytes(out)
        etag = '"{0}"'.format(hashlib.md5(raw_bytes).hexdigest())

        self.send_response(200)
        self.send_header("Content-Type", "text/calendar; charset=utf-8")
        self.send_header("Content-Disposition", 'inline; filename="putzplan_mechlerstr.ics"')
        self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
        self.send_header("Pragma", "no-cache")
        self.send_header("ETag", etag)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Content-Length", str(len(raw_bytes)))
        self.end_headers()
        if not head_only:
            self.wfile.write(raw_bytes)

    def handle_admin_list(self, parsed):
        qs = urllib.parse.parse_qs(parsed.query)
        admin_pin = qs.get("admin_pin", [""])[0].strip()
        if admin_pin not in ("04157", "octasias"):
            self.send_json({"success": False, "error": "Nicht autorisiert"}, code=403)
            return

        data = load_data()
        ensure_ical_token(data)
        logs = []
        if os.path.exists(LOG_FILE):
            try:
                with open(LOG_FILE, "r", encoding="utf-8") as f:
                    logs = json.load(f)
            except Exception: pass

        enriched_pins = []
        for p in data.get("pins", []):
            item = dict(p)
            if item.get("role") != "admin":
                sal_key, clean_name, sal_src = resolve_guest_salutation(
                    item.get("name", ""),
                    item.get("salutation", "auto")
                )
                item["resolved_salutation"] = sal_key
                item["resolved_name"] = clean_name
                item["salutation_source"] = sal_src
            enriched_pins.append(item)

        self.send_json({
            "success": True,
            "settings": data.get("settings", {}),
            "pins": enriched_pins,
            "logs": list(reversed(logs[-50:]))
        })

    def handle_admin_save(self, payload):
        admin_pin = str(payload.get("admin_pin", "")).strip()
        if admin_pin not in ("04157", "octasias"):
            self.send_json({"success": False, "error": "Nicht autorisiert"}, code=403)
            return
        data = load_data()
        pins = data.get("pins", [])
        new_pin = str(payload.get("pin", "")).strip()
        name = str(payload.get("name", "Gast")).strip()
        salutation = str(payload.get("salutation", "auto")).strip() or "auto"
        valid_from = payload.get("valid_from")
        valid_until = payload.get("valid_until")
        booking_id = payload.get("booking_id")

        updated = False
        if booking_id:
            for p in pins:
                if p.get("booking_id") == booking_id:
                    p["pin"] = new_pin
                    p["name"] = name
                    p["salutation"] = salutation
                    p["valid_from"] = valid_from
                    p["valid_until"] = valid_until
                    p["active"] = True
                    p["ical_seq"] = int(p.get("ical_seq", 0)) + 1
                    p["updated_at"] = datetime.utcnow().strftime("%Y%m%dT%H%M%SZ")
                    updated = True
                    break

        if not updated:
            pins.append({
                "pin": new_pin,
                "name": name,
                "salutation": salutation,
                "booking_id": booking_id or ("MANUAL-" + str(int(time.time()))),
                "valid_from": valid_from,
                "valid_until": valid_until,
                "active": True,
                "role": "guest",
                "ical_seq": 0,
                "updated_at": datetime.utcnow().strftime("%Y%m%dT%H%M%SZ")
            })
        data["pins"] = pins
        save_data(data)
        self.send_json({"success": True, "message": "PIN gespeichert"})

    def handle_tv_status(self, parsed):
        qs = urllib.parse.parse_qs(parsed.query)
        req_pin = qs.get("pin", [""])[0].strip()
        data = load_data()
        settings = data.get("settings", {})
        pins = data.get("pins", [])
        guest_pins = [p for p in pins if is_guest_booking(p)]

        now = datetime.now()

        def in_stay_window(p):
            try:
                if not p.get("valid_from") or not p.get("valid_until"):
                    # Manual TV greeting without dates: show for 12h after wake
                    woke = p.get("woke_at")
                    if not woke:
                        return False
                    w = datetime.strptime(str(woke)[:19], "%Y-%m-%d %H:%M:%S")
                    return w <= now <= w + timedelta(hours=12)
                vf = parse_iso(p.get("valid_from")) - timedelta(hours=12)
                vu = parse_iso(p.get("valid_until")) + timedelta(hours=6)
                return vf <= now <= vu
            except Exception:
                return False

        chosen = None
        if req_pin:
            for p in guest_pins:
                if str(p.get("pin", "")).strip() == req_pin and in_stay_window(p):
                    chosen = p
                    break

        if not chosen and settings.get("tv_last_guest"):
            last_g = settings.get("tv_last_guest")
            if is_guest_booking(last_g) and in_stay_window(last_g):
                chosen = last_g

        if not chosen:
            for p in guest_pins:
                if in_stay_window(p):
                    chosen = p
                    if p.get("checked_in_at"):
                        break

        # Prepare the next arrival welcome; door access stays unchanged.
        if not chosen:
            upcoming = []
            for p in guest_pins:
                try:
                    arrival = parse_iso(p.get("valid_from"))
                    departure = parse_iso(p.get("valid_until"))
                    if now < arrival <= now + timedelta(hours=24) and departure > arrival:
                        upcoming.append((arrival, p))
                except Exception:
                    pass
            if upcoming:
                upcoming.sort(key=lambda item: item[0])
                chosen = upcoming[0][1]

        # Public endpoint: never expose PIN, booking id or other private data
        if chosen:
            sal_key, clean_name, sal_src = resolve_guest_salutation(
                chosen.get("name", "Liebe Gäste"),
                chosen.get("salutation", "auto")
            )
            public_guest = {
                "name": clean_name or chosen.get("name", "Liebe Gäste"),
                "salutation": sal_key,
                "salutation_source": sal_src,
                "greeting_de": format_german_greeting(sal_key, clean_name),
                "valid_from": chosen.get("valid_from", ""),
                "valid_until": chosen.get("valid_until", "")
            }
        else:
            public_guest = {"name": "Liebe Gäste", "salutation": "neutral", "greeting_de": ""}

        self.send_json({
            "success": True,
            "guest": public_guest,
            "tv_custom_m3u": settings.get("tv_custom_m3u", ""),
            "tv_name": settings.get("tv_name", ""),
            "tv_auto_wake": settings.get("tv_auto_wake", True)
        })

    def handle_admin_discover_tv(self, payload):
        admin_pin = str(payload.get("admin_pin", "")).strip()
        if admin_pin not in ("04157", "octasias"):
            self.send_json({"success": False, "error": "Nicht autorisiert"}, code=403)
            return
        disc = discover_samsung_tv()
        arp = read_arp_table()
        if disc:
            data = load_data()
            settings = data.get("settings", {})
            if disc.get("ip"):
                settings["tv_ip"] = disc["ip"]
            if disc.get("mac"):
                settings["tv_mac"] = disc["mac"]
            if disc.get("name"):
                settings["tv_name"] = disc["name"]
            data["settings"] = settings
            save_data(data)
            self.send_json({"success": True, "tv": disc, "arp": arp})
        else:
            self.send_json({
                "success": False,
                "error": "Kein eingeschalteter Samsung TV auf Port 8001 gefunden (bitte TV einmalig einschalten oder IP/MAC manuell eintragen).",
                "arp": arp
            })

    def handle_admin_tv_settings(self, payload):
        admin_pin = str(payload.get("admin_pin", "")).strip()
        if admin_pin not in ("04157", "octasias"):
            self.send_json({"success": False, "error": "Nicht autorisiert"}, code=403)
            return
        data = load_data()
        settings = data.get("settings", {})
        if "tv_ip" in payload:
            settings["tv_ip"] = str(payload.get("tv_ip", "")).strip()
        if "tv_mac" in payload:
            settings["tv_mac"] = str(payload.get("tv_mac", "")).strip().upper()
        if "tv_auto_wake" in payload:
            settings["tv_auto_wake"] = bool(payload.get("tv_auto_wake", True))
        if "tv_custom_m3u" in payload:
            settings["tv_custom_m3u"] = str(payload.get("tv_custom_m3u", ""))
        data["settings"] = settings
        save_data(data)
        self.send_json({"success": True, "settings": settings})

    def handle_admin_wake_tv(self, payload):
        admin_pin = str(payload.get("admin_pin", "")).strip()
        if admin_pin not in ("04157", "octasias"):
            self.send_json({"success": False, "error": "Nicht autorisiert"}, code=403)
            return
        data = load_data()
        settings = data.get("settings", {})
        if payload.get("tv_ip"):
            settings["tv_ip"] = str(payload.get("tv_ip")).strip()
        if payload.get("tv_mac"):
            settings["tv_mac"] = str(payload.get("tv_mac")).strip().upper()
        data["settings"] = settings
        save_data(data)

        entry = {
            "name": str(payload.get("guest_name", "")).strip() or "Gast",
            "salutation": str(payload.get("salutation", "auto")).strip() or "auto",
            "pin": str(payload.get("pin", "")).strip(),
            "valid_from": payload.get("valid_from", ""),
            "valid_until": payload.get("valid_until", "")
        }
        wake_and_greet_tv_async(entry, door="haustuer", manual=True)
        self.send_json({
            "success": True,
            "message": "Wake-on-LAN & TV-Begrüßung für „{0}“ gestartet!".format(entry["name"]),
            "tv_ip": settings.get("tv_ip", DEFAULT_TV_IP),
            "tv_mac": settings.get("tv_mac", DEFAULT_TV_MACS[0])
        })

    def handle_admin_pair_tv(self, payload):
        admin_pin = str(payload.get("admin_pin", "")).strip()
        if admin_pin not in ("04157", "octasias"):
            self.send_json({"success": False, "error": "Nicht autorisiert"}, code=403)
            return
        data = load_data()
        settings = data.get("settings", {})
        tv_ip = str(payload.get("tv_ip") or settings.get("tv_ip") or DEFAULT_TV_IP).strip()
        existing_token = str(settings.get("tv_ws_token", "")).strip()
        if payload.get("reset"):
            existing_token = ""
        ok, new_tok, msg = samsung_ws_request(
            tv_ip,
            token=existing_token,
            app_url="https://checkin.stayinleipzig.de/tv.html",
            timeout=25.0
        )
        if ok and new_tok:
            d = load_data()
            st = d.setdefault("settings", {})
            st["tv_ip"] = tv_ip
            st["tv_ws_token"] = new_tok
            save_data(d)
            log_access("127.0.0.1", "TV", "Admin", "tv", True, "Samsung TV WebSocket-Token gekoppelt & tv.html gestartet")
            self.send_json({
                "success": True,
                "paired": True,
                "message": "Samsung TV erfolgreich gekoppelt! Startseite tv.html wurde direkt geöffnet."
            })
        elif ok:
            self.send_json({
                "success": True,
                "paired": bool(existing_token),
                "message": "TV-Verbindung OK, Startseite tv.html gestartet."
            })
        else:
            self.send_json({
                "success": False,
                "paired": False,
                "error": "Kopplung fehlgeschlagen ({0}). Bitte TV einschalten, Knopf drücken und auf dem TV 'Zulassen' bestätigen.".format(msg)
            })

    def handle_tv_launch_app(self, payload):
        app_id = str(payload.get("app_id", "")).strip()
        if app_id not in ALLOWED_TV_APPS:
            self.send_json({"success": False, "error": "App nicht freigegeben"}, code=400)
            return
        data = load_data()
        settings = data.get("settings", {})
        tv_ip = str(settings.get("tv_ip", "")).strip() or DEFAULT_TV_IP
        try:
            api_url = "http://{0}:8001/api/v2/applications/{1}".format(tv_ip, app_id)
            req = urllib.request.Request(api_url, data=b"", method="POST")
            with urllib.request.urlopen(req, timeout=2.5) as resp:
                ok = resp.status in (200, 201)
                self.send_json({"success": ok, "app": ALLOWED_TV_APPS[app_id], "tv_ip": tv_ip})
                return
        except Exception as e:
            self.send_json({"success": False, "error": str(e), "tv_ip": tv_ip})

    def handle_admin_delete(self, payload):
        admin_pin = str(payload.get("admin_pin", "")).strip()
        if admin_pin not in ("04157", "octasias"):
            self.send_json({"success": False, "error": "Nicht autorisiert"}, code=403)
            return
        target_pin = str(payload.get("pin", "")).strip()
        booking_id = str(payload.get("booking_id", "")).strip()
        data = load_data()
        if booking_id:
            data["pins"] = [p for p in data.get("pins", []) if p.get("booking_id") != booking_id]
        else:
            data["pins"] = [p for p in data.get("pins", []) if str(p.get("pin")) != target_pin]
        save_data(data)
        self.send_json({"success": True, "message": "PIN geloescht"})

    def _build_host_stays(self):
        data = load_data()
        cdata = load_consumption()
        tariffs = cdata.get("tariffs", dict(DEFAULT_TARIFFS))
        readings = cdata.get("readings", {})
        gigacube_live = read_gigacube_live()

        seen_bids = set()
        stays = []
        for p in data.get("pins", []):
            if not is_guest_booking(p):
                continue
            bid = str(p.get("booking_id") or ("PIN-" + str(p.get("pin", ""))))
            seen_bids.add(bid)
            rec = readings.get(bid)
            stays.append(compute_stay_metrics(p, rec, tariffs, gigacube_live))

        # Preserve historical consumption entries even if booking was later deleted from pins.json
        for bid, rec in readings.items():
            if bid in seen_bids or not isinstance(rec, dict):
                continue
            pseudo = {
                "booking_id": bid,
                "name": rec.get("guest_name", "Gast"),
                "valid_from": rec.get("valid_from", ""),
                "valid_until": rec.get("valid_until", ""),
                "active": True,
                "role": "guest"
            }
            stays.append(compute_stay_metrics(pseudo, rec, tariffs, gigacube_live))

        # Sort: active first, then by valid_from descending
        status_rank = {"active": 0, "completed": 1, "planned": 2}
        stays.sort(key=lambda s: (status_rank.get(s["status"], 3), s.get("valid_from") or ""), reverse=False)
        # Keep active at top, then newest stays first
        active_stays = [s for s in stays if s["status"] == "active"]
        other_stays = [s for s in stays if s["status"] != "active"]
        other_stays.sort(key=lambda s: s.get("valid_from") or "", reverse=True)
        stays = active_stays + other_stays

        # Find latest known meter readings (prefer latest checkout end, else latest start) for 1-click carryover
        latest_meters = {"cold_water": None, "warm_water": None, "heat": None, "internet_gb": gigacube_live.get("total_gb"), "source_guest": ""}
        chronological = sorted(stays, key=lambda s: s.get("valid_until") or s.get("valid_from") or "", reverse=True)
        for key in ("cold_water", "warm_water", "heat"):
            for s in chronological:
                val = _to_float_or_none((s.get("end") or {}).get(key))
                if val is None:
                    val = _to_float_or_none((s.get("start") or {}).get(key))
                if val is not None:
                    latest_meters[key] = val
                    if not latest_meters["source_guest"]:
                        latest_meters["source_guest"] = s.get("guest_name", "")
                    break

        # Totals & averages
        tot_cold = 0.0
        tot_warm = 0.0
        tot_heat = 0.0
        tot_net = 0.0
        tot_cost = 0.0
        nights_water = 0
        nights_heat = 0
        nights_net = 0
        nights_cost = 0
        measured_count = 0

        for s in stays:
            u = s["usage"]
            c = s["costs"]
            n = s["nights"]
            has_any = False
            if u["cold_water"] is not None:
                tot_cold += u["cold_water"]
                has_any = True
            if u["warm_water"] is not None:
                tot_warm += u["warm_water"]
                has_any = True
            if u["water_total"] is not None:
                nights_water += n
            if u["heat"] is not None:
                tot_heat += u["heat"]
                nights_heat += n
                has_any = True
            if u["internet_gb"] is not None:
                tot_net += u["internet_gb"]
                nights_net += n
                has_any = True
            if c["total"] is not None:
                tot_cost += c["total"]
                nights_cost += n
            if has_any:
                measured_count += 1

        summary = {
            "stays_total": len(stays),
            "stays_measured": measured_count,
            "cold_water_total": round(tot_cold, 3),
            "warm_water_total": round(tot_warm, 3),
            "water_total": round(tot_cold + tot_warm, 3),
            "water_per_night": round((tot_cold + tot_warm) / float(nights_water), 3) if nights_water else None,
            "heat_total": round(tot_heat, 2),
            "heat_per_night": round(tot_heat / float(nights_heat), 2) if nights_heat else None,
            "internet_total_gb": round(tot_net, 2),
            "internet_per_night_gb": round(tot_net / float(nights_net), 2) if nights_net else None,
            "cost_total_eur": round(tot_cost, 2),
            "cost_per_night_eur": round(tot_cost / float(nights_cost), 2) if nights_cost else None
        }
        return stays, tariffs, latest_meters, gigacube_live, summary

    def _build_host_months(self):
        data = load_data()
        cdata = load_consumption()
        tariffs = cdata.get("tariffs", dict(DEFAULT_TARIFFS))
        monthly_saved = cdata.get("monthly", {})

        # Split every guest booking night-by-night into exact YYYY-MM buckets
        month_guests = {}
        for p in data.get("pins", []):
            if not is_guest_booking(p):
                continue
            vf = p.get("valid_from", "")
            vu = p.get("valid_until", "")
            if not vf or not vu:
                continue
            try:
                d1 = parse_iso(vf).date()
                d2 = parse_iso(vu).date()
            except Exception:
                continue
            if d2 <= d1:
                d2 = d1 + timedelta(days=1)
            total_stay_nights = max(1, (d2 - d1).days)
            per_month = {}
            cur = d1
            while cur < d2:
                ym = "{0:04d}-{1:02d}".format(cur.year, cur.month)
                per_month[ym] = per_month.get(ym, 0) + 1
                cur = cur + timedelta(days=1)
            gname = str(p.get("name", "Gast")).strip() or "Gast"
            for ym, n_cnt in per_month.items():
                month_guests.setdefault(ym, []).append({
                    "name": gname,
                    "nights": n_cnt,
                    "total_stay_nights": total_stay_nights,
                    "valid_from": vf,
                    "valid_until": vu,
                    "checked_in": bool(p.get("checked_in_at"))
                })

        # Sort guests chronologically inside each month
        for ym in month_guests:
            month_guests[ym].sort(key=lambda g: g.get("valid_from") or "")

        now = datetime.now()
        cur_ym = "{0:04d}-{1:02d}".format(now.year, now.month)
        prev_first = (now.replace(day=1) - timedelta(days=1))
        prev_ym = "{0:04d}-{1:02d}".format(prev_first.year, prev_first.month)

        all_yms = set(month_guests.keys()) | set(monthly_saved.keys()) | set([cur_ym, prev_ym])
        valid_yms = sorted([ym for ym in all_yms if re.match(r"^\d{4}-\d{2}$", str(ym))], reverse=True)

        c_rate = float(tariffs.get("cold_water_eur", DEFAULT_TARIFFS["cold_water_eur"]) or 0.0)
        w_rate = float(tariffs.get("warm_water_eur", DEFAULT_TARIFFS["warm_water_eur"]) or 0.0)
        h_rate = float(tariffs.get("heat_eur", DEFAULT_TARIFFS["heat_eur"]) or 0.0)
        n_rate = float(tariffs.get("internet_eur", DEFAULT_TARIFFS["internet_eur"]) or 0.0)

        month_names_de = (
            "", "Januar", "Februar", "März", "April", "Mai", "Juni",
            "Juli", "August", "September", "Oktober", "November", "Dezember"
        )

        months = []
        open_months = []
        tot_cold = 0.0
        tot_warm = 0.0
        tot_heat = 0.0
        tot_net = 0.0
        tot_cost = 0.0
        tot_nights_measured = 0
        tot_days_measured = 0
        tot_guests_measured = 0
        measured_months = 0

        for ym in valid_yms:
            y_int, m_int = int(ym[:4]), int(ym[5:7])
            days_in_month = calendar.monthrange(y_int, m_int)[1]
            raw_glist = month_guests.get(ym, [])
            total_guest_nights = sum(g["nights"] for g in raw_glist)
            occ_nights = min(days_in_month, total_guest_nights)
            occ_pct = round((occ_nights / float(days_in_month)) * 100.0, 1)
            guest_count = len(raw_glist)

            rec = monthly_saved.get(ym) or {}
            cold = _to_float_or_none(rec.get("cold_water"))
            warm = _to_float_or_none(rec.get("warm_water"))
            heat = _to_float_or_none(rec.get("heat"))
            net = _to_float_or_none(rec.get("internet_gb"))

            has_data = any(x is not None for x in (cold, warm, heat, net))

            if not has_data:
                # Only expose current & past months (never future placeholders) as quick-pick candidates in modal
                if ym <= cur_ym:
                    open_months.append({
                        "month": ym,
                        "label": "{0} {1}".format(month_names_de[m_int], y_int),
                        "days_in_month": days_in_month,
                        "occupied_nights": occ_nights,
                        "occupancy_pct": occ_pct,
                        "guest_count": guest_count
                    })
                continue

            cost_cold = round(cold * c_rate, 2) if cold is not None else None
            cost_warm = round(warm * w_rate, 2) if warm is not None else None
            cost_heat = round(heat * h_rate, 2) if heat is not None else None
            cost_net = round(net * n_rate, 2) if (net is not None and n_rate > 0) else (0.0 if net is not None else None)
            parts = [x for x in (cost_cold, cost_warm, cost_heat, cost_net) if x is not None]
            m_cost = round(sum(parts), 2) if parts else None

            denom_night = float(occ_nights) if occ_nights > 0 else None
            denom_day = float(days_in_month)
            denom_guest = float(guest_count) if guest_count > 0 else None
            share_denom = float(total_guest_nights) if total_guest_nights > 0 else None

            per_night = {
                "cold_water_m3": round(cold / denom_night, 3) if (cold is not None and denom_night) else None,
                "cold_water_l": round((cold * 1000.0) / denom_night, 0) if (cold is not None and denom_night) else None,
                "warm_water": round(warm / denom_night, 2) if (warm is not None and denom_night) else None,
                "heat": round(heat / denom_night, 2) if (heat is not None and denom_night) else None,
                "internet_gb": round(net / denom_night, 2) if (net is not None and denom_night) else None,
                "cost_eur": round(m_cost / denom_night, 2) if (m_cost is not None and denom_night) else None
            }
            per_calendar_day = {
                "cold_water_m3": round(cold / denom_day, 3) if cold is not None else None,
                "cold_water_l": round((cold * 1000.0) / denom_day, 0) if cold is not None else None,
                "warm_water": round(warm / denom_day, 2) if warm is not None else None,
                "heat": round(heat / denom_day, 2) if heat is not None else None,
                "internet_gb": round(net / denom_day, 2) if net is not None else None,
                "cost_eur": round(m_cost / denom_day, 2) if m_cost is not None else None
            }
            per_guest_avg = {
                "nights_avg": round(total_guest_nights / denom_guest, 1) if denom_guest else None,
                "cold_water_m3": round(cold / denom_guest, 3) if (cold is not None and denom_guest) else None,
                "cold_water_l": round((cold * 1000.0) / denom_guest, 0) if (cold is not None and denom_guest) else None,
                "warm_water": round(warm / denom_guest, 2) if (warm is not None and denom_guest) else None,
                "heat": round(heat / denom_guest, 1) if (heat is not None and denom_guest) else None,
                "internet_gb": round(net / denom_guest, 2) if (net is not None and denom_guest) else None,
                "cost_eur": round(m_cost / denom_guest, 2) if (m_cost is not None and denom_guest) else None
            }

            # Proportional per-guest breakdown based on nights in this month
            glist = []
            for g in raw_glist:
                gn = g["nights"]
                share = (gn / share_denom) if share_denom else 0.0
                g_cold = round(cold * share, 3) if (cold is not None and share_denom) else None
                g_cold_l = round(cold * 1000.0 * share, 0) if (cold is not None and share_denom) else None
                g_warm = round(warm * share, 2) if (warm is not None and share_denom) else None
                g_heat = round(heat * share, 1) if (heat is not None and share_denom) else None
                g_net = round(net * share, 2) if (net is not None and share_denom) else None
                g_cost = round(m_cost * share, 2) if (m_cost is not None and share_denom) else None
                glist.append({
                    "name": g["name"],
                    "nights": gn,
                    "total_stay_nights": g["total_stay_nights"],
                    "valid_from": g["valid_from"],
                    "valid_until": g["valid_until"],
                    "checked_in": g["checked_in"],
                    "share_pct": round(share * 100.0, 1) if share_denom else 0.0,
                    "allocated": {
                        "cold_water_m3": g_cold,
                        "cold_water_l": g_cold_l,
                        "warm_water": g_warm,
                        "heat": g_heat,
                        "internet_gb": g_net,
                        "cost_eur": g_cost
                    }
                })

            measured_months += 1
            tot_days_measured += days_in_month
            tot_guests_measured += guest_count
            if occ_nights > 0:
                tot_nights_measured += occ_nights
            if cold is not None: tot_cold += cold
            if warm is not None: tot_warm += warm
            if heat is not None: tot_heat += heat
            if net is not None: tot_net += net
            if m_cost is not None: tot_cost += m_cost

            months.append({
                "month": ym,
                "label": "{0} {1}".format(month_names_de[m_int], y_int),
                "days_in_month": days_in_month,
                "occupied_nights": occ_nights,
                "occupancy_pct": occ_pct,
                "guest_count": guest_count,
                "guests": glist,
                "has_data": True,
                "cold_water": cold,
                "warm_water": warm,
                "heat": heat,
                "internet_gb": net,
                "note": rec.get("note", ""),
                "updated_at": rec.get("updated_at", ""),
                "per_night": per_night,
                "per_calendar_day": per_calendar_day,
                "per_guest_avg": per_guest_avg,
                "costs": {
                    "cold_water": cost_cold,
                    "warm_water": cost_warm,
                    "heat": cost_heat,
                    "internet": cost_net,
                    "total": m_cost,
                    "per_night": per_night["cost_eur"],
                    "per_day": per_calendar_day["cost_eur"],
                    "per_guest": per_guest_avg["cost_eur"]
                }
            })

        n_den = float(tot_nights_measured) if tot_nights_measured > 0 else None
        d_den = float(tot_days_measured) if tot_days_measured > 0 else None
        g_den = float(tot_guests_measured) if tot_guests_measured > 0 else None

        monthly_summary = {
            "months_measured": measured_months,
            "nights_measured": tot_nights_measured,
            "calendar_days_measured": tot_days_measured,
            "guests_measured": tot_guests_measured,
            "cold_water_total": round(tot_cold, 3),
            "warm_water_total": round(tot_warm, 2),
            "heat_total": round(tot_heat, 1),
            "internet_total_gb": round(tot_net, 2),
            "cost_total_eur": round(tot_cost, 2),
            "cold_water_l_per_night": round((tot_cold * 1000.0) / n_den, 0) if n_den else None,
            "warm_water_per_night": round(tot_warm / n_den, 2) if n_den else None,
            "heat_per_night": round(tot_heat / n_den, 1) if n_den else None,
            "cost_per_night_eur": round(tot_cost / n_den, 2) if n_den else None,
            "cold_water_l_per_day": round((tot_cold * 1000.0) / d_den, 0) if d_den else None,
            "warm_water_per_day": round(tot_warm / d_den, 2) if d_den else None,
            "heat_per_day": round(tot_heat / d_den, 1) if d_den else None,
            "cost_per_day_eur": round(tot_cost / d_den, 2) if d_den else None,
            "cost_per_guest_eur": round(tot_cost / g_den, 2) if g_den else None
        }
        return months, open_months, monthly_summary

    def handle_host_dashboard(self, parsed):
        qs = urllib.parse.parse_qs(parsed.query)
        admin_pin = qs.get("admin_pin", [""])[0].strip()
        if admin_pin not in ("04157", "octasias"):
            self.send_json({"success": False, "error": "Nicht autorisiert"}, code=403)
            return
        stays, tariffs, latest_meters, gigacube_live, summary = self._build_host_stays()
        months, open_months, monthly_summary = self._build_host_months()
        self.send_json({
            "success": True,
            "tariffs": tariffs,
            "gigacube_live": gigacube_live,
            "latest_meters": latest_meters,
            "summary": summary,
            "stays": stays,
            "months": months,
            "open_months": open_months,
            "monthly_summary": monthly_summary
        })

    def handle_host_save_month(self, payload):
        admin_pin = str(payload.get("admin_pin", "")).strip()
        if admin_pin not in ("04157", "octasias"):
            self.send_json({"success": False, "error": "Nicht autorisiert"}, code=403)
            return
        ym = str(payload.get("month", "")).strip()
        if not re.match(r"^\d{4}-\d{2}$", ym):
            self.send_json({"success": False, "error": "Ungültiges Monatsformat (erwartet JJJJ-MM)"}, code=400)
            return
        cdata = load_consumption()
        monthly = cdata.setdefault("monthly", {})
        rec = monthly.get(ym) or {}
        for field in ("cold_water", "warm_water", "heat", "internet_gb"):
            if field in payload:
                rec[field] = _to_float_or_none(payload.get(field))
        if "note" in payload:
            rec["note"] = str(payload.get("note", "")).strip()[:500]
        rec["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        monthly[ym] = rec
        cdata["monthly"] = monthly
        save_consumption(cdata)
        self.send_json({"success": True, "message": "Monatswerte für {0} gespeichert!".format(ym), "record": rec})

    def handle_host_delete_month(self, payload):
        admin_pin = str(payload.get("admin_pin", "")).strip()
        if admin_pin not in ("04157", "octasias"):
            self.send_json({"success": False, "error": "Nicht autorisiert"}, code=403)
            return
        ym = str(payload.get("month", "")).strip()
        cdata = load_consumption()
        if ym in cdata.get("monthly", {}):
            del cdata["monthly"][ym]
            save_consumption(cdata)
        self.send_json({"success": True, "message": "Monatswerte zurückgesetzt"})

    def handle_host_save_reading(self, payload):
        admin_pin = str(payload.get("admin_pin", "")).strip()
        if admin_pin not in ("04157", "octasias"):
            self.send_json({"success": False, "error": "Nicht autorisiert"}, code=403)
            return
        bid = str(payload.get("booking_id", "")).strip()
        if not bid:
            self.send_json({"success": False, "error": "booking_id fehlt"}, code=400)
            return

        data = load_data()
        guest_entry = None
        for p in data.get("pins", []):
            p_bid = str(p.get("booking_id") or ("PIN-" + str(p.get("pin", ""))))
            if p_bid == bid:
                guest_entry = p
                break

        cdata = load_consumption()
        rec = cdata["readings"].get(bid) or {
            "booking_id": bid,
            "guest_name": (guest_entry or {}).get("name") or str(payload.get("guest_name", "Gast")),
            "valid_from": (guest_entry or {}).get("valid_from") or str(payload.get("valid_from", "")),
            "valid_until": (guest_entry or {}).get("valid_until") or str(payload.get("valid_until", "")),
            "start": {},
            "end": {},
            "note": ""
        }
        if guest_entry:
            rec["guest_name"] = guest_entry.get("name", rec.get("guest_name", "Gast"))
            rec["valid_from"] = guest_entry.get("valid_from", rec.get("valid_from", ""))
            rec["valid_until"] = guest_entry.get("valid_until", rec.get("valid_until", ""))

        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        for side in ("start", "end"):
            if isinstance(payload.get(side), dict):
                src = payload[side]
                dst = rec.setdefault(side, {})
                changed = False
                for field in ("cold_water", "warm_water", "heat", "internet_gb"):
                    if field in src:
                        dst[field] = _to_float_or_none(src.get(field))
                        changed = True
                if changed:
                    dst["recorded_at"] = now_str

        if "note" in payload:
            rec["note"] = str(payload.get("note", "")).strip()[:500]

        cdata["readings"][bid] = rec

        # Optional: carry over end meter readings as start values for the next chronological guest
        carried_next = None
        if payload.get("carry_to_next") and rec.get("end"):
            end_vals = rec["end"]
            cur_end = rec.get("valid_until") or ""
            next_candidates = []
            for p in data.get("pins", []):
                if not is_guest_booking(p):
                    continue
                p_bid = str(p.get("booking_id") or ("PIN-" + str(p.get("pin", ""))))
                if p_bid == bid:
                    continue
                if cur_end and (p.get("valid_from") or "") >= cur_end[:10]:
                    next_candidates.append((p.get("valid_from") or "", p_bid, p))
            if next_candidates:
                next_candidates.sort(key=lambda x: x[0])
                _, next_bid, next_p = next_candidates[0]
                nrec = cdata["readings"].get(next_bid) or {
                    "booking_id": next_bid,
                    "guest_name": next_p.get("name", "Gast"),
                    "valid_from": next_p.get("valid_from", ""),
                    "valid_until": next_p.get("valid_until", ""),
                    "start": {},
                    "end": {},
                    "note": ""
                }
                nstart = nrec.setdefault("start", {})
                for field in ("cold_water", "warm_water", "heat", "internet_gb"):
                    if end_vals.get(field) is not None and nstart.get(field) is None:
                        nstart[field] = end_vals[field]
                nstart["recorded_at"] = now_str
                cdata["readings"][next_bid] = nrec
                carried_next = next_p.get("name", "")

        save_consumption(cdata)
        msg = "Zählerstände gespeichert!"
        if carried_next:
            msg += " Endstand automatisch als Start für „{0}“ übernommen.".format(carried_next)
        self.send_json({"success": True, "message": msg, "reading": rec})

    def handle_host_save_tariffs(self, payload):
        admin_pin = str(payload.get("admin_pin", "")).strip()
        if admin_pin not in ("04157", "octasias"):
            self.send_json({"success": False, "error": "Nicht autorisiert"}, code=403)
            return
        cdata = load_consumption()
        t = cdata.setdefault("tariffs", dict(DEFAULT_TARIFFS))
        for field in ("cold_water_eur", "warm_water_eur", "heat_eur", "internet_eur"):
            if field in payload:
                val = _to_float_or_none(payload.get(field))
                if val is not None and val >= 0:
                    t[field] = val
        if "warm_water_unit" in payload:
            wu = str(payload.get("warm_water_unit", "kWh")).strip()
            if wu in ("kWh", "m3", "m³"):
                t["warm_water_unit"] = "m³" if wu in ("m3", "m³") else "kWh"
        if "heat_unit" in payload:
            hu = str(payload.get("heat_unit", "kWh")).strip()
            if hu in ("kWh", "MWh", "Einheiten"):
                t["heat_unit"] = hu
        cdata["tariffs"] = t
        save_consumption(cdata)
        self.send_json({"success": True, "message": "Tarife gespeichert!", "tariffs": t})

    def handle_host_delete_reading(self, payload):
        admin_pin = str(payload.get("admin_pin", "")).strip()
        if admin_pin not in ("04157", "octasias"):
            self.send_json({"success": False, "error": "Nicht autorisiert"}, code=403)
            return
        bid = str(payload.get("booking_id", "")).strip()
        cdata = load_consumption()
        if bid in cdata.get("readings", {}):
            del cdata["readings"][bid]
            save_consumption(cdata)
        self.send_json({"success": True, "message": "Zählerdaten für Buchung zurückgesetzt"})

    def handle_host_export_csv(self, parsed):
        qs = urllib.parse.parse_qs(parsed.query)
        admin_pin = qs.get("admin_pin", [""])[0].strip()
        if admin_pin not in ("04157", "octasias"):
            self.send_response(403)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"403 Unauthorized")
            return
        scope = qs.get("scope", ["monthly"])[0].strip().lower()
        stays, tariffs, _, _, _ = self._build_host_stays()
        months, _, _ = self._build_host_months()
        heat_unit = tariffs.get("heat_unit", "kWh")
        warm_unit = tariffs.get("warm_water_unit", "kWh")

        def fmt_num(v, dec=2):
            if v is None:
                return ""
            return ("{0:." + str(dec) + "f}").format(v).replace(".", ",")

        def csv_esc(s):
            t = str(s or "").replace('"', '""').replace("\r", " ").replace("\n", " ")
            return '"{0}"'.format(t)

        if scope == "monthly":
            header = [
                "Monat", "Gaeste", "Belegte Naechte", "Tage im Monat", "Auslastung (%)",
                "Kaltwasser (m3)", "Kaltwasser / Gasttag (L)", "Kaltwasser / Kalendertag (L)",
                "Warmwasser (" + warm_unit + ")", "Warmwasser / Gasttag (" + warm_unit + ")", "Warmwasser / Kalendertag (" + warm_unit + ")",
                "Waerme (" + heat_unit + ")", "Waerme / Gasttag (" + heat_unit + ")", "Waerme / Kalendertag (" + heat_unit + ")",
                "Gesamtkosten (EUR)", "EUR / Gasttag", "EUR / Kalendertag", "EUR / Gast (Schnitt)",
                "Anteilige Gaeste-Aufteilung", "Notiz"
            ]
            rows = [";".join(csv_esc(h) for h in header)]
            for m in months:
                c = m.get("costs") or {}
                pn = m.get("per_night") or {}
                pd = m.get("per_calendar_day") or {}
                pg = m.get("per_guest_avg") or {}
                g_parts = []
                for g in m.get("guests", []):
                    al = g.get("allocated") or {}
                    g_parts.append("{0} ({1} N.: {2} m3 / {3} {4} / {5} {6} / {7} EUR)".format(
                        g["name"], g["nights"],
                        fmt_num(al.get("cold_water_m3"), 2),
                        fmt_num(al.get("warm_water"), 1), warm_unit,
                        fmt_num(al.get("heat"), 1), heat_unit,
                        fmt_num(al.get("cost_eur"), 2)
                    ))
                cols = [
                    m.get("label", m.get("month", "")),
                    str(m.get("guest_count", 0)),
                    str(m.get("occupied_nights", 0)),
                    str(m.get("days_in_month", 30)),
                    fmt_num(m.get("occupancy_pct"), 1),
                    fmt_num(m.get("cold_water"), 3),
                    fmt_num(pn.get("cold_water_l"), 0),
                    fmt_num(pd.get("cold_water_l"), 0),
                    fmt_num(m.get("warm_water"), 2),
                    fmt_num(pn.get("warm_water"), 2),
                    fmt_num(pd.get("warm_water"), 2),
                    fmt_num(m.get("heat"), 1),
                    fmt_num(pn.get("heat"), 2),
                    fmt_num(pd.get("heat"), 2),
                    fmt_num(c.get("total"), 2),
                    fmt_num(pn.get("cost_eur"), 2),
                    fmt_num(pd.get("cost_eur"), 2),
                    fmt_num(pg.get("cost_eur"), 2),
                    " | ".join(g_parts),
                    m.get("note", "")
                ]
                rows.append(";".join(csv_esc(x) for x in cols))
            csv_bytes = ("\ufeff" + "\r\n".join(rows) + "\r\n").encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/csv; charset=utf-8")
            self.send_header("Content-Disposition", 'attachment; filename="stayinleipzig_monatsverbrauch.csv"')
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Content-Length", str(len(csv_bytes)))
            self.end_headers()
            self.wfile.write(csv_bytes)
            return

        header = [
            "Gast", "Status", "Anreise", "Abreise", "Naechte",
            "Kaltwasser Start (m3)", "Kaltwasser Ende (m3)", "Kaltwasser Verbrauch (m3)", "Kaltwasser Kosten (EUR)",
            "Warmwasser Start (m3)", "Warmwasser Ende (m3)", "Warmwasser Verbrauch (m3)", "Warmwasser Kosten (EUR)",
            "Waerme Start (" + heat_unit + ")", "Waerme Ende (" + heat_unit + ")", "Waerme Verbrauch (" + heat_unit + ")", "Waerme Kosten (EUR)",
            "WLAN Start (GB)", "WLAN Ende (GB)", "WLAN Verbrauch (GB)",
            "Gesamtkosten (EUR)", "Kosten pro Nacht (EUR)", "Notiz"
        ]
        rows = [";".join(csv_esc(h) for h in header)]
        for s in stays:
            st = s.get("start") or {}
            en = s.get("end") or {}
            u = s.get("usage") or {}
            c = s.get("costs") or {}
            cols = [
                s.get("guest_name", ""),
                s.get("status", ""),
                s.get("valid_from", ""),
                s.get("valid_until", ""),
                str(s.get("nights", 1)),
                fmt_num(_to_float_or_none(st.get("cold_water")), 3),
                fmt_num(_to_float_or_none(en.get("cold_water")), 3),
                fmt_num(u.get("cold_water"), 3),
                fmt_num(c.get("cold_water"), 2),
                fmt_num(_to_float_or_none(st.get("warm_water")), 3),
                fmt_num(_to_float_or_none(en.get("warm_water")), 3),
                fmt_num(u.get("warm_water"), 3),
                fmt_num(c.get("warm_water"), 2),
                fmt_num(_to_float_or_none(st.get("heat")), 2),
                fmt_num(_to_float_or_none(en.get("heat")), 2),
                fmt_num(u.get("heat"), 2),
                fmt_num(c.get("heat"), 2),
                fmt_num(_to_float_or_none(st.get("internet_gb")), 2),
                fmt_num(_to_float_or_none(en.get("internet_gb")), 2),
                fmt_num(u.get("internet_gb"), 2),
                fmt_num(c.get("total"), 2),
                fmt_num(c.get("per_night"), 2),
                s.get("note", "")
            ]
            rows.append(";".join(csv_esc(x) for x in cols))

        # UTF-8 with BOM so German Excel opens umlauts & decimals directly
        csv_bytes = ("\ufeff" + "\r\n".join(rows) + "\r\n").encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/csv; charset=utf-8")
        self.send_header("Content-Disposition", 'attachment; filename="stayinleipzig_verbrauch.csv"')
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Content-Length", str(len(csv_bytes)))
        self.end_headers()
        self.wfile.write(csv_bytes)

class ThreadingHTTPServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    allow_reuse_address = True
    daemon_threads = True

if __name__ == "__main__":
    print("[*] Starting AutoCheckin Server on port {0}...".format(PORT))
    httpd = ThreadingHTTPServer(("", PORT), CheckinHandler)
    print("[OK] Ready at http://localhost:{0}/".format(PORT))
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down server.")
    finally:
        httpd.server_close()
