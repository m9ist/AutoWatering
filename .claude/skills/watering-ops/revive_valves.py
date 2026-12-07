"""Ручное Отлипание: Оживление -> проба 10мл -> (сброс давления + Оживление + проба) xN -> долив до цели.

Запускается внутри контейнера aw-server (там paho и MQTT_* env), скрипт идёт через stdin:
    ssh home.m9ist.ru 'docker exec -i watering-aw-server-1 python -u - 1:100 2:50' < revive_valves.py
Аргументы: plantId:целевые_мл ...; опции — см. --help.

Команды уходят в aw/cmd по одной: следующая — только после отчёта Mega в aw/event (пачка Команд
забивает очередь связи Mega<->ESP, и отчёты задерживаются на минуты или теряются).
Без отчёта о поливе схема по растению прерывается: неизвестно, сколько уже налито.
"""
import argparse
import json
import os
import queue
import re
import time
from datetime import datetime

import paho.mqtt.client as mqtt

ap = argparse.ArgumentParser()
ap.add_argument("plants", nargs="+", help="plantId:целевые_мл, напр. 1:100 2:50")
ap.add_argument("--attempts", type=int, default=5, help="попыток (Оживление + проба) на растение")
ap.add_argument("--long", default="10x4000", help="длинные дожимы Оживления, циклы x мс")
ap.add_argument("--short", default="20x300", help="короткие щелчки Оживления, циклы x мс")
ap.add_argument("--probe-ml", type=int, default=10)
ap.add_argument("--ok-ml", type=float, default=7.0, help="проба успешна, если Real ml >= этого")
ap.add_argument("--relief-plant", type=int, default=7, help="исправный клапан для сброса давления")
ap.add_argument("--relief-ml", type=int, default=5)
args = ap.parse_args()

plants = [tuple(int(x) for x in p.split(":")) for p in args.plants]
long_c, long_ms = (int(x) for x in args.long.split("x"))
short_c, short_ms = (int(x) for x in args.short.split("x"))
WAKEUP_TIMEOUT, WATER_TIMEOUT = 300, 420

events: "queue.Queue[str]" = queue.Queue()


def log(*a):
    print(datetime.now().strftime("%H:%M:%S"), *a, flush=True)


def on_message(client, userdata, msg):
    try:
        text = str(json.loads(msg.payload.decode()).get("text", ""))
    except ValueError:
        text = msg.payload.decode(errors="replace")
    log("  <event>", text[:300])
    events.put(text)


client = mqtt.Client(callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
                     client_id="aw-revive-valves")
client.username_pw_set(os.environ["MQTT_USERNAME"], os.environ["MQTT_PASSWORD"])
client.on_message = on_message
client.connect(os.environ["MQTT_HOST"], int(os.environ.get("MQTT_PORT", "1883")))
client.subscribe("aw/event")
client.loop_start()
time.sleep(2)
while not events.empty():  # всё, что пришло до первой Команды, — не наше
    events.get()


def send(payload):
    payload["timestamp"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")  # ESP его не читает
    log(">>", json.dumps(payload))
    client.publish("aw/cmd", json.dumps(payload), qos=1).wait_for_publish()


def wait_for(pattern, timeout):
    rx = re.compile(pattern)
    end = time.time() + timeout
    while time.time() < end:
        try:
            text = events.get(timeout=max(0.1, end - time.time()))
        except queue.Empty:
            break
        m = rx.search(text)
        if m:
            return m
    return None


def water(pid, ml):
    """-> (Real ml, была ли Проба резерва) или None, если отчёта нет."""
    send({"c": "esp_water", "plantId": pid, "amountMl": ml})
    m = wait_for(rf"Done water id {pid} with {ml}ml\. Pump \d( \(spare probe\))?\..*?"
                 r"Real ml = (-?[\d.]+)", WATER_TIMEOUT)
    if not m:
        log(f"  !! нет отчёта о поливе plant{pid} {ml}мл за {WATER_TIMEOUT}с")
        return None
    return float(m[2]), bool(m[1])


def wakeup(pid):
    send({"c": "esp_wakeup", "plantId": pid, "longCycles": long_c, "longOnMs": long_ms,
          "shortCycles": short_c, "shortOnMs": short_ms})
    m = wait_for(rf"Wakeup plant {pid}:[^\n]*", WAKEUP_TIMEOUT)
    log("  Оживление:", m[0] if m else f"отчёта нет за {WAKEUP_TIMEOUT}с, идём дальше")


summary = []
for pid, target in plants:
    log(f"===== plant{pid}, цель {target}мл")
    got, ok, abort, attempt, probes = 0.0, False, False, 0, 0
    # Проба резерва (10% поливов уходят на неактивную помпу) про клапан ничего не говорит,
    # поэтому попытку не съедает; потолок probes — от зацикливания на мёртвом резерве.
    while attempt < args.attempts and probes < 2 * args.attempts:
        if probes > 0:
            r = water(args.relief_plant, args.relief_ml)
            log(f"  сброс давления plant{args.relief_plant}: {r}")
            if r is None:
                abort = True
                break
        wakeup(pid)
        r = water(pid, args.probe_ml)
        probes += 1
        if r is None:
            abort = True
            break
        real, spare = r
        got += real
        log(f"  проба {probes}: {real}мл" + (" (Проба резерва — не в счёт)" if spare else ""))
        if real >= args.ok_ml:
            ok = True
            break
        if not spare:
            attempt += 1
    if abort:
        summary.append(f"plant{pid}: ПРЕРВАНО (нет отчёта), налито по отчётам {got:.1f}мл")
        continue
    if not ok:
        summary.append(f"plant{pid}: НЕ ОТЛИП за {probes} проб, налито {got:.1f}мл")
        continue
    rest = int(round(target - got))
    if rest <= 0:
        summary.append(f"plant{pid}: ОТЛИП, налито {got:.1f}мл, доливать нечего")
        continue
    r = water(pid, rest)
    if r is None:
        summary.append(f"plant{pid}: ОТЛИП, пробы {got:.1f}мл, долив {rest}мл — отчёта нет")
    else:
        summary.append(f"plant{pid}: ОТЛИП, пробы {got:.1f}мл + долив {r[0]}мл = {got + r[0]:.1f}мл"
                       + (" (долив на Пробе резерва!)" if r[1] else ""))

log("===== ИТОГ")
for s in summary:
    log(s)
client.loop_stop()
