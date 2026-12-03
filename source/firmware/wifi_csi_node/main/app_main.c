/*
 * WiSense CSI receiver node.
 * Based on Espressif's csi_recv_router example (Apache-2.0).
 * Each ESP32 connects to the existing 2.4 GHz router, pings its gateway,
 * captures CSI from router packets, and streams measurements over UDP.
 */
#include <stdio.h>
#include <string.h>
#include <stdlib.h>
#include <errno.h>

#include "freertos/FreeRTOS.h"
#include "freertos/event_groups.h"
#include "freertos/queue.h"
#include "freertos/task.h"
#include "nvs_flash.h"
#include "esp_event.h"
#include "esp_log.h"
#include "esp_mac.h"
#include "esp_netif.h"
#include "esp_wifi.h"
#include "lwip/inet.h"
#include "lwip/sockets.h"
#include "ping/ping_sock.h"

#define WIFI_CONNECTED_BIT BIT0
#define WIFI_FAILED_BIT BIT1
#define WIFI_MAX_RETRIES 12

#define CSI_QUEUE_LENGTH 32
#define CSI_MAX_BYTES 256
#define CSI_UDP_PORT 3333
#define CSI_SAMPLE_HZ 20

static const char *TAG = "wisense_node";
static QueueHandle_t s_csi_queue;
static EventGroupHandle_t s_wifi_events;
static int s_wifi_retries;

typedef struct {
    uint8_t mac[6];
    int8_t rssi;
    uint8_t channel;
    uint32_t timestamp;
    uint8_t first_word_invalid;
    uint16_t length;
    uint8_t bytes[CSI_MAX_BYTES];
} csi_sample_t;

static void wifi_csi_rx_cb(void *ctx, wifi_csi_info_t *info)
{
    if (info == NULL || info->buf == NULL || info->len == 0) {
        return;
    }

    /* Keep only CSI from the connected router's BSSID. */
    if (ctx != NULL && memcmp(info->mac, ctx, 6) != 0) {
        return;
    }

    csi_sample_t sample = {0};
    memcpy(sample.mac, info->mac, sizeof(sample.mac));
    sample.rssi = info->rx_ctrl.rssi;
    sample.channel = info->rx_ctrl.channel;
    sample.timestamp = info->rx_ctrl.timestamp;
    sample.first_word_invalid = info->first_word_invalid;
    sample.length = info->len < CSI_MAX_BYTES ? info->len : CSI_MAX_BYTES;
    memcpy(sample.bytes, info->buf, sample.length);

    /* The Wi-Fi callback must stay fast; the network send happens in a task. */
    (void)xQueueSend(s_csi_queue, &sample, 0);
}

static void csi_udp_task(void *arg)
{
    const int sock = socket(AF_INET, SOCK_DGRAM, IPPROTO_IP);
    if (sock < 0) {
        ESP_LOGE(TAG, "UDP socket creation failed: errno %d", errno);
        vTaskDelete(NULL);
        return;
    }

    int broadcast = 1;
    (void)setsockopt(sock, SOL_SOCKET, SO_BROADCAST, &broadcast, sizeof(broadcast));

    struct sockaddr_in destination = {
        .sin_family = AF_INET,
        .sin_port = htons(CSI_UDP_PORT),
        .sin_addr.s_addr = htonl(INADDR_BROADCAST),
    };

    csi_sample_t sample;
    char packet[1800];
    for (;;) {
        if (xQueueReceive(s_csi_queue, &sample, portMAX_DELAY) != pdTRUE) {
            continue;
        }

        uint8_t node_mac[6] = {0};
        (void)esp_wifi_get_mac(WIFI_IF_STA, node_mac);
        int used = snprintf(packet, sizeof(packet),
                            "{\"node\":\"%02x:%02x:%02x:%02x:%02x:%02x\","
                            "\"ap\":\"%02x:%02x:%02x:%02x:%02x:%02x\","
                            "\"rssi\":%d,\"channel\":%u,\"device_us\":%lu,"
                            "\"first_word_invalid\":%u,\"csi\":[",
                            node_mac[0], node_mac[1], node_mac[2], node_mac[3], node_mac[4], node_mac[5],
                            sample.mac[0], sample.mac[1], sample.mac[2], sample.mac[3], sample.mac[4], sample.mac[5],
                            sample.rssi, sample.channel, (unsigned long)sample.timestamp,
                            (unsigned)sample.first_word_invalid);
        if (used < 0 || used >= (int)sizeof(packet)) {
            continue;
        }
        for (uint16_t i = 0; i < sample.length; ++i) {
            int n = snprintf(packet + used, sizeof(packet) - (size_t)used,
                             "%s%d", i ? "," : "", (int)(int8_t)sample.bytes[i]);
            if (n < 0 || n >= (int)(sizeof(packet) - (size_t)used)) {
                used = -1;
                break;
            }
            used += n;
        }
        if (used < 0) {
            continue;
        }
        int n = snprintf(packet + used, sizeof(packet) - (size_t)used, "]}");
        if (n < 0 || n >= (int)(sizeof(packet) - (size_t)used)) {
            continue;
        }
        used += n;
        (void)sendto(sock, packet, (size_t)used, 0,
                     (struct sockaddr *)&destination, sizeof(destination));
    }
}

