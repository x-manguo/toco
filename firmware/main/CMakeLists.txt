idf_component_register(
    SRCS
        "app_main.c"
        "wire_proto.c"
        "uart_transport.c"
        "touch_player.c"
        "usb_touch_hid.c"
        "ble_kbd_hid.c"
    INCLUDE_DIRS "."
    REQUIRES
        driver
        esp_timer
        nvs_flash
        bt
        espressif__esp_tinyusb
)
