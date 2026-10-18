// #define WITHOUT_ARDUINO

#include <ArduinoJson.h>
#include <ArduinoOTA.h>
#include <CmdHandler.h>
#include <CommandParser.h>
#include <Communication.h>
#include <ESP8266WiFi.h>
#include <EspLogger.h>
#include <PubSubClient.h>
#include <State.h>
#include <Timer.h>
#include <time.h>

// Блок из SecretHolder, чтобы не заводить лишний .h файл, нужно там реализовать
// эти методы
String ssid();
String wifiPasswork();
String mqttUser();
String mqttPassword();

// Брокер (homelab/stacks/mqtt, ADR-0001) — единственная точка подключения
// ESP наружу. Хост/порт не секрет (LAN-адрес, как и upload_port в
// platformio.ini), учётка esp — в SecretHolder.
const char* const MQTT_HOST = "192.168.1.146";
const uint16_t MQTT_PORT = 1883;
const char* const MQTT_TOPIC_ONLINE = "aw/online";
const char* const MQTT_TOPIC_LOG = "aw/log/esp";
// Команда от aw-server (issue #17), passthrough в UART после валидации границ
const char* const MQTT_TOPIC_CMD = "aw/cmd";
// Событие для человека (aw-server пересылает в Telegram) — отказы Команд,
// графики, сообщения от Mega (бывший logTelegram/arduino_tg)
const char* const MQTT_TOPIC_EVENT = "aw/event";
// последний Стейт от Mega, retained — aw-server отвечает /state и шлёт часовую
// сводку из него без похода на ESP
const char* const MQTT_TOPIC_STATE = "aw/state";
// сколько строк из RAM-кольца лога досылаем за один тик loop() — чтобы не
// блокировать UART-обмен с Mega при большой досылке после реконнекта
const uint8_t MQTT_FLUSH_LINES_PER_TICK = 3;

EspLogger logger;

// Обёртка PubSubClient под интерфейс ILogSink (см. EspLogger.h) — держит
// MQTT-специфику вне EspLogger.h.
class MqttLogSink : public ILogSink {
 public:
  MqttLogSink(PubSubClient& client, const char* topic)
      : client_(client), topic_(topic) {}
  bool connected() override { return client_.connected(); }
  bool publish(const char* json) override {
    return client_.publish(topic_, json);
  }

 private:
  PubSubClient& client_;
  const char* topic_;
};

WiFiClient mqttNetClient;
PubSubClient mqttClient(mqttNetClient);
MqttLogSink mqttLogSink(mqttClient, MQTT_TOPIC_LOG);

// реконнект по таймеру: одна попытка раз в интервал. Сам connect()
// синхронный — при молчащем хосте блокирует loop() на таймаут TCP
// (ограничен setTimeout в setup, ~2с) — честная цена PubSubClient,
// «неблокирующим» это не назвать, но пауза ограничена и редка (раз в 5с
// только пока брокер лежит).
Timer timerMqttReconnect;
const Duration intervalMqttReconnect = Timer::Seconds(5);

Communication comm = Communication(Serial, logger, true);

String getTimestamp() {
  time_t now = time(nullptr);
  struct tm timeinfo;
  localtime_r(&now, &timeinfo);

  char buffer[20];
  strftime(buffer, sizeof(buffer), "%Y-%m-%d %H:%M:%S", &timeinfo);
  return String(buffer);
}

void serialLog(const String& command, const String& s) {
#ifdef DEBUG_LOG
  JsonDocument json;
  json[COMMAND_KEY] = command;
  json[F("timestamp")] = getTimestamp();
  json[F("log")] = s;

  String sendJson;
  serializeJson(json, sendJson);
#ifdef WITHOUT_ARDUINO
  Serial.println(sendJson);
#else
  logger.println(sendJson);
  // Логи ESP уходят только в MQTT: Mega их всё равно игнорирует, а лишняя
  // отправка в UART, пока Mega минутами занята поливом, рвала связь (дневной
  // полив 25.09). В UART — только команды.
  if (command != String(ESP_COMMAND_LOG)) {
    comm.communicationSendMessage(sendJson);
  }
#endif
#endif
}

void serialLog(const String& s) { serialLog(ESP_COMMAND_LOG, s); }

// Отправка в ардуино команды с растением и объёмом (esp_water / esp_plant_conf)
void serialPlantCommand(const String& command, int id, int amount) {
  JsonDocument json;
  json[COMMAND_KEY] = command;
  json[F("timestamp")] = getTimestamp();
  json[F("plantId")] = id;
  json[F("amountMl")] = amount;

  String sendJson;
  serializeJson(json, sendJson);
  logger.println(sendJson);
  comm.communicationSendMessage(sendJson);
}