static void wifi_csi_init(void)
{
    wifi_csi_config_t csi_config = {
        .lltf_en = true,
        .htltf_en = false,
        .stbc_htltf2_en = false,
        .ltf_merge_en = true,
        .channel_filter_en = true,
        .manu_scale = true,
        .shift = true,
    };
    static wifi_ap_record_t ap = {0};
    ESP_ERROR_CHECK(esp_wifi_sta_get_ap_info(&ap));
    ESP_ERROR_CHECK(esp_wifi_set_csi_config(&csi_config));
    ESP_ERROR_CHECK(esp_wifi_set_csi_rx_cb(wifi_csi_rx_cb, ap.bssid));
    ESP_ERROR_CHECK(esp_wifi_set_csi(true));
    ESP_LOGI(TAG, "CSI enabled for AP %02x:%02x:%02x:%02x:%02x:%02x",
             ap.bssid[0], ap.bssid[1], ap.bssid[2], ap.bssid[3], ap.bssid[4], ap.bssid[5]);
}

static void wifi_event_handler(void *arg, esp_event_base_t event_base,
                               int32_t event_id, void *event_data)
{
    if (event_base == WIFI_EVENT && event_id == WIFI_EVENT_STA_START) {
        ESP_ERROR_CHECK(esp_wifi_connect());
    } else if (event_base == WIFI_EVENT && event_id == WIFI_EVENT_STA_DISCONNECTED) {
        if (s_wifi_retries++ < WIFI_MAX_RETRIES) {
            ESP_LOGW(TAG, "Wi-Fi connection lost; retry %d/%d", s_wifi_retries, WIFI_MAX_RETRIES);
            ESP_ERROR_CHECK(esp_wifi_connect());
        } else {
            xEventGroupSetBits(s_wifi_events, WIFI_FAILED_BIT);
        }
    } else if (event_base == IP_EVENT && event_id == IP_EVENT_STA_GOT_IP) {
        ip_event_got_ip_t *event = (ip_event_got_ip_t *)event_data;
        ESP_LOGI(TAG, "Wi-Fi connected: " IPSTR, IP2STR(&event->ip_info.ip));
        s_wifi_retries = 0;
        xEventGroupSetBits(s_wifi_events, WIFI_CONNECTED_BIT);
    }
}

