idf_component_register(
    SRCS
        "main.c"
        "usb_descriptors.c"
        "hid_telephony.c"
        "wifi_ws_bridge.c"
    INCLUDE_DIRS "."
    REQUIRES
        usb_device_uac
        esp_websocket_client
        esp_wifi
        esp_event
        esp_netif
        nvs_flash
        esp_timer
        json
)