// Отправка в ардуино команды оживления клапана (esp_wakeup): id плюс формула
// прогона. Дефолты формулы подставляет aw-server — сюда всегда приезжают все
// четыре числа.
void serialWakeupCommand(int id, int longCycles, int longOnMs, int shortCycles,
                         int shortOnMs) {
  JsonDocument json;
  json[COMMAND_KEY] = ESP_COMMAND_WAKEUP;
  json[F("timestamp")] = getTimestamp();
  json[F("plantId")] = id;
  json[F("longCycles")] = longCycles;
  json[F("longOnMs")] = longOnMs;
  json[F("shortCycles")] = shortCycles;
  json[F("shortOnMs")] = shortOnMs;

  String sendJson;
  serializeJson(json, sendJson);
  logger.println(sendJson);
  comm.communicationSendMessage(sendJson);
}

void serialTimeSynced() {
  JsonDocument json;
  json[COMMAND_KEY] = ESP_COMMAND_TIME_SYNCED;
  json[F("timestamp")] = getTimestamp();
  time_t now = time(nullptr);
  struct tm timeinfo;
  // localtime, а не gmtime: в RTC ардуины и на экран должно уехать местное
  localtime_r(&now, &timeinfo);
  serializeTimeInfo(timeinfo, json);
  String sendJson;
  serializeJson(json, sendJson);
  logger.println(sendJson);
  comm.communicationSendMessage(sendJson);
}

void serialError(const String& s) { serialLog(ESP_COMMAND_LOG, s); }

String plantCommandRejectReason() {
  return (String)F("Rejected: plant id must be 0..") + (PLANTS_AMOUNT - 1) +
         F(", amount 0..") + MAX_WATER_AMOUNT_ML + F("ml");
}

// Границы значений проверяем ещё на ESP: на Mega int 16-битный, без этой
// проверки plant65536 усекался бы до валидного id. Mega проверяет тоже
// (защита своего протокола), но с менее внятным сообщением пользователю.
// Арифметика границ — в CmdHandler.h::isPlantCommandInBounds (тестируется
// native); эта функция остаётся Arduino-обёрткой с прежним сайд-эффектом
// (лог отказа) — вызывается из handleCmdMessage при разборе aw/cmd (issue #17).
bool checkPlantCommandBounds(int id, int amount) {
  if (cmdhandler::isPlantCommandInBounds(id, amount, PLANTS_AMOUNT,
                                         MAX_WATER_AMOUNT_ML)) {
    return true;
  }
  serialLog(plantCommandRejectReason());
  return false;
}

String wakeupCommandRejectReason() {
  return (String)F("Rejected: plant id must be 0..") + (PLANTS_AMOUNT - 1) +
         F(", cycles 0..") + MAX_WAKEUP_CYCLES + F(", on 0..") +
         MAX_WAKEUP_ON_MS + F("ms");
}

// Границы параметров оживления — та же схема, что у checkPlantCommandBounds:
// арифметика в CmdHandler.h (тестируется native), здесь Arduino-обёртка с
// логом отказа.
bool checkWakeupCommandBounds(int id, int longCycles, int longOnMs,
                              int shortCycles, int shortOnMs) {
  if (cmdhandler::isWakeupCommandInBounds(id, longCycles, longOnMs, shortCycles,
                                          shortOnMs, PLANTS_AMOUNT,
                                          MAX_WAKEUP_CYCLES,
                                          MAX_WAKEUP_ON_MS)) {
    return true;
  }
  serialLog(wakeupCommandRejectReason());
  return false;
}

bool isTimeInited() { return time(nullptr) > 1000000000; }

void checkWifi() {
  if (WiFi.status() == WL_CONNECTED) {
    return;
  }

  int i = 0;
  while (WiFi.status() != WL_CONNECTED) {  // Ожидаем подключения к Wi-Fi
    serialLog(F("Waiting wi-fi"));
    delay(1000);
    i++;
    if (i > 15) {
      serialLog(F("Unable to connect wifi, restart."));
      ESP.restart();
    }
  }

  // Выводим информацию о подключении
  serialLog(F("Connected to ") + ssid());
  serialLog(WiFi.localIP().toString());
}

// Одна попытка подключения к брокеру (без ожидания результата циклом —
// вызывается из mqttLoop() не чаще, чем раз в intervalMqttReconnect).
// LWT: aw/online=0 retained, qos1 — если ESP пропадёт без явного
// отключения, брокер сам выставит offline. После успешного коннекта явно
// публикуем aw/online=1 retained.
void mqttConnect() {
  bool ok =
      mqttClient.connect("esp-autowatering", mqttUser().c_str(),
                          mqttPassword().c_str(), MQTT_TOPIC_ONLINE,
                          /*willQos=*/1, /*willRetain=*/true, "0");
  if (ok) {
    mqttClient.publish(MQTT_TOPIC_ONLINE, "1", true);
    // Команда из aw/cmd, QoS1 (issue #17) — публикует aw-server только с
    // QoS0 (PubSubClient publish тоже без выбора QoS), но подписка на QoS1
    // задаёт верхнюю границу, если это изменится на стороне aw-server
    mqttClient.subscribe(MQTT_TOPIC_CMD, 1);
    serialLog(F("MQTT connected"));
  } else {
    serialLog((String)F("MQTT connect failed, rc=") + mqttClient.state());
  }
}

