#include <StuckValves.h>
#include <unity.h>

#include <string>

using stuckvalves::isEnoughWater;
using stuckvalves::remainderMl;
using stuckvalves::testPortionMl;
using stuckvalves::Tracker;

void setUp() {}
void tearDown() {}

static std::string attention(const Tracker& t) {
  char buf[300];
  int len = t.formatAttention(buf, sizeof(buf));
  return std::string(buf, len);
}

// --- диагноз ---

void test_no_stuck_valves_gives_no_attention() {
  Tracker t;
  t.beginDaily();
  t.recordDailyWatering(0, 30, 32.0f, 0);
  t.recordDailyWatering(4, 40, 43.7f, 0);
  TEST_ASSERT_EQUAL(0, t.count());
  TEST_ASSERT_EQUAL_STRING("", attention(t).c_str());
}

void test_exactly_half_is_not_stuck_below_half_is() {
  Tracker t;
  t.beginDaily();
  t.recordDailyWatering(1, 40, 20.0f, 0);
  t.recordDailyWatering(2, 40, 19.6f, 0);
  TEST_ASSERT_EQUAL(1, t.count());
  TEST_ASSERT_EQUAL(2, t.at(0).plantId);
  TEST_ASSERT_EQUAL_FLOAT(19.6f, t.at(0).pouredMl);
}

void test_daily_log_2026_10_18() {
  // лог Дневного полива 18.10.2026 из issue #23
  Tracker t;
  t.beginDaily();
  t.recordDailyWatering(0, 30, 32.0f, 0);
  t.recordDailyWatering(1, 80, 0.2f, 2);
  t.recordDailyWatering(2, 40, 16.5f, 0);
  t.recordDailyWatering(3, 25, 22.8f, 0);
  t.recordDailyWatering(4, 40, 43.7f, 0);
  t.recordDailyWatering(5, 10, 7.7f, 0);
  t.recordDailyWatering(6, 40, 0.0f, 0);
  t.recordDailyWatering(7, 40, 33.0f, 0);
  TEST_ASSERT_FALSE(t.flowSensorSuspected());
  TEST_ASSERT_EQUAL(3, t.count());
  TEST_ASSERT_EQUAL_STRING(
      "ATTENTION: stuck valves: plant1 (spare probe, pump 2 may be dead), "
      "plant2, plant6. Run /unstick",
      attention(t).c_str());
}

void test_three_zero_waterings_suspect_flow_sensor() {
  Tracker t;
  t.beginDaily();
  t.recordDailyWatering(0, 30, 0.0f, 0);
  t.recordDailyWatering(1, 40, 0.3f, 0);
  t.recordDailyWatering(2, 40, 0.0f, 0);
  TEST_ASSERT_TRUE(t.flowSensorSuspected());
  TEST_ASSERT_EQUAL(0, t.count());
  TEST_ASSERT_EQUAL_STRING(
      "ATTENTION: flow sensor suspected - all 3 waterings read ~0ml",
      attention(t).c_str());
}

void test_two_zero_waterings_are_plain_stuck_valves() {
  Tracker t;
  t.beginDaily();
  t.recordDailyWatering(0, 30, 0.0f, 0);
  t.recordDailyWatering(1, 40, 0.0f, 0);
  TEST_ASSERT_FALSE(t.flowSensorSuspected());
  TEST_ASSERT_EQUAL(2, t.count());
}

void test_one_normal_watering_rules_out_sensor() {
  Tracker t;
  t.beginDaily();
  t.recordDailyWatering(0, 30, 0.0f, 0);
  t.recordDailyWatering(1, 40, 0.0f, 0);
  t.recordDailyWatering(2, 40, 0.0f, 0);
  t.recordDailyWatering(3, 40, 41.0f, 0);
  TEST_ASSERT_FALSE(t.flowSensorSuspected());
  TEST_ASSERT_EQUAL(3, t.count());
}

