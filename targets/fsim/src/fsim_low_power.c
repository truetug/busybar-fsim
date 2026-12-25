/* Подмена сервиса low_power: на хосте сна нет, блокировки — счётчик. Запись нужна canvas. */
#include <furi.h>
#include <low_power/low_power.h>

/* Настройки сна появились после 1.6 (6cc1de30, FW-1160): по их заголовку и отличаем версии */
#if __has_include(<low_power/low_power_common.h>)
#define FSIM_LOW_POWER_SLEEP_SETTINGS
#endif

struct LowPower {
    uint32_t locks;
#ifdef FSIM_LOW_POWER_SLEEP_SETTINGS
    LowPowerSleepSettings sleep;
#endif
};

void low_power_lock(LowPower* instance) {
    instance->locks++;
}

void low_power_unlock(LowPower* instance) {
    instance->locks--;
}

#ifdef FSIM_LOW_POWER_SLEEP_SETTINGS
/* Настройка хранится (её читают soft_off и /api/power/sleep), но сам fsim не засыпает */
LowPowerStatus low_power_get_sleep_settings(LowPower* instance, LowPowerSleepSettings* settings) {
    *settings = instance->sleep;
    return LowPowerStatusOk;
}

LowPowerStatus low_power_set_sleep_settings(LowPower* instance, LowPowerSleepSettings* settings) {
    instance->sleep = *settings;
    return LowPowerStatusOk;
}
#endif

int32_t low_power_srv(void* p) {
    UNUSED(p);
    LowPower* instance = calloc(1, sizeof(LowPower));
#ifdef FSIM_LOW_POWER_SLEEP_SETTINGS
    /* как на баре по умолчанию (low_power/settings/interface_v1.c): сон через 30 минут */
    instance->sleep.mode = LowPowerModeSleepAfterHoldoff;
    instance->sleep.holdoff_duration = 30 * 60 * 1000;
#endif
    furi_record_create(RECORD_LOW_POWER, instance);
    FSIM_SERVICE_PARK();
}