// aw/event — Событие для человека (доставляет aw-server в Telegram): отказы
// Команд, ASCII-графики, сообщения от Mega (бывший logTelegram/arduino_tg).
// При офлайне брокера публикация просто теряется (осознанно — в RAM-кольцо
// уходят только логи, см. EspLogger.h) — неудачу логируем через логгер.
void publishEvent(const char* type, const String& text) {
  JsonDocument json;
  json[F("type")] = type;
  json[F("text")] = text;
  String out;
  serializeJson(json, out);
  if (!mqttClient.publish(MQTT_TOPIC_EVENT, out.c_str())) {
    serialLog((String)F("Failed to publish aw/event: ") + out);
  }
}

// Обработка aw/cmd (issue #17): разбор и распознавание команды — в
// CmdHandler.h (тестируется native), границы id/объёма — через сохранённую
// checkPlantCommandBounds; форвард в UART — как раньше (serialPlantCommand /
// serialLog(ESP_COMMAND_*), сохранено с #13). Невалидная Команда — Событие-
// отказ в aw/event и лог.
void handleCmdMessage(const uint8_t* payload, unsigned int length) {
  cmdhandler::Decision d =
      cmdhandler::decideCmd((const char*)payload, length);
  switch (d.action) {
    case cmdhandler::Action::kWater:
    case cmdhandler::Action::kConfig:
      if (!checkPlantCommandBounds(d.plantId, d.amountMl)) {
        publishEvent("reject", plantCommandRejectReason());
        return;
      }
      serialPlantCommand(d.action == cmdhandler::Action::kWater
                             ? ESP_COMMAND_WATER_PLANT
                             : ESP_COMMAND_CONFIG_PLANT,
                         d.plantId, d.amountMl);
      return;
    case cmdhandler::Action::kDaily:
      serialLog(ESP_COMMAND_DAILY_TASK, F("From aw/cmd"));
      return;
    case cmdhandler::Action::kCheckValves:
      serialLog(ESP_COMMAND_CHECK_VALVES, F("From aw/cmd"));
      return;
    case cmdhandler::Action::kSwitchPump:
      serialLog(ESP_COMMAND_SWITCH_PUMP, F("From aw/cmd"));
      return;
    case cmdhandler::Action::kUnstick:
      serialLog(ESP_COMMAND_UNSTICK, F("From aw/cmd"));
      return;
    case cmdhandler::Action::kWakeup:
      if (!checkWakeupCommandBounds(d.plantId, d.longCycles, d.longOnMs,
                                    d.shortCycles, d.shortOnMs)) {
        publishEvent("reject", wakeupCommandRejectReason());
        return;
      }
      serialWakeupCommand(d.plantId, d.longCycles, d.longOnMs, d.shortCycles,
                          d.shortOnMs);
      return;
    case cmdhandler::Action::kReject:
    default:
      serialLog(d.reason);
      publishEvent("reject", d.reason);
      return;
  }
}

void onMqttMessage(char* topic, uint8_t* payload, unsigned int length) {
  if (strcmp(topic, MQTT_TOPIC_CMD) == 0) {
    handleCmdMessage(payload, length);
  }
}

// Первая строка loop(): неблокирующий реконнект по таймеру (без
// delay-циклов — при недоступном брокере UART-обмен с Mega не деградирует)
// и порционная досылка RAM-кольца лога после реконнекта.
void mqttLoop() {
  mqttClient.loop();
  if (!mqttClient.connected()) {
    if (timerMqttReconnect.expired()) {
      timerMqttReconnect.setDuration(intervalMqttReconnect);
      mqttConnect();
    }
    return;
  }

  // маркер потерь и досылка кольца — внутри flushPending (см. EspLogger.h)
  logger.flushPending(MQTT_FLUSH_LINES_PER_TICK);
}

