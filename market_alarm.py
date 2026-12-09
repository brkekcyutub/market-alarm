#!/usr/bin/env python3
"""
Market Alarm: Almanya'da yeni açılan veya isim değiştiren Türk/Arap marketlerini
OpenStreetMap verisinden bulur ve ntfy üzerinden iPhone'a bildirim gönderir.

Veri kaynağı: Geofabrik'in her gün güncellenen Almanya dosyası (germany-latest.osm.pbf).
GitHub Actions bu dosyayı indirir, `osmium tags-filter` ile sadece dükkanları ayırır
(shops.osm.pbf) ve bu script o küçük dosyayı okur.

Kullanım:
  python market_alarm.py shops.osm.pbf

Ortam değişkenleri:
  NTFY_TOPIC   (zorunlu)   ntfy konu adı, örn. burak-market-x7k29q
  NTFY_SERVER  (opsiyonel) varsayılan https://ntfy.sh
  STATE_FILE   (opsiyonel) varsayılan data/state.json
  DRY_RUN=1    bildirim göndermez, sadece ekrana yazar
"""
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request

import osmium

STATE_FILE = os.environ.get("STATE_FILE", "data/state.json")
NTFY_SERVER = os.environ.get("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "").strip()
DRY_RUN = os.environ.get("DRY_RUN") == "1"
MAX_SINGLE_NOTIFICATIONS = 15  # bundan fazla değişiklik varsa tek özet bildirim gider

# Workflow'daki osmium tags-filter ile aynı liste
SHOP_TYPES = {"supermarket", "convenience", "greengrocer", "butcher", "deli", "food",
              "grocery", "general", "spices"}

# Türk / Arap / Orta Doğu marketlerini yakalayan isim parçaları (büyük/küçük harf duyarsız)
NAME_KEYWORDS = [
    "market", "bazaar", "bazar", "basar", "pazar", "çarşı", "carsi",
    "helal", "halal", "orient", "türk", "turk", "anatolia", "anadolu",
    "istanbul", "ankara", "izmir", "antalya", "adana", "konya", "kayseri", "trabzon",
    "bursa", "mersin", "gaziantep", "urfa", "erzurum", "sivas", "malatya", "karadeniz",
    "akdeniz", "bosporus", "bosphorus", "kardeşler", "kardesler",
    "arab", "beirut", "beyrut", "libanon", "lebanon", "syrien", "syria",
    "damaskus", "damascus", "sham", "aleppo", "halab", "baghdad", "bagdad", "irak",
    "mesopotamien", "kurdistan", "maroc", "marokko", "morocco", "tunis", "algerie",
    "afghan", "kabul", "persia", "persisch", "iran", "teheran", "levante", "levant",
    "al-", "el-", "yildiz", "yıldız", "hilal", "efes", "sultan", "paşa",
    "mediterran", "mittelmeer", "lebensmittel international",
]
NAME_RE = re.compile("|".join(re.escape(k) for k in NAME_KEYWORDS), re.I)
CUISINE_RE = re.compile(r"turkish|arab|lebanese|syrian|middle_eastern|oriental|kurdish|"
                        r"persian|afghan|moroccan", re.I)

# Alman zincirleri ve isminde "market" geçen ama alakasız yerler: hariç tutulur
CHAIN_EXCLUDE = re.compile(
    r"\b(rewe|edeka|aldi|lidl|netto|penny|kaufland|norma|real|globus|tegut|"
    r"marktkauf|nahkauf|spar|combi|famila|v-markt|e center|e-center|"
    r"rossmann|dm|budni|denns|alnatura|bio company|basic|mix markt|"
    r"tankstelle|aral|shell|esso|total|jet|avia|asia|vietnam|thai|china|"
    r"polski|polska|russ|getränke|getraenke|bio)\b",
    re.I,
)


def is_target(tags):
    name = tags.get("name", "")
    if not name:
        return False
    if CHAIN_EXCLUDE.search(name) or CHAIN_EXCLUDE.search(tags.get("brand", "")):
        return False
    if NAME_RE.search(name):
        return True
    if CUISINE_RE.search(tags.get("cuisine", "")) or CUISINE_RE.search(tags.get("origin", "")):
        return True
    return tags.get("diet:halal") in ("yes", "only") or tags.get("halal") in ("yes", "only")


def addr_of(tags):
    street = " ".join(x for x in [tags.get("addr:street"), tags.get("addr:housenumber")] if x)
    city = " ".join(x for x in [tags.get("addr:postcode"), tags.get("addr:city")] if x)
    return ", ".join(x for x in [street, city] if x)


def make_shop(kind, oid, tags, lat, lon):
    return {
        "name": tags.get("name", "").strip(),
        "shop": tags.get("shop", ""),
        "address": addr_of(tags),
        "lat": round(lat, 6) if lat is not None else None,
        "lon": round(lon, 6) if lon is not None else None,
        "url": f"https://www.openstreetmap.org/{kind}/{oid}",
    }


def read_shops(pbf_path):
    shops = {}
    for obj in osmium.FileProcessor(pbf_path).with_locations():
        if obj.is_relation():
            continue
        tags = {t.k: t.v for t in obj.tags}
        if tags.get("shop") not in SHOP_TYPES or not is_target(tags):
            continue
        if obj.is_node():
            if obj.location.valid():
                shops[f"n{obj.id}"] = make_shop("node", obj.id, tags,
                                                obj.location.lat, obj.location.lon)
        elif obj.is_way():
            pts = [(n.location.lat, n.location.lon) for n in obj.nodes if n.location.valid()]
            lat = sum(p[0] for p in pts) / len(pts) if pts else None
            lon = sum(p[1] for p in pts) / len(pts) if pts else None
            shops[f"w{obj.id}"] = make_shop("way", obj.id, tags, lat, lon)
    return shops


def maps_link(s):
    if s.get("lat") is not None and s.get("lon") is not None:
        return (f"https://www.google.com/maps/search/?api=1&query="
                f"{urllib.parse.quote(s['name'])}%20{s['lat']},{s['lon']}")
    return s.get("url", "")


def load_state():
    if not os.path.exists(STATE_FILE):
        return None
    with open(STATE_FILE, encoding="utf-8") as f:
        return json.load(f)


def save_state(shops):
    os.makedirs(os.path.dirname(STATE_FILE) or ".", exist_ok=True)
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(shops, f, ensure_ascii=False, indent=0, sort_keys=True)


def diff(old, new):
    events = []
    for key, s in sorted(new.items()):
        if key not in old:
            events.append(("new", s, None))
        elif old[key]["name"] != s["name"]:
            events.append(("renamed", s, old[key]["name"]))
    return events


def notify(title, message, click=None, tags=None, priority=3):
    payload = {"topic": NTFY_TOPIC, "title": title, "message": message, "priority": priority}
    if click:
        payload["click"] = click
    if tags:
        payload["tags"] = tags
    if DRY_RUN or not NTFY_TOPIC:
        print("[BİLDİRİM]", json.dumps(payload, ensure_ascii=False))
        return
    req = urllib.request.Request(NTFY_SERVER, data=json.dumps(payload).encode("utf-8"),
                                 headers={"Content-Type": "application/json",
                                          "User-Agent": "market-alarm/1.0"})
    with urllib.request.urlopen(req, timeout=30) as r:
        r.read()
    time.sleep(1)


def send_events(events):
    if not events:
        print("Değişiklik yok.")
        return
    if len(events) > MAX_SINGLE_NOTIFICATIONS:
        lines = []
        for kind, s, old_name in events[:40]:
            if kind == "new":
                lines.append(f"🆕 {s['name']} – {s['address'] or '?'}")
            else:
                lines.append(f"✏️ {old_name} → {s['name']} – {s['address'] or '?'}")
        if len(events) > 40:
            lines.append(f"... ve {len(events) - 40} tane daha")
        notify(f"{len(events)} market değişikliği", "\n".join(lines), tags=["shopping_cart"])
        return
    for kind, s, old_name in events:
        if kind == "new":
            notify(f"Yeni market: {s['name']}",
                   f"{s['address'] or 'Adres girilmemiş'}\nTür: {s['shop']}",
                   click=maps_link(s), tags=["new", "shopping_cart"], priority=4)
        else:
            notify(f"İsim değişti: {s['name']}",
                   f"Eski isim: {old_name}\n{s['address'] or 'Adres girilmemiş'}",
                   click=maps_link(s), tags=["pencil2"], priority=4)


def main():
    if len(sys.argv) < 2:
        sys.exit("Kullanım: python market_alarm.py shops.osm.pbf")
    shops = read_shops(sys.argv[1])
    print(f"{len(shops)} Türk/Arap market bulundu.")

    min_count = int(os.environ.get("MIN_COUNT", "50"))
    if len(shops) < min_count:
        sys.exit("Şüpheli derecede az sonuç, durum kaydedilmedi (veri dosyası bozuk olabilir).")

    old = load_state()
    if old is None:
        save_state(shops)
        notify("Market Alarm kuruldu",
               f"Almanya'da {len(shops)} Türk/Arap marketi kaydedildi. Bundan sonra yeni "
               f"açılanlar ve isim değiştirenler için bildirim gelecek.", tags=["white_check_mark"])
        return

    # Güvenlik: kayıtların yarısından fazlası bir günde kaybolduysa veri hatalıdır
    if len(shops) < len(old) * 0.5:
        sys.exit(f"Market sayısı {len(old)} → {len(shops)} düştü, veri hatalı olabilir; atlandı.")

    events = diff(old, shops)
    print(f"{len(events)} değişiklik.")
    send_events(events)
    save_state(shops)


if __name__ == "__main__":
    main()
