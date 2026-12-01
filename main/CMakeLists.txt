idf_component_register(
    SRCS
        "main.c"
        "usb_descriptors.c"
        "hid_telephony.c"
        "udp_audio.c"
        "wifi_ws_bridge.c"
    INCLUDE_DIRS "."
    WHOLE_ARCHIVE
    REQUIRES
        usb_device_uac
        espressif__tinyusb
        esp_websocket_client
        esp_http_server
        esp_wifi
        esp_event
        esp_netif
        lwip
        nvs_flash
        esp_timer
        json
)

# With CONFIG_USB_DEVICE_UAC_AS_PART=y, main/ provides tusb_config.h and usb_descriptors.c.
# Wire main/ and usb_device_uac's tusb_uac/ helper headers into TinyUSB's public includes.
idf_component_get_property(tusb_lib espressif__tinyusb COMPONENT_LIB)
idf_component_get_property(uac_dir  espressif__usb_device_uac COMPONENT_DIR)
if(tusb_lib AND uac_dir)
    target_include_directories(${tusb_lib} BEFORE PUBLIC
        "${COMPONENT_DIR}"
        "${uac_dir}/tusb_uac")
endif()