void setupOTA() {
  ArduinoOTA.onStart([]() {
    String type;
    if (ArduinoOTA.getCommand() == U_FLASH) {
      type = F("sketch");
    } else {  // U_FS
      type = F("filesystem");
    }

    // NOTE: if updating FS this would be the place to unmount FS using FS.end()
    serialLog(F("Start updating ") + type);
  });
  ArduinoOTA.onEnd([]() { serialLog(F("End")); });
  ArduinoOTA.onProgress([](unsigned int progress, unsigned int total) {
    Serial.printf("Progress: %u%%\r", (progress / (total / 100)));
  });
  ArduinoOTA.onError([](ota_error_t error) {
    Serial.printf("Error[%u]: ", error);
    if (error == OTA_AUTH_ERROR) {
      Serial.println(F("Auth Failed"));
    } else if (error == OTA_BEGIN_ERROR) {
      Serial.println(F("Begin Failed"));
    } else if (error == OTA_CONNECT_ERROR) {
      Serial.println(F("Connect Failed"));
    } else if (error == OTA_RECEIVE_ERROR) {
      Serial.println(F("Receive Failed"));
    } else if (error == OTA_END_ERROR) {
      Serial.println(F("End Failed"));
    }
  });
  ArduinoOTA.begin();
}

void setup() {
#ifdef WITHOUT_ARDUINO
  Serial.begin(9600);  // для отладки
  delay(3000);
#else
  Serial.begin(115200);  // для общения с ардуино
#endif
  while (!Serial) {
  }

  // сток лога на MQTT подключаем сразу — до готовности WiFi/брокера строки
  // просто копятся в RAM-кольце EspLogger и досылаются после первого коннекта
  logger.setTimestampProvider(getTimestamp);
  logger.setSink(&mqttLogSink);

  serialLog("Start working");

  // Устанавливаем Wi-Fi модуль в режим клиента (STA)
  WiFi.mode(WIFI_STA);
  // Устанавливаем ssid и пароль от сети, подключаемся
  WiFi.begin(ssid(), wifiPasswork());
  checkWifi();
  setupOTA();

  // таймаут TCP-connect/read: PubSubClient::connect синхронный, без этого
  // молчащий хост держал бы loop() ~5с на каждой попытке реконнекта
  mqttNetClient.setTimeout(2000);
  mqttClient.setServer(MQTT_HOST, MQTT_PORT);
  mqttClient.setBufferSize(1024);  // state-JSON больше дефолтных 256Б (#17)
  mqttClient.setKeepAlive(30);
  mqttClient.setCallback(onMqttMessage);  // разбор входящих aw/cmd (#17)
  timerMqttReconnect.setDuration(intervalMqttReconnect);
  mqttConnect();

  serialLog(F("Start sync time"));
  // POSIX TZ: знак инвертирован, московское UTC+3 записывается как MSK-3
  configTime("MSK-3", F("ntp6.ntp-servers.net"), F("1.ru.pool.ntp.org"),
             F("ntp.ix.ru"));
  while (!isTimeInited()) {
    serialLog(F("Waiting for time sync..."));
    delay(1000);
  }
  serialTimeSynced();

  serialLog(F("Esp started successfully."));
}

void processMessageArduino(String message) {
  logger.println(getTimestamp());
  logger.println(message);
  JsonDocument doc;
  DeserializationError error = deserializeJson(doc, message);
  if (error != DeserializationError::Ok) {
    serialError((String)F("Can't deserialize ") + error.c_str());
    serialLog(message);
  } else {
    const char* command = doc[COMMAND_KEY];
    if ((String)ARDUINO_COMMAND_STATE == command) {
      // retained aw/state (issue #17): aw-server отвечает /state, шлёт
      // часовую сводку и пушит метрики в Loki (issue #20). Кадр Mega уходит
      // как есть — без deserializeState/serializeState туда-обратно: aw-server
      // читает ключи через .get(), лишние поля ("c","timestamp") не мешают
      if (!mqttClient.publish(MQTT_TOPIC_STATE, message.c_str(), true)) {
        serialLog((String)F("Failed to publish aw/state: ") + message);
      }
    } else if ((String)ARDUINO_SEND_TELEGRAM == command) {
      // раньше пересылалось в телеграм (logTelegram) — теперь Событие в
      // aw/event, доставляет aw-server (issue #17)
      const char* tgMessage = doc[F("message")];
      if (tgMessage == nullptr || tgMessage[0] == '\0') {
        // arduino_tg без message: aw-server молча дропает пустой text —
        // след должен остаться хотя бы в логах (ревью: «уведомление
        // исчезает без следа»)
        serialError(F("arduino_tg without message field"));
      } else {
        publishEvent("event", tgMessage);
      }
    } else {
      serialError((String)F("Unknown command ") + command);
      serialLog(message);
    }
  }
}

void loop() {
  mqttLoop();
  ArduinoOTA.handle();
  // todo вынести в другой поток? <<<<<<<<<<<<<<<<<<<<<<
  comm.communicationTick();
  if (comm.communicationHasMessage()) {
    processMessageArduino(comm.communicationGetMessage());
    return;
  }
}