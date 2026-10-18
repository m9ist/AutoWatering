#ifndef STUCK_VALVES_H
#define STUCK_VALVES_H

// Залипшие клапаны Дневного полива и арифметика Отлипания (issue #23):
// чистая логика без Arduino-зависимостей (по образцу CmdHandler.h) —
// тестируется native (test/test_stuck_valves). Железо (Оживление, помпа,
// расходомер) — в прошивке, сюда приходят только числа.
//
// Диагноз ставится только по расходомеру: Amperage delta про линию клапанов,
// а не про воду, и врёт в обе стороны (DISCONNECTED при 85 мл, Оживление
// помогло при DISCONNECTED).
//
// Хеадеры C, а не <cstdio>: у avr-gcc нет libstdc++.
#include <stdint.h>
#include <stdio.h>

// Строки формата на AVR уходят во флеш: литерал в snprintf занял бы RAM,
// а её на Mega впритык.
#if defined(__AVR__)
#include <avr/pgmspace.h>
#define SV_SNPRINTF(buf, n, fmt, ...) \
  snprintf_P(buf, n, PSTR(fmt), ##__VA_ARGS__)
#else
#define SV_SNPRINTF(buf, n, fmt, ...) snprintf(buf, n, fmt, ##__VA_ARGS__)
#endif

namespace stuckvalves {

constexpr int kMaxPlants = 16;
// Залип: налилось меньше половины запрошенного. Тот же порог — успех
// тестовой порции Отлипания.
constexpr int kOkPercent = 50;
// Расходомер под подозрением: столько поливов подряд, и все почти по нулю.
// По одному-двум поливам датчик от клапана не отличить.
constexpr int kSensorSuspectMinWaterings = 3;
constexpr float kZeroMl = 1.0f;
// Тестовая порция Отлипания: доля нормы, но не меньше минимума — 2-3 мл
// тонут в шуме расходомера и разгоне помпы.
constexpr int kPortionPercent = 10;
constexpr int kPortionMinMl = 5;
constexpr int kMaxAttempts = 3;

inline bool isEnoughWater(int expectedMl, float realMl) {
  return realMl * 100 >= (float)expectedMl * kOkPercent;
}

// Тестовая порция Отлипания для нормы: max(10% с округлением вверх, 5 мл),
// но не больше самой нормы.
inline int testPortionMl(int normMl) {
  int portion = (normMl * kPortionPercent + 99) / 100;
  if (portion < kPortionMinMl) portion = kPortionMinMl;
  if (portion > normMl) portion = normMl;
  return portion;
}

// Сколько долить после успешной порции: норма минус всё, что уже реально
// налилось. Не меньше нуля.
inline int remainderMl(int normMl, float pouredMl) {
  float rest = (float)normMl - pouredMl;
  return rest > 0 ? (int)rest : 0;
}

// Длина, записанная snprintf в буфер size: он возвращает длину, которая была
// бы без обрезки, — по ней позиция ушла бы за конец буфера.
inline int clampLen(int written, int size) {
  if (written < 0 || size <= 0) return 0;
  return written < size ? written : size - 1;
}

struct Entry {
  uint8_t plantId;
  // номер помпы (1/2), если полив был Пробой резерва; 0 — активная помпа
  uint8_t probePump;
  // сколько налилось по расходомеру в Дневном поливе
  float pouredMl;
};

// Список Залипших клапанов последнего Дневного полива. Живёт только в RAM:
// после ребута пуст, сбрасывается новым Дневным поливом, /config и после
// Отлипания.
class Tracker {
 public:
  void beginDaily() {
    clear();
    waterings_ = 0;
    zeroWaterings_ = 0;
  }

  void recordDailyWatering(int plantId, int requestedMl, float realMl,
                           int probePump) {
    waterings_++;
    if (realMl < kZeroMl) zeroWaterings_++;
    if (isEnoughWater(requestedMl, realMl) || count_ >= kMaxPlants) return;
    entries_[count_].plantId = (uint8_t)plantId;
    entries_[count_].probePump = (uint8_t)probePump;
    entries_[count_].pouredMl = realMl;
    count_++;
  }

  // Все поливы почти по нулю: скорее отошёл расходомер, чем залипло всё
  // разом. Список тогда пуст, чтобы Отлипание не лило вслепую.
  bool flowSensorSuspected() const {
    return waterings_ >= kSensorSuspectMinWaterings &&
           zeroWaterings_ == waterings_;
  }

  int count() const { return flowSensorSuspected() ? 0 : count_; }
  const Entry& at(int i) const { return entries_[i]; }

  void clear() { count_ = 0; }

  // Строка ATTENTION для итога Дневного полива. Возвращает длину; 0 — тревоги
  // нет. Не влезшее в буфер обрезается.
  int formatAttention(char* buf, int size) const {
    if (size <= 0) return 0;
    buf[0] = '\0';
    if (flowSensorSuspected()) {
      return clampLen(SV_SNPRINTF(
          buf, size,
          "ATTENTION: flow sensor suspected - all %d waterings read ~0ml",
          waterings_), size);
    }
    if (count_ == 0) return 0;
    int pos = clampLen(SV_SNPRINTF(buf, size, "ATTENTION: stuck valves: "),
                       size);
    // Подсказка /unstick — смысл всей строки, место под неё держим заранее:
    // не влезшие растения заменяются на "...", а подсказка остаётся.
    const int limit = size - kTailReserve;
    bool truncated = false;
    for (int i = 0; i < count_; i++) {
      const Entry& e = entries_[i];
      const char* sep = i == 0 ? "" : ", ";
      int room = limit - pos;
      if (room <= 0) {
        truncated = true;
        break;
      }
      int written =
          e.probePump != 0
              ? SV_SNPRINTF(buf + pos, room,
                            "%splant%d (spare probe, pump %d may be dead)",
                            sep, e.plantId, e.probePump)
              : SV_SNPRINTF(buf + pos, room, "%splant%d", sep, e.plantId);
      if (written < 0 || written >= room) {
        buf[pos] = '\0';
        truncated = true;
        break;
      }
      pos += written;
    }
    if (limit <= 0) return pos;  // буфер меньше хвоста — как вышло
    // две ветки, а не "%s": на AVR литерал-аргумент лёг бы в RAM
    int tail = truncated
                   ? SV_SNPRINTF(buf + pos, size - pos, ", ... Run /unstick")
                   : SV_SNPRINTF(buf + pos, size - pos, ". Run /unstick");
    pos += clampLen(tail, size - pos);
    return pos;
  }

 private:
  // длина самого длинного хвоста ", ... Run /unstick" плюс нуль-терминатор
  static constexpr int kTailReserve = 19;

  Entry entries_[kMaxPlants];
  int count_ = 0;
  int waterings_ = 0;
  int zeroWaterings_ = 0;
};

}  // namespace stuckvalves

#endif  // STUCK_VALVES_H