static void wifi_connect(void)
{
    s_wifi_events = xEventGroupCreate();
    ESP_ERROR_CHECK(s_wifi_events ? ESP_OK : ESP_ERR_NO_MEM);
    esp_netif_create_default_wifi_sta();
    wifi_init_config_t init = WIFI_INIT_CONFIG_DEFAULT();
    ESP_ERROR_CHECK(esp_wifi_init(&init));
    ESP_ERROR_CHECK(esp_event_handler_register(WIFI_EVENT, ESP_EVENT_ANY_ID, &wifi_event_handler, NULL));
    ESP_ERROR_CHECK(esp_event_handler_register(IP_EVENT, IP_EVENT_STA_GOT_IP, &wifi_event_handler, NULL));

    wifi_config_t config = {0};
    strlcpy((char *)config.sta.ssid, CONFIG_WISENSE_WIFI_SSID, sizeof(config.sta.ssid));
    strlcpy((char *)config.sta.password, CONFIG_WISENSE_WIFI_PASSWORD,
            sizeof(config.sta.password));
    config.sta.pmf_cfg.capable = true;
    ESP_ERROR_CHECK(esp_wifi_set_mode(WIFI_MODE_STA));
    ESP_ERROR_CHECK(esp_wifi_set_config(WIFI_IF_STA, &config));
    ESP_ERROR_CHECK(esp_wifi_start());
    ESP_ERROR_CHECK(esp_wifi_set_ps(WIFI_PS_NONE));

    EventBits_t bits = xEventGroupWaitBits(s_wifi_events,
                                           WIFI_CONNECTED_BIT | WIFI_FAILED_BIT,
                                           pdFALSE, pdFALSE, pdMS_TO_TICKS(30000));
    ESP_ERROR_CHECK((bits & WIFI_CONNECTED_BIT) ? ESP_OK : ESP_FAIL);
}

static void start_gateway_ping(void)
{
    esp_netif_t *netif = esp_netif_get_handle_from_ifkey("WIFI_STA_DEF");
    esp_netif_ip_info_t ip = {0};
    ESP_ERROR_CHECK(esp_netif_get_ip_info(netif, &ip));

    esp_ping_config_t config = ESP_PING_DEFAULT_CONFIG();
    config.count = 0;
    config.interval_ms = 1000 / CSI_SAMPLE_HZ;
    config.task_stack_size = 3072;
    config.data_size = 1;
    config.target_addr.u_addr.ip4.addr = ip4_addr_get_u32(&ip.gw);
    config.target_addr.type = ESP_IPADDR_TYPE_V4;

    esp_ping_callbacks_t callbacks = {0};
    esp_ping_handle_t handle = NULL;
    ESP_ERROR_CHECK(esp_ping_new_session(&config, &callbacks, &handle));
    ESP_ERROR_CHECK(esp_ping_start(handle));
    ESP_LOGI(TAG, "Pinging gateway " IPSTR " at %d Hz; UDP telemetry port %d",
             IP2STR(&ip.gw), CSI_SAMPLE_HZ, CSI_UDP_PORT);
}

void app_main(void)
{
    esp_err_t ret = nvs_flash_init();
    if (ret == ESP_ERR_NVS_NO_FREE_PAGES || ret == ESP_ERR_NVS_NEW_VERSION_FOUND) {
        ESP_ERROR_CHECK(nvs_flash_erase());
        ret = nvs_flash_init();
    }
    ESP_ERROR_CHECK(ret);
    ESP_ERROR_CHECK(esp_netif_init());
    ESP_ERROR_CHECK(esp_event_loop_create_default());

    s_csi_queue = xQueueCreate(CSI_QUEUE_LENGTH, sizeof(csi_sample_t));
    ESP_ERROR_CHECK(s_csi_queue ? ESP_OK : ESP_ERR_NO_MEM);
    xTaskCreate(csi_udp_task, "wisense_udp", 6144, NULL, 5, NULL);

    wifi_connect();
    uint8_t mac[6] = {0};
    ESP_ERROR_CHECK(esp_wifi_get_mac(WIFI_IF_STA, mac));
    ESP_LOGI(TAG, "WiSense receiver node %02x:%02x:%02x:%02x:%02x:%02x online",
             mac[0], mac[1], mac[2], mac[3], mac[4], mac[5]);
    wifi_csi_init();
    start_gateway_ping();
}
