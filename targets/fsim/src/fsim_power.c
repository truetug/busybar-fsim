/* Подмена сервиса power_srv: на хосте «питание от сети, 100%». Запись нужна gui первой. */
#include <furi.h>
#include <power/power_service/power.h>
#include <stdlib.h>

/* Предел заряда как настройка появился после 1.6 (7aea118d, FW-1329): вместе с настройками питания v2 */
#if __has_include(<power/power_service/settings/interface_v2.h>)
#define FSIM_POWER_CHARGE_LIMIT
#endif

struct Power {
#ifdef FSIM_POWER_CHARGE_LIMIT
    PowerChargeLimit charge_limit; /* calloc → PowerChargeLimitFull, как на баре по умолчанию */
#else
    uint32_t unused;
#endif
};

int32_t power_srv_app(void* p) {
    UNUSED(p);
    Power* instance = calloc(1, sizeof(Power));
    furi_record_create(RECORD_POWER, instance);
    FSIM_SERVICE_PARK();
}

#ifdef FSIM_POWER_CHARGE_LIMIT
/* Батареи нет: предел только хранится для /api/power/charging. Проценты считает сама прошивка (power_api_misc.c) */
void power_set_charge_limit(Power* power, PowerChargeLimit charge_limit) {
    power->charge_limit = charge_limit;
}

PowerChargeLimit power_get_charge_limit(Power* power) {
    return power->charge_limit;
}
#endif

/* Выключение на хосте — завершение процесса */
bool power_off(Power* power) {
    UNUSED(power);
    FURI_LOG_I("FsimPower", "power off");
    exit(0);
}