void test_begin_daily_forgets_previous_list() {
  Tracker t;
  t.beginDaily();
  t.recordDailyWatering(0, 30, 0.0f, 0);
  t.recordDailyWatering(1, 30, 0.0f, 0);
  t.recordDailyWatering(2, 30, 0.0f, 0);
  t.beginDaily();
  t.recordDailyWatering(5, 30, 1.0f, 0);
  TEST_ASSERT_FALSE(t.flowSensorSuspected());
  TEST_ASSERT_EQUAL(1, t.count());
  TEST_ASSERT_EQUAL(5, t.at(0).plantId);
}

void test_clear_forgets_list() {
  Tracker t;
  t.beginDaily();
  t.recordDailyWatering(0, 30, 0.0f, 0);
  t.clear();
  TEST_ASSERT_EQUAL(0, t.count());
}

void test_attention_truncation_keeps_unstick_hint() {
  // 16 растений на Пробе резерва — около 730 символов, в 300 не влезает
  Tracker t;
  t.beginDaily();
  for (int i = 0; i < 16; i++) t.recordDailyWatering(i, 40, 1.5f, 2);
  std::string s = attention(t);
  TEST_ASSERT_TRUE(s.size() < 300);
  const std::string tail = ", ... Run /unstick";
  TEST_ASSERT_TRUE(s.size() > tail.size());
  TEST_ASSERT_EQUAL_STRING(tail.c_str(), s.substr(s.size() - tail.size()).c_str());
  // обрезка по целому растению, а не посередине
  TEST_ASSERT_EQUAL_STRING(")", s.substr(s.size() - tail.size() - 1, 1).c_str());
}

void test_attention_tiny_buffer_is_safe() {
  Tracker t;
  t.beginDaily();
  t.recordDailyWatering(0, 40, 1.5f, 2);
  char buf[16];
  int len = t.formatAttention(buf, sizeof(buf));
  TEST_ASSERT_TRUE(len < (int)sizeof(buf));
  TEST_ASSERT_EQUAL('\0', buf[len]);
}

// --- арифметика Отлипания ---

void test_test_portion() {
  TEST_ASSERT_EQUAL(5, testPortionMl(25));
  TEST_ASSERT_EQUAL(8, testPortionMl(80));
  TEST_ASSERT_EQUAL(20, testPortionMl(200));
  TEST_ASSERT_EQUAL(5, testPortionMl(41));
  TEST_ASSERT_EQUAL(6, testPortionMl(51));
  TEST_ASSERT_EQUAL(3, testPortionMl(3));
}

void test_portion_success_boundary() {
  TEST_ASSERT_TRUE(isEnoughWater(8, 4.0f));
  TEST_ASSERT_FALSE(isEnoughWater(8, 3.9f));
}

void test_remainder() {
  // основной полив 16.5 + порция 5.2 при норме 40
  TEST_ASSERT_EQUAL(18, remainderMl(40, 16.5f + 5.2f));
  // несколько порций по нулю, третья прошла
  TEST_ASSERT_EQUAL(34, remainderMl(40, 0.2f + 0.0f + 0.4f + 5.1f));
  TEST_ASSERT_EQUAL(0, remainderMl(40, 40.0f));
  // норму уменьшили ниже уже налитого
  TEST_ASSERT_EQUAL(0, remainderMl(10, 16.5f));
}

int main() {
  UNITY_BEGIN();

  RUN_TEST(test_no_stuck_valves_gives_no_attention);
  RUN_TEST(test_exactly_half_is_not_stuck_below_half_is);
  RUN_TEST(test_daily_log_2026_10_18);
  RUN_TEST(test_three_zero_waterings_suspect_flow_sensor);
  RUN_TEST(test_two_zero_waterings_are_plain_stuck_valves);
  RUN_TEST(test_one_normal_watering_rules_out_sensor);
  RUN_TEST(test_begin_daily_forgets_previous_list);
  RUN_TEST(test_clear_forgets_list);
  RUN_TEST(test_attention_truncation_keeps_unstick_hint);
  RUN_TEST(test_attention_tiny_buffer_is_safe);
  RUN_TEST(test_test_portion);
  RUN_TEST(test_portion_success_boundary);
  RUN_TEST(test_remainder);

  return UNITY_END();
}
