#include "nvs_flash.h"
#include "esp_log.h"

#include "uart_transport.h"
#include "usb_touch_hid.h"
#include "touch_player.h"
#include "ble_kbd_hid.h"
#include "wire_proto.h"

void app_main(void) {
    /* Silence any runtime log chatter on UART0 so binary framing stays 100% clean */
    esp_log_level_set("*", ESP_LOG_NONE);

    esp_err_t ret = nvs_flash_init();
    if (ret == ESP_ERR_NVS_NO_FREE_PAGES || ret == ESP_ERR_NVS_NEW_VERSION_FOUND) {
        ESP_ERROR_CHECK(nvs_flash_erase());
        ret = nvs_flash_init();
    }
    ESP_ERROR_CHECK(ret);

    /* 1. Start UART0 binary protocol transport (Core 0) */
    uart_transport_init();

    /* 2. Load OS profile from NVS ("usb_cfg"/"profile") & start USB OTG HID (Android or iOS) */
    usb_touch_hid_init();

    /* 3. Start Core-1 hard-real-time 200Hz touch micro-frame player (active in Android profile) */
    touch_player_init();

    /* 4. Start Core-0 NimBLE optional BLE HID (silent IDLE on boot) */
    ble_kbd_hid_init();

    /* 5. Announce boot completion with active OS profile to Mac host */
    uart_send_event(TOCO_EVT_BOOT_READY, (uint32_t)usb_hid_get_profile());
}
