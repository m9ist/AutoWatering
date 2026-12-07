"""Отчёт за день: Команды полива из Telegram и ответы Mega на них.

Запускается на deb (python3 без зависимостей), читает Лог-поток ESP из Loki:
    ssh home.m9ist.ru 'python3 - [YYYY-MM-DD]' < water_report.py
Дата по умолчанию — сегодня (время сервака и ESP — МСК).

Источник запросов — Команды, которые ESP получил из aw/cmd (aw-server входящие
Команды не логирует). Источник ответов — сообщения Mega (`arduino_tg`), они же
уходят в Telegram.
"""
import json
import re
import subprocess
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timedelta

day = datetime.strptime(sys.argv[1], "%Y-%m-%d") if len(sys.argv) > 1 else datetime.now()
start = day.replace(hour=0, minute=0, second=0, microsecond=0)
end = min(start + timedelta(days=1), datetime.now())

# Loki не публикует порт — ходим на IP контейнера.
loki_ip = subprocess.check_output(
    ["docker", "inspect", "-f", "{{range .NetworkSettings.Networks}}{{.IPAddress}} {{end}}",
     "monitoring-loki-1"], text=True).split()[0]
QUERY = ('{stack="watering",service="esp"} '
         '|~ "esp_water|esp_wakeup|esp_check_valves|esp_daily|esp_unstick|arduino_tg"')


def fetch():
    """Все строки за [start, end), постранично (лимит Loki — 5000 строк на запрос)."""
    cursor = int(start.timestamp() * 1e9)
    stop = int(end.timestamp() * 1e9)
    while True:
        qs = urllib.parse.urlencode({"query": QUERY, "start": cursor, "end": stop,
                                     "limit": 5000, "direction": "forward"})
        with urllib.request.urlopen(f"http://{loki_ip}:3100/loki/api/v1/query_range?{qs}") as r:
            data = json.load(r)["data"]["result"]
        rows = sorted(v for s in data for v in s["values"])
        yield from rows
        if len(rows) < 5000:
            return
        cursor = int(rows[-1][0]) + 1


DONE = re.compile(r"Done water id (\d+) with (\d+)ml\. Pump (\d)( \(spare probe\))?\..*?"
                  r"Amperage delta: (-?\d+)mA \((\w+)\).*?Real ml = (-?[\d.]+)")
requests, answers, other = [], [], []
for _, line in fetch():
    rec = json.loads(line)
    t, msg = rec["ts"][11:], rec["msg"]
    try:
        m = json.loads(msg)
    except ValueError:
        continue
    c = m.get("c")
    if c == "esp_water":
        requests.append({"t": t, "id": m["plantId"], "ml": m["amountMl"], "ans": None})
    elif c == "arduino_tg":
        d = DONE.search(m.get("message", ""))
        if d:
            answers.append({"t": t, "id": int(d[1]), "ml": int(d[2]), "pump": d[3],
                            "spare": bool(d[4]), "amp": f"{d[5]}mA {d[6]}", "real": float(d[7]),
                            "used": False})
        else:
            other.append(f"{t} ← {m.get('message', '')}")
    elif c:
        args = {k: v for k, v in m.items() if k not in ("c", "timestamp", "log")}
        other.append(f"{t} → {c} {args}")

# Ответ к запросу — первый неиспользованный Done с тем же id и объёмом после запроса.
for q in requests:
    for a in answers:
        if not a["used"] and a["id"] == q["id"] and a["ml"] == q["ml"] and a["t"] >= q["t"]:
            a["used"], q["ans"] = True, a
            break

print(f"# Поливы {start:%Y-%m-%d} (МСК), данные до {end:%H:%M}\n")
print("| Запрос | Ответ | Real ml | Помпа | Ток | Итог |")
print("|---|---|---|---|---|---|")
for q in requests:
    a = q["ans"]
    if a is None:
        print(f"| {q['t']} plant{q['id']} {q['ml']}мл | **нет ответа** | | | | ❓ |")
        continue
    ok = a["real"] >= q["ml"] / 2  # порог Залипшего клапана — половина запрошенного
    pump = a["pump"] + (" (Проба резерва)" if a["spare"] else "")
    print(f"| {q['t']} plant{q['id']} {q['ml']}мл | {a['t']} | {a['real']} | {pump} "
          f"| {a['amp']} | {'✅' if ok else '❌'} |")
orphans = [a for a in answers if not a["used"]]
if orphans:
    print("\nОтветы без запроса /water (Дневной полив, /unstick и т.п.):")
    for a in orphans:
        print(f"- {a['t']} plant{a['id']} {a['ml']}мл → Real {a['real']} мл, "
              f"помпа {a['pump']}{' (Проба резерва)' if a['spare'] else ''}, {a['amp']}")
if other:
    print("\nПрочие Команды и сообщения Mega:")
    for o in other:
        print(f"- {o[:300]}")
