"""Ядро-роутер aw-server: чистые функции/классы, без транспортных зависимостей.

Роутер не знает про paho-mqtt/requests/python-telegram-bot — только про данные.
Транспортные адаптеры (aw_server.mqtt_bridge, aw_server.loki, aw_server.telegram_bot)
вызывают Router и применяют возвращённые эффекты к реальным портам. Это даёт
pytest-шов: ядро тестируется без живого брокера, без сети и без Telegram API
(см. tests/test_core.py).

Роли (все — методы одного Router, как и было задумано в issue #14):
- мост Лог-потока: aw/log/<service> -> эффект пуша строки в Loki (issue #14);
- телеграм-бот: команды -> Команда в aw/cmd + ответ пользователю, aw/event ->
  сообщение в whitelist-чаты, aw/state (retained) -> кэш для /state и часовой
  сводки (issue #15).

Протокол Команд и границы значений — по src/State.h и src/CommandParser.h этой же
репы (прошивка ESP/Mega). aw-server не подключает C++-заголовки напрямую, поэтому
ключи команд и границы продублированы ниже как константы: если они изменятся в
прошивке, обновить и здесь (шов #17 — контракт передаётся байт в байт, не
переформатируется).
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta

STACK_LABEL = "watering"

# --- src/State.h ---
COMMAND_KEY = "c"
CMD_WATER = "esp_water"
CMD_CONFIG = "esp_plant_conf"
CMD_DAILY = "esp_daily"
CMD_CHECK_VALVES = "esp_check_valves"
CMD_SWITCH_PUMP = "esp_pump"
CMD_WAKEUP = "esp_wakeup"
CMD_UNSTICK = "esp_unstick"

PLANTS_AMOUNT = 16
MAX_WATER_AMOUNT_ML = 200
# Формула оживления клапана и её границы — дубль WAKEUP_*/MAX_WAKEUP_* из
# src/State.h (то же соглашение, что с CMD_*: контракт дублируется, не
# импортируется). Дефолты подставляет сервер — до прошивки всегда доезжают
# все четыре числа.
WAKEUP_LONG_CYCLES = 3
WAKEUP_LONG_ON_MS = 2000
WAKEUP_SHORT_CYCLES = 7
WAKEUP_SHORT_ON_MS = 300
MAX_WAKEUP_CYCLES = 30
MAX_WAKEUP_ON_MS = 5000
_MAX_NUMBER_DIGITS = 6  # защита от переполнения int при парсинге (см. CommandParser.h)


@dataclass(frozen=True)
class LokiPush:
    """Эффект: строка лога, готовая к пушу в Loki push API.

    labels — метки потока (низкая кардинальность: stack + service).
    metadata — структурированные метаданные записи (level и т.п.), не метка потока.
    timestamp_ns — строка с наносекундами; ставится на приёме, а не из тела сообщения.
    """

    labels: dict[str, str]
    timestamp_ns: str
    line: str
    metadata: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class TelegramBroadcast:
    """Эффект: текст, который нужно отправить во все whitelist-чаты (не ответ на команду)."""

    text: str


@dataclass(frozen=True)
class CommandResult:
    """Результат обработки telegram-команды.

    reply_text — что ответить в чат, откуда пришла команда (None — не отвечать).
    cmd_payload — готовый JSON Команды для публикации в aw/cmd, если команда его порождает.
    ignored — True для сообщений из чужого (не whitelist) чата: адаптер не отвечает,
    только логирует источник (issue #15, критерий "чужие чаты игнорируются").
    """

    reply_text: str | None
    cmd_payload: dict | None = None
    ignored: bool = False


@dataclass(frozen=True)
class StateStored:
    """Результат приёма aw/state. ok=False — не удалось разобрать, адаптер логирует reason.

    pushes — метрики стейта для Loki (issue #20: графики в Grafana). Непустые
    только для живой публикации ESP: retained-redelivery дала бы дубли точек
    с временем доставки вместо времени измерения.
    """

    ok: bool
    reason: str | None = None
    pushes: tuple[LokiPush, ...] = ()


STATE_SERVICE = "esp-state"    # климат/RAM: {"t","h","ram"} (t/h уже поделены на 10)
PLANT_SERVICE = "esp-plant"    # по строке на растение: {"id","name","moisture","norm","on"}


@dataclass
class _StateSnapshot:
    raw: dict
    # None — стейт пришёл как retained при (ре)подписке: брокер отдаёт
    # последнее сохранённое сообщение заново, момент его реальной публикации
    # ESP неизвестен. Такой стейт показываем в /state с оговоркой, но не
    # считаем свежим (часовая сводка молчит), пока ESP не пришлёт живой.
    received_at: datetime | None


ONLINE_SERVICE = "esp-online"


_HELP_TEXT = (
    "/water plantX Yml — полить растение X объёмом Y мл (пример: /water plant3 50ml)\n"
    "/config plantX Yml — задать дневную норму растения X (пример: /config plant2 20ml)\n"
    "/daily — дневной полив включённых тумблером растений, у которых задана норма\n"
    "/checkvalves — проверить, что клапаны включённых растений физически подключены\n"
    "/pump — переключить активную помпу на другую (результат — в /state)\n"
    "/wakeup plantX — расходить залипший клапан X: клапан щёлкает всухую, помпа "
    f"не включается (по умолчанию {WAKEUP_LONG_CYCLES}x{WAKEUP_LONG_ON_MS}ms + "
    f"{WAKEUP_SHORT_CYCLES}x{WAKEUP_SHORT_ON_MS}ms)\n"
    "/wakeup plantX AxBms CxDms — то же со своей формулой "
    "(пример: /wakeup plant3 5x1500 10x400)\n"
    "/unstick — отлипание Залипших клапанов последнего дневного полива: "
    "оживление, тестовая порция, долив до нормы (список — в ATTENTION итога /daily)\n"
    "/state — последний известный стейт системы (из retained aw/state)\n"
    "/help — это сообщение\n"
    "Графики влажности/климата — в Grafana (дашборд «Автополив»)"
)

_PLANT_STATUS = {
    10: "on",
    1: "off (выключено пользователем)",
    2: "off (авария)",
    -1: "не задано",
}


class Router:
    """Входящее MQTT-сообщение или telegram-команда -> эффекты (данные, не I/O)."""

    def __init__(
        self,
        log_topic_prefix: str = "aw/log/",
        whitelist_chat_ids: frozenset[str] = frozenset(),
        state_freshness: timedelta = timedelta(hours=2),
        plant_names: dict[int, str] | None = None,
    ) -> None:
        self._log_topic_prefix = log_topic_prefix
        self._whitelist = whitelist_chat_ids
        self._state_freshness = state_freshness
        # человеческие имена растений для метрик/легенд Grafana (issue #20),
        # конфигурируются env PLANT_NAMES; без имени — "plant<id>"
        self._plant_names = plant_names or {}
        self._state: _StateSnapshot | None = None
        self._online: str | None = None

    # ---------------------------------------------------------------- issue #14
    def handle_message(self, topic: str, payload: bytes, received_at_ns: int) -> list[LokiPush]:
        if not topic.startswith(self._log_topic_prefix):
            return []  # не лог-топик — обрабатывается отдельными методами ниже (issue #15)

        service = topic[len(self._log_topic_prefix):] or "unknown"
        line, level = _parse_log_payload(payload)
        labels = {"stack": STACK_LABEL, "service": service}
        metadata = {"level": level} if level else {}
        return [LokiPush(labels=labels, timestamp_ns=str(received_at_ns), line=line, metadata=metadata)]

    # ---------------------------------------------------------------- issue #18
    def handle_online_message(
        self, payload: bytes, received_at_ns: int
    ) -> list[LokiPush | TelegramBroadcast]:
        """aw/online (retained LWT ESP, issue #16): "1"/"0" -> лог-строка перехода в Loki
        + уведомление в чат.

        Логируем только смену состояния, не каждую доставку retained-сообщения —
        иначе ресабскрайб aw-server (реконнект к брокеру) плодил бы дубли той же
        строки без реального перехода ESP. Первое полученное значение (self._online
        ещё None) логируется в Loki — это текущий статус на момент старта aw-server —
        но в чат НЕ уходит: рестарт aw-server не должен спамить «ESP онлайн» без
        реального перехода. Уведомление в чат (замена старого «Esp started
        successfully» из телеграм-эпохи) — только на переходе с известного значения;
        LWT даёт и офлайн-сторону, которой раньше не было.
        "online" в structured metadata — не метка потока (сохраняем кардинальность
        {stack, service} низкой), но доступен LogQL `| unwrap` для панели статуса.
        """
        try:
            value = payload.decode("ascii").strip()
        except UnicodeDecodeError:
            # parse-with-default: не-ASCII в aw/online — мусор, а не переход;
            # молча игнорируем, как и любые значения кроме "0"/"1" ниже
            return []
        if value not in ("0", "1"):
            return []
        if value == self._online:
            return []
        previous = self._online
        self._online = value

        is_online = value == "1"
        labels = {"stack": STACK_LABEL, "service": ONLINE_SERVICE}
        metadata = {"level": "info" if is_online else "warning", "online": value}
        line = "ESP online" if is_online else "ESP offline"
        effects: list[LokiPush | TelegramBroadcast] = [
            LokiPush(labels=labels, timestamp_ns=str(received_at_ns), line=line, metadata=metadata)
        ]
        if previous is not None:
            effects.append(TelegramBroadcast(
                text="ESP снова онлайн." if is_online else "⚠️ ESP офлайн (сработал LWT брокера)."
            ))
        return effects

    # ---------------------------------------------------------------- issue #15: whitelist
    def is_allowed(self, chat_id: str) -> bool:
        return chat_id in self._whitelist

    # ---------------------------------------------------------------- issue #15: aw/event -> чат
    def handle_event_message(self, payload: bytes) -> list[TelegramBroadcast]:
        """{type, text} -> рассылка text во все whitelist-чаты. Битый/неполный JSON или
        отсутствие text — молча игнорируем (не роняем обработку, не шлём мусор в чат)."""
        try:
            data = json.loads(payload.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return []
        if not isinstance(data, dict):
            return []
        text = data.get("text")
        if not text:
            return []
        return [TelegramBroadcast(text=str(text))]

    # ---------------------------------------------------------------- issue #15: aw/state (retained)
    def handle_state_message(
        self, payload: bytes, received_at: datetime, retained: bool = False
    ) -> StateStored:
        """retained=True — доставка из retained-хранилища брокера при (ре)подписке,
        а не свежая публикация ESP: возраст неизвестен, свежим не считаем (иначе
        реконнект aw-server «омолаживал» бы стейт мёртвого ESP на state_freshness)."""
        if not payload:
            # MQTT-идиома очистки retained-сообщения — пустой payload, не ошибка формата
            # (см. README стека watering, "Проверка": mosquitto_pub -r -n). Считаем, что
            # состояния больше нет, а не пытаемся распарсить пустую строку как JSON.
            self._state = None
            return StateStored(ok=True)
        try:
            data = json.loads(payload.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            return StateStored(ok=False, reason=str(exc))
        if not isinstance(data, dict):
            return StateStored(ok=False, reason="payload — не JSON-объект")
        if retained:
            # Брокер переигрывает retained и при кратких реконнектах paho, не только
            # при рестарте aw-server. Если пейлоад совпадает с кэшем — это тот же
            # стейт, чей живой возраст мы уже знаем, не затираем его. Отличается —
            # стейт публиковался, пока нас не было: данные берём, возраст честно
            # неизвестен (ревью GLM). Метрики в Loki из retained не пушим (дубли).
            if self._state is not None and self._state.raw == data:
                return StateStored(ok=True)
            self._state = _StateSnapshot(raw=data, received_at=None)
            return StateStored(ok=True)
        self._state = _StateSnapshot(raw=data, received_at=received_at)
        return StateStored(ok=True, pushes=self._state_metric_pushes(data, received_at))

    def _state_metric_pushes(self, data: dict, received_at: datetime) -> tuple[LokiPush, ...]:
        """Живой стейт -> метрики для Grafana (issue #20): одна строка климата
        (esp-state, t/h уже поделены на 10 — в UART-протоколе они в десятых) и по
        строке на растение (esp-plant, имя из PLANT_NAMES для легенды)."""
        ts = str(int(received_at.timestamp() * 1_000_000_000))
        pushes: list[LokiPush] = []

        climate: dict = {}
        t = data.get("t")
        if isinstance(t, (int, float)):
            climate["t"] = t / 10
        h = data.get("h")
        if isinstance(h, (int, float)):
            climate["h"] = h / 10
        ram = data.get("ram")
        if isinstance(ram, (int, float)):
            climate["ram"] = ram
        if climate:
            pushes.append(LokiPush(
                labels={"stack": STACK_LABEL, "service": STATE_SERVICE},
                timestamp_ns=ts,
                line=json.dumps(climate, ensure_ascii=False),
            ))

        plants = data.get("p")
        if isinstance(plants, list):
            for p in plants:
                if not isinstance(p, dict) or not isinstance(p.get("id"), int):
                    continue
                plant_id = p["id"]
                line = {
                    "id": plant_id,
                    "name": self._plant_names.get(plant_id, f"plant{plant_id}"),
                    "moisture": p.get("or"),
                    "norm": p.get("m"),
                    "on": p.get("on"),
                }
                pushes.append(LokiPush(
                    labels={"stack": STACK_LABEL, "service": PLANT_SERVICE},
                    timestamp_ns=ts,
                    line=json.dumps(line, ensure_ascii=False),
                ))
        return tuple(pushes)

    # ---------------------------------------------------------------- issue #15: команды
    def handle_help(self, chat_id: str) -> CommandResult:
        if not self.is_allowed(chat_id):
            return CommandResult(reply_text=None, ignored=True)
        return CommandResult(reply_text=_HELP_TEXT)

    def handle_water(self, chat_id: str, args: list[str], now: datetime) -> CommandResult:
        return self._plant_command(chat_id, CMD_WATER, "/water", args, now)

    def handle_config(self, chat_id: str, args: list[str], now: datetime) -> CommandResult:
        return self._plant_command(chat_id, CMD_CONFIG, "/config", args, now)

    def handle_daily(self, chat_id: str, now: datetime) -> CommandResult:
        return self._simple_command(chat_id, CMD_DAILY, "Отправлена команда дневного полива.", now)

    def handle_checkvalves(self, chat_id: str, now: datetime) -> CommandResult:
        return self._simple_command(
            chat_id, CMD_CHECK_VALVES, "Отправлена команда проверки клапанов.", now
        )

    def handle_pump(self, chat_id: str, now: datetime) -> CommandResult:
        """Переключить активную помпу на другую (issue #22).

        Аргумента нет и эха от Mega нет: прошивка применяет команду, пишет в
        EEPROM и поднимает updated — новая активная помпа приезжает очередным
        aw/state и видна в /state. Обратная сторона такой краткости: две
        команды подряд возвращают на исходную помпу, и оба ответа выглядят
        одинаково успешно.
        """
        return self._simple_command(chat_id, CMD_SWITCH_PUMP, "Команда отправлена.", now)

    def handle_unstick(self, chat_id: str, args: list[str], now: datetime) -> CommandResult:
        """Отлипание по списку Залипших клапанов последнего дневного полива (issue #23).

        Список живёт на Mega, поэтому аргументов нет: Telegram по нажатию на
        команду их и не передаёт. Для отдельного растения есть /wakeup и /water.
        """
        if not self.is_allowed(chat_id):
            return CommandResult(reply_text=None, ignored=True)
        if args:
            return CommandResult(
                reply_text=(
                    "Неверный формат команды: /unstick без аргументов. "
                    "Для отдельного растения — /wakeup plantX и /water plantX Yml"
                )
            )
        return self._simple_command(
            chat_id, CMD_UNSTICK, "Команда отправлена: отлипание клапанов последнего /daily.", now
        )

    def handle_wakeup(self, chat_id: str, args: list[str], now: datetime) -> CommandResult:
        """Оживление залипшего клапана: щелчки всухую, помпа не запускается.

        Статус растения не проверяем — команда адресная, а дольше всех
        простаивает как раз клапан выключенного тумблером горшка.
        """
        if not self.is_allowed(chat_id):
            return CommandResult(reply_text=None, ignored=True)

        parsed = _parse_wakeup_command(args)
        if parsed is None:
            return CommandResult(
                reply_text=(
                    "Неверный формат команды. Примеры: /wakeup plant3 "
                    "или /wakeup plant3 5x1500 10x400"
                )
            )

        plant_id, long_cycles, long_on_ms, short_cycles, short_on_ms = parsed
        if not (
            0 <= plant_id < PLANTS_AMOUNT
            and 0 <= long_cycles <= MAX_WAKEUP_CYCLES
            and 0 <= short_cycles <= MAX_WAKEUP_CYCLES
            and 0 <= long_on_ms <= MAX_WAKEUP_ON_MS
            and 0 <= short_on_ms <= MAX_WAKEUP_ON_MS
        ):
            return CommandResult(
                reply_text=(
                    f"Отказ: id растения 0..{PLANTS_AMOUNT - 1}, "
                    f"циклов 0..{MAX_WAKEUP_CYCLES}, "
                    f"длительность 0..{MAX_WAKEUP_ON_MS}мс"
                )
            )

        payload = {
            COMMAND_KEY: CMD_WAKEUP,
            "timestamp": _timestamp(now),
            "plantId": plant_id,
            "longCycles": long_cycles,
            "longOnMs": long_on_ms,
            "shortCycles": short_cycles,
            "shortOnMs": short_on_ms,
        }
        return CommandResult(
            reply_text=self._ack_text(
                f"Команда отправлена: оживление plant{plant_id}, "
                f"{long_cycles}x{long_on_ms}ms + {short_cycles}x{short_on_ms}ms"
            ),
            cmd_payload=payload,
        )

    def handle_state(self, chat_id: str, now: datetime) -> CommandResult:
        if not self.is_allowed(chat_id):
            return CommandResult(reply_text=None, ignored=True)
        return CommandResult(reply_text=self._state_text(now))

    # ---------------------------------------------------------------- issue #15: планировщик бота
    def hourly_summary_text(self, now: datetime) -> str | None:
        """None — сводку слать не нужно (стейта нет, он из retained с неизвестным
        возрастом, или старше state_freshness)."""
        if self._state is None or self._state.received_at is None:
            return None
        age = now - self._state.received_at
        if age > self._state_freshness:
            return None
        return "Часовая сводка:\n" + _render_state(self._state.raw, age)

    # ---------------------------------------------------------------- internal
    def _plant_command(
        self, chat_id: str, esp_command: str, prefix: str, args: list[str], now: datetime
    ) -> CommandResult:
        if not self.is_allowed(chat_id):
            return CommandResult(reply_text=None, ignored=True)

        message = f"{prefix} {' '.join(args)}".rstrip()
        parsed = _parse_plant_amount_command(message, prefix)
        if parsed is None:
            return CommandResult(
                reply_text=f"Неверный формат команды. Пример: {prefix} plant3 50ml"
            )

        plant_id, amount = parsed
        # Границы значений (id растения, объём) — как на ESP/Mega (src/CommandParser.h,
        # src/State.h): без этой проверки на сервере пользователь узнал бы об отказе
        # только после round-trip до прошивки (или не узнал бы вовсе, если ESP молча
        # отбросит Команду).
        if not (0 <= plant_id < PLANTS_AMOUNT and 0 <= amount <= MAX_WATER_AMOUNT_ML):
            return CommandResult(
                reply_text=(
                    f"Отказ: id растения 0..{PLANTS_AMOUNT - 1}, "
                    f"объём 0..{MAX_WATER_AMOUNT_ML}мл"
                )
            )

        payload = {
            COMMAND_KEY: esp_command,
            "timestamp": _timestamp(now),
            "plantId": plant_id,
            "amountMl": amount,
        }
        return CommandResult(
            reply_text=self._ack_text(f"Команда отправлена: plant{plant_id}, {amount}мл"),
            cmd_payload=payload,
        )

    def _simple_command(self, chat_id: str, esp_command: str, ack_text: str, now: datetime) -> CommandResult:
        if not self.is_allowed(chat_id):
            return CommandResult(reply_text=None, ignored=True)
        payload = {COMMAND_KEY: esp_command, "timestamp": _timestamp(now)}
        return CommandResult(reply_text=self._ack_text(ack_text), cmd_payload=payload)

    def _ack_text(self, ack: str) -> str:
        """ESP подключён clean-session с QoS0 — Команду, опубликованную при офлайн-ESP,
        брокер просто выбрасывает. Подтверждать её без оговорки — ложный ACK (ревью GLM);
        статус берём из retained aw/online (LWT прошивки)."""
        if self._online == "0":
            return ack + "\n⚠️ ESP офлайн (aw/online=0) — команда до него не дойдёт."
        return ack

    def _state_text(self, now: datetime) -> str:
        if self._state is None:
            return "Стейта нет: с ESP ещё не пришёл ни один aw/state."
        if self._state.received_at is None:
            return (
                "Стейт из retained-хранилища брокера, возраст неизвестен "
                "(aw-server перезапускался; свежий придёт с очередным стейтом ESP):\n"
                + _render_state(self._state.raw, None)
            )
        age = now - self._state.received_at
        if age > self._state_freshness:
            minutes = int(age.total_seconds() // 60)
            return (
                f"Стейт устарел: последний пришёл {minutes} мин назад "
                f"(лимит свежести — {self._state_freshness})."
            )
        return _render_state(self._state.raw, age)


def _parse_log_payload(payload: bytes) -> tuple[str, str | None]:
    """Разбирает {ts, lvl, msg}. Битый/неполный JSON не роняет обработку — уходит raw-строкой,
    без уровня в structured metadata. ts из тела не трогаем — его ставит ESP, наш timestamp
    для Loki отдельный (см. Router.handle_message).
    """

    try:
        text = payload.decode("utf-8")
    except UnicodeDecodeError:
        return repr(payload), None

    try:
        data = json.loads(text)
    except (json.JSONDecodeError, ValueError):
        return text, None

    if not isinstance(data, dict) or "msg" not in data:
        return text, None

    level = data.get("lvl")
    level = str(level) if isinstance(level, (str, int)) else None
    return text, level


def _is_valid_integer(s: str) -> bool:
    return len(s) > 0 and s.isascii() and s.isdigit()


def _parse_plant_amount_command(message: str, prefix: str) -> tuple[int, int] | None:
    """Порт src/CommandParser.h::parsePlantAmountCommand на Python.

    Разбирает "<prefix> plantX Yml", например "/water plant3 50ml". Только формат;
    границы значений проверяет вызывающая сторона (см. _plant_command). Длина числа
    ограничена _MAX_NUMBER_DIGITS цифрами — защита от переполнения int (как на ESP).
    """

    expected_start = f"{prefix} plant"
    if not message.startswith(expected_start):
        return None
    if not message.endswith("ml"):
        return None

    space_pos = message.find(" ", len(expected_start))
    if space_pos < 0:
        return None

    plant_id_str = message[len(expected_start):space_pos]
    amount_str = message[space_pos + 1: len(message) - 2]
    if not (_is_valid_integer(plant_id_str) and _is_valid_integer(amount_str)):
        return None
    if len(plant_id_str) > _MAX_NUMBER_DIGITS or len(amount_str) > _MAX_NUMBER_DIGITS:
        return None

    return int(plant_id_str), int(amount_str)


def _parse_wakeup_phase(token: str) -> tuple[int, int] | None:
    """Разбирает фазу формулы "NxM" или "NxMms" -> (циклы, мс)."""
    if token.endswith("ms"):
        token = token[: -len("ms")]
    cycles_str, sep, ms_str = token.partition("x")
    if not sep:
        return None
    if not (_is_valid_integer(cycles_str) and _is_valid_integer(ms_str)):
        return None
    if len(cycles_str) > _MAX_NUMBER_DIGITS or len(ms_str) > _MAX_NUMBER_DIGITS:
        return None
    return int(cycles_str), int(ms_str)


def _parse_wakeup_command(args: list[str]) -> tuple[int, int, int, int, int] | None:
    """Разбирает аргументы "/wakeup plantX [AxBms CxDms]".

    Фазы задаются либо обе, либо ни одной: с одной фазой человек не понял бы,
    какая половина формулы осталась дефолтной. Только формат; границы значений
    проверяет вызывающая сторона (см. handle_wakeup).
    """
    if not args or len(args) == 2 or len(args) > 3:
        return None

    plant_id_str = args[0]
    if not plant_id_str.startswith("plant"):
        return None
    plant_id_str = plant_id_str[len("plant"):]
    if not _is_valid_integer(plant_id_str) or len(plant_id_str) > _MAX_NUMBER_DIGITS:
        return None
    plant_id = int(plant_id_str)

    if len(args) == 1:
        return (
            plant_id,
            WAKEUP_LONG_CYCLES,
            WAKEUP_LONG_ON_MS,
            WAKEUP_SHORT_CYCLES,
            WAKEUP_SHORT_ON_MS,
        )

    long_phase = _parse_wakeup_phase(args[1])
    short_phase = _parse_wakeup_phase(args[2])
    if long_phase is None or short_phase is None:
        return None
    return plant_id, long_phase[0], long_phase[1], short_phase[0], short_phase[1]


def _timestamp(now: datetime) -> str:
    return now.strftime("%Y-%m-%d %H:%M:%S")


def _plural_ru(n: int, one: str, few: str, many: str) -> str:
    if 11 <= n % 100 <= 14:
        return many
    last = n % 10
    if last == 1:
        return one
    if 2 <= last <= 4:
        return few
    return many


def _ago(seconds: int) -> str:
    if seconds < 0:
        # часы Mega прыгнули назад (пересинк NTP через esp_ntp) — возраст
        # считать не по чему, честнее сказать «только что», чем «-3 дня назад»
        return "только что"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes} мин назад"
    hours = minutes // 60
    if hours < 48:
        return f"{hours} {_plural_ru(hours, 'час', 'часа', 'часов')} назад"
    days = hours // 24
    return f"{days} {_plural_ru(days, 'день', 'дня', 'дней')} назад"


def _render_pumps(raw: dict) -> list[str]:
    """Блок помп из кадра Mega (issue #22): активная + результат последнего
    пуска каждой. Вердикт «резервная жива» человек выносит сам по этим числам,
    автоматики нет (см. ADR-0002) — поэтому и объём, и возраст: «pump1: 0мл»
    без времени одинаково врёт про «сдохла вчера» и «месяц не пробовалась».

    Возраст считаем в часах Mega (поле now из того же кадра), не сводя своё
    время с RTC ардуины. Всё читается через .get(): частично битый кадр не
    должен ронять /state (та же политика, что у остального рендера)."""

    active = raw.get("pmp")
    # type(...) is int, а не isinstance/in: 1.0 == 1 и True == 1, поэтому
    # проверка на вхождение пропустила бы float дальше, и он упал бы индексом
    # списка уже внутри рендера. Кадр aw/state retained, у брокера пока нет ACL
    # (issue #19) — один такой кадр вешал бы /state и часовую сводку до
    # следующего живого стейта (ревью GLM).
    if type(active) is not int or active not in (0, 1):
        return []

    ml = raw.get("pml")
    at = raw.get("pat")
    now_epoch = raw.get("now")

    lines = [f"Помпы: активна pump{active + 1}"]
    for idx in (active, 1 - active):
        role = "" if idx == active else " (резерв)"
        run_at = at[idx] if isinstance(at, list) and len(at) > idx else None
        if not isinstance(run_at, int) or run_at == 0:
            lines.append(f"  pump{idx + 1}{role}: не запускалась")
            continue
        volume = ml[idx] if isinstance(ml, list) and len(ml) > idx else None
        volume_text = f"{volume}мл" if isinstance(volume, int) else "объём неизвестен"
        if isinstance(now_epoch, int) and now_epoch > 0:
            lines.append(f"  pump{idx + 1}{role}: {volume_text}, {_ago(now_epoch - run_at)}")
        else:
            lines.append(f"  pump{idx + 1}{role}: {volume_text}, когда — неизвестно")
    return lines


def _render_state(raw: dict, age: timedelta | None) -> str:
    """Человекочитаемый рендер UART-стейта (src/State.h::serializeState). Сырые ключи
    (t, h, ram, p[].{id,on,or,m}) читаются с .get() — частично битый/неполный JSON
    не должен ронять /state или часовую сводку (MVP: остальное как есть, без валидации).
    age=None — возраст неизвестен (стейт из retained, см. handle_state_message)."""

    if age is None:
        lines = []
    else:
        minutes = int(age.total_seconds() // 60)
        lines = [f"(получен {minutes} мин назад)"]

    t = raw.get("t")
    if isinstance(t, (int, float)):
        lines.append(f"Температура: {t / 10:.1f}°C")
    h = raw.get("h")
    if isinstance(h, (int, float)):
        lines.append(f"Влажность воздуха: {h / 10:.1f}%")
    ram = raw.get("ram")
    if ram is not None:
        lines.append(f"RAM: {ram}")

    lines += _render_pumps(raw)

    plants = raw.get("p")
    if isinstance(plants, list) and plants:
        lines.append("Растения:")
        for p in plants:
            if not isinstance(p, dict):
                continue
            status = _PLANT_STATUS.get(p.get("on"), f"?{p.get('on')}")
            lines.append(
                f"  plant{p.get('id')}: {status}, влага={p.get('or')}, норма={p.get('m')}мл"
            )

    return "\n".join(lines)
