#ifndef CMD_HANDLER_H
#define CMD_HANDLER_H

// Разбор Команды из aw/cmd (issue #17): чистая логика без Arduino-зависимостей
// (по образцу LogRing.h) — тестируется native (test/test_cmd_handler).
// ArduinoJson — не Arduino-специфичная библиотека (чистый C++), собирается и
// на десктопе без Arduino.h.
//
// Разбито на два независимых шага, как и было при telegram-канале (issue
// #13): decideCmd() распознаёт команду и достаёт поля (без проверки границ),
// isPlantCommandInBounds() — отдельно чистая версия проверки границ id/объёма.
// EspMain.cpp вызывает их через checkPlantCommandBounds (сохранённая функция,
// её сайд-эффект — serialLog на отказ — не меняем) и добавляет aw/event.
//
// Имена команд дублируют src/State.h (COMMAND_KEY="c", ESP_COMMAND_*) — не
// подключаем реальный State.h напрямую, потому что он тянет Ds1302.h/Time.h
// (Arduino-only). Если имена команд в State.h поменяются, обновить и тут (то
// же соглашение, что в server/aw_server/core.py про #17 — контракт передаётся
// байт в байт, не переформатируется).
#include <ArduinoJson.h>

#include <cstdio>
#include <cstring>

namespace cmdhandler {

constexpr const char* kCmdWater = "esp_water";
constexpr const char* kCmdConfig = "esp_plant_conf";
constexpr const char* kCmdDaily = "esp_daily";
constexpr const char* kCmdCheckValves = "esp_check_valves";
constexpr const char* kCmdSwitchPump = "esp_pump";
constexpr const char* kCmdWakeup = "esp_wakeup";
constexpr const char* kCmdUnstick = "esp_unstick";

enum class Action {
  kWater,        // форвард в UART: serialPlantCommand(ESP_COMMAND_WATER_PLANT, ...)
  kConfig,       // форвард в UART: serialPlantCommand(ESP_COMMAND_CONFIG_PLANT, ...)
  kDaily,        // форвард в UART без id/amount
  kCheckValves,  // форвард в UART без id/amount
  kSwitchPump,   // форвард в UART без id/amount: переключить активную помпу
  kWakeup,       // форвард в UART: оживление клапана, id + формула прогона
  kUnstick,      // форвард в UART без id/amount: Отлипание (issue #23)
  kReject,       // отказ на уровне JSON/имени команды, текст — в reason
};

struct Decision {
  Action action = Action::kReject;
  // для kWater/kConfig — как есть в Команде, границы НЕ проверены (это
  // отдельно, см. isPlantCommandInBounds ниже); -1, если поле отсутствует
  long plantId = -1;
  long amountMl = -1;
  // для kWakeup — формула прогона оживления, границы тоже НЕ проверены
  // (см. isWakeupCommandInBounds); -1, если поле отсутствует
  long longCycles = -1;
  long longOnMs = -1;
  long shortCycles = -1;
  long shortOnMs = -1;
  // человекочитаемый текст отказа (для aw/event type=reject и лога),
  // заполнен только при action == kReject
  char reason[96] = "";
};

// Распознаёт команду и достаёт plantId/amountMl. Границы значений здесь не
// проверяются — вызывающая сторона обязана прогнать kWater/kConfig через
// isPlantCommandInBounds (или checkPlantCommandBounds на ESP) перед форвардом.
inline Decision decideCmd(const char* payload, size_t length) {
  Decision d;
  JsonDocument doc;
  DeserializationError err = deserializeJson(doc, payload, length);
  if (err) {
    snprintf(d.reason, sizeof(d.reason), "Bad JSON in aw/cmd: %s",
             err.c_str());
    return d;
  }

  const char* command = doc["c"];
  if (command == nullptr) {
    snprintf(d.reason, sizeof(d.reason), "aw/cmd: missing 'c'");
    return d;
  }

  bool isWater = strcmp(command, kCmdWater) == 0;
  bool isConfig = strcmp(command, kCmdConfig) == 0;
  if (isWater || isConfig) {
    d.action = isWater ? Action::kWater : Action::kConfig;
    d.plantId = doc["plantId"] | -1L;
    d.amountMl = doc["amountMl"] | -1L;
    return d;
  }

  if (strcmp(command, kCmdDaily) == 0) {
    d.action = Action::kDaily;
    return d;
  }
  if (strcmp(command, kCmdCheckValves) == 0) {
    d.action = Action::kCheckValves;
    return d;
  }
  if (strcmp(command, kCmdSwitchPump) == 0) {
    d.action = Action::kSwitchPump;
    return d;
  }
  if (strcmp(command, kCmdUnstick) == 0) {
    d.action = Action::kUnstick;
    return d;
  }
  if (strcmp(command, kCmdWakeup) == 0) {
    d.action = Action::kWakeup;
    d.plantId = doc["plantId"] | -1L;
    d.longCycles = doc["longCycles"] | -1L;
    d.longOnMs = doc["longOnMs"] | -1L;
    d.shortCycles = doc["shortCycles"] | -1L;
    d.shortOnMs = doc["shortOnMs"] | -1L;
    return d;
  }

  // esp_graphs больше не существует (issue #20: графики строит Grafana из
  // aw/state) — упадёт сюда как неизвестная команда
  snprintf(d.reason, sizeof(d.reason), "Unknown aw/cmd command: %s", command);
  return d;
}

// Чистая версия проверки границ id/объёма — та же логика, что раньше жила
// прямо в checkPlantCommandBounds (EspMain.cpp, issue #13). plantsAmount/
// maxWaterAmountMl передаются вызывающей стороной (см. PLANTS_AMOUNT/
// MAX_WATER_AMOUNT_ML из src/State.h) — этот модуль их не хардкодит заново.
inline bool isPlantCommandInBounds(long id, long amountMl, int plantsAmount,
                                   int maxWaterAmountMl) {
  return id >= 0 && id < plantsAmount && amountMl >= 0 &&
         amountMl <= maxWaterAmountMl;
}

// Чистая версия проверки границ оживления. Дефолты формулы сюда не приезжают:
// aw-server всегда шлёт все четыре числа (свои дефолты он подставляет сам),
// а с кнопки прошивка берёт WAKEUP_* из src/State.h — этот модуль ни те, ни
// другие не хардкодит. maxCycles/maxOnMs — MAX_WAKEUP_CYCLES/MAX_WAKEUP_ON_MS.
inline bool isWakeupCommandInBounds(long id, long longCycles, long longOnMs,
                                    long shortCycles, long shortOnMs,
                                    int plantsAmount, int maxCycles,
                                    int maxOnMs) {
  return id >= 0 && id < plantsAmount && longCycles >= 0 &&
         longCycles <= maxCycles && shortCycles >= 0 &&
         shortCycles <= maxCycles && longOnMs >= 0 && longOnMs <= maxOnMs &&
         shortOnMs >= 0 && shortOnMs <= maxOnMs;
}

}  // namespace cmdhandler

#endif  // CMD_HANDLER_H
