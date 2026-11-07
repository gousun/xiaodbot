/* PC console BLE provisioning. Credentials never appear in reads or logs. */
#include "ble_provision.h"
#include "ble_iot.h"
#include "net_config.h"
#include "network_service.h"
#include "display_test.h"
#include <stdio.h>
#include <stdatomic.h>
#include <string.h>
#include "esp_random.h"
#include "esp_mac.h"
#include "esp_heap_caps.h"
#include "esp_timer.h"
#include "esp_attr.h"
#include "esp_system.h"
#include "device_control.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "freertos/semphr.h"
#include "nimble/nimble_port.h"
#include "nimble/nimble_port_freertos.h"
#include "host/ble_hs.h"
#include "host/ble_sm.h"
#include "host/ble_store.h"

/* Same store bootstrap used by ESP-IDF bleprph. */
void ble_store_config_init(void);
#include "host/util/util.h"
#include "services/gap/ble_svc_gap.h"
#include "services/gatt/ble_svc_gatt.h"

/* f819ad10-6a78-4cad-91cd-62b817a1b101; RX ...11, status ...12. */
#define UUID_BYTES(last) 0x01,0xb1,0xa1,0x17,0xb8,0x62,0xcd,0x91,0xad,0x4c,0x78,0x6a,last,0xad,0x19,0xf8
static const ble_uuid128_t svc_uuid=BLE_UUID128_INIT(UUID_BYTES(0x10));
static const ble_uuid128_t rx_uuid=BLE_UUID128_INIT(UUID_BYTES(0x11));
static const ble_uuid128_t status_uuid=BLE_UUID128_INIT(UUID_BYTES(0x12));
static SemaphoreHandle_t lock;
static atomic_bool initialized, synced;
static bool trial, submitted;
static bool iot_mode;
static int64_t iot_retry_at;
/* Survive a software/panic reset while starting BLE. The next boot must retain
 * Wi-Fi recovery instead of repeatedly trying a crashing controller start. */
RTC_NOINIT_ATTR static volatile uint32_t iot_start_marker;
#define IOT_START_MARKER 0x8764b1e5U
static bool iot_recovery_only;
static int64_t iot_stable_since;
static atomic_bool active, requested, close_requested;
static char request_id[33];
static int64_t cutover_at;
static uint8_t addr_type;
static atomic_uint connection=BLE_HS_CONN_HANDLE_NONE;
static atomic_uint until_ms;
static int64_t trial_deadline;
static uint32_t required_generation;
static char payload[701];
static size_t payload_length;
static net_config_t candidate;
static const char *state="idle";
static char device_name[24];

static void advertise(void);
static bool window_open(void)
{
    uint32_t now=(uint32_t)(esp_timer_get_time()/1000);
    uint32_t deadline=atomic_load(&until_ms);
    /* Zero means explicitly closed, including after 24.8 days of uptime. */
    return deadline!=0 && (int32_t)(deadline-now)>0;
}
static void clear_payload(void)
{
    memset(payload,0,sizeof(payload)); payload_length=0;
}

static int access(uint16_t conn,uint16_t attr,struct ble_gatt_access_ctxt *ctxt,void *arg)
{
    (void)attr;
    struct ble_gap_conn_desc desc;
    if (ble_gap_conn_find(conn,&desc)!=0 || !desc.sec_state.encrypted || !desc.sec_state.authenticated || desc.sec_state.key_size<16)
        return BLE_ATT_ERR_INSUFFICIENT_AUTHEN;
    if (!lock || xSemaphoreTake(lock,pdMS_TO_TICKS(100))!=pdTRUE) return BLE_ATT_ERR_UNLIKELY;
    int rc=0;
    if (!window_open()) rc=BLE_ATT_ERR_INSUFFICIENT_AUTHOR;
    else if (arg != NULL && ctxt->op==BLE_GATT_ACCESS_OP_READ_CHR) {
        char status[128];
        int n=snprintf(status,sizeof(status),"{\"proto\":2,\"state\":\"%s\",\"request_id\":\"%s\"}",state,request_id);
        if (n<0 || n>=(int)sizeof(status) || os_mbuf_append(ctxt->om,status,n)!=0) rc=BLE_ATT_ERR_INSUFFICIENT_RES;
    } else if (arg==NULL && ctxt->op==BLE_GATT_ACCESS_OP_WRITE_CHR) {
        uint8_t packet[21];
        uint16_t length=OS_MBUF_PKTLEN(ctxt->om);
        if (length<1 || length>sizeof(packet) || ble_hs_mbuf_to_flat(ctxt->om,packet,sizeof(packet),NULL)!=0)
            rc=BLE_ATT_ERR_INVALID_ATTR_VALUE_LEN;
        else if (trial) rc=BLE_ATT_ERR_UNLIKELY;
        else if (packet[0]==1 && length==17) {
            clear_payload();submitted=false;state="receiving";
            for (unsigned i=0;i<16;++i) snprintf(request_id+i*2,3,"%02x",packet[i+1]);
        }
        else if (packet[0]==2 && length>1 && strcmp(state,"receiving")==0 && payload_length+length-1<=700) {
            memcpy(payload+payload_length,packet+1,length-1); payload_length+=length-1;
        } else if (packet[0]==3 && length==1 && strcmp(state,"receiving")==0) {
            esp_err_t err=net_config_parse_json(payload,payload_length,&candidate);
            clear_payload();
            if (err!=ESP_OK) { state="invalid_config"; rc=BLE_ATT_ERR_VALUE_NOT_ALLOWED; }
            else { trial=true; submitted=false; trial_deadline=0; cutover_at=esp_timer_get_time()+1000000; until_ms=(uint32_t)(esp_timer_get_time()/1000)+60000; state="switching"; }
        } else if (packet[0]==4 && length==1) { clear_payload(); state="idle"; }
        else { clear_payload(); state="invalid_packet"; rc=BLE_ATT_ERR_VALUE_NOT_ALLOWED; }
        memset(packet,0,sizeof(packet));
    } else rc=BLE_ATT_ERR_UNLIKELY;
    xSemaphoreGive(lock);
    return rc;
}

static const struct ble_gatt_svc_def services[]={
    {.type=BLE_GATT_SVC_TYPE_PRIMARY,.uuid=&svc_uuid.u,
     .characteristics=(struct ble_gatt_chr_def[]){
        {.uuid=&rx_uuid.u,.access_cb=access,.flags=BLE_GATT_CHR_F_WRITE|BLE_GATT_CHR_F_WRITE_ENC|BLE_GATT_CHR_F_WRITE_AUTHEN},
        {.uuid=&status_uuid.u,.access_cb=access,.arg=(void*)1,.flags=BLE_GATT_CHR_F_READ|BLE_GATT_CHR_F_READ_ENC|BLE_GATT_CHR_F_READ_AUTHEN},
        {0}}}, {0}
};

static int gap_event(struct ble_gap_event *event,void *arg)
{
    (void)arg;
    switch(event->type) {
    case BLE_GAP_EVENT_CONNECT:
        if (event->connect.status==0) {
            connection=event->connect.conn_handle;
            ble_iot_connected(connection);
            /* Headless IoT uses encrypted SC plus application HMAC. Credentials
             * still require authenticated pairing in the explicit setup window. */
            ble_hs_cfg.sm_io_cap=window_open()?BLE_HS_IO_DISPLAY_ONLY:BLE_HS_IO_NO_INPUT_OUTPUT;
            ble_hs_cfg.sm_mitm=window_open()?1:0;
            (void)ble_gap_security_initiate(connection);
        } else advertise();
        break;
    case BLE_GAP_EVENT_DISCONNECT:
        connection=BLE_HS_CONN_HANDLE_NONE;
        ble_iot_disconnected();
        if (xSemaphoreTake(lock,pdMS_TO_TICKS(100))==pdTRUE) {
            clear_payload();
            if (!trial && strcmp(state,"receiving")==0) state="idle";
            xSemaphoreGive(lock);
        }
        display_test_provisioning_pin(0,false);
        advertise();
        break;
    case BLE_GAP_EVENT_ADV_COMPLETE: advertise(); break;
    case BLE_GAP_EVENT_PASSKEY_ACTION:
        if (event->passkey.params.action==BLE_SM_IOACT_DISP) {
            struct ble_sm_io io={.action=BLE_SM_IOACT_DISP,.passkey=esp_random()%1000000};
            display_test_provisioning_pin(io.passkey,true);
            (void)ble_sm_inject_io(event->passkey.conn_handle,&io);
        }
        break;
    default: break;
    }
    return 0;
}

static void advertise(void)
{
    if (!synced || (!iot_mode && !window_open()) || connection!=BLE_HS_CONN_HANDLE_NONE || ble_gap_adv_active()) return;
    struct ble_hs_adv_fields fields={0};
    fields.flags=BLE_HS_ADV_F_DISC_GEN|BLE_HS_ADV_F_BREDR_UNSUP;
    fields.uuids128=(ble_uuid128_t*)&svc_uuid;fields.num_uuids128=1;fields.uuids128_is_complete=1;
    if (ble_gap_adv_set_fields(&fields)!=0) return;
    memset(&fields,0,sizeof(fields));fields.name=(uint8_t*)device_name;fields.name_len=strlen(device_name);fields.name_is_complete=1;
    if (ble_gap_adv_rsp_set_fields(&fields)!=0) return;
    struct ble_gap_adv_params params={.conn_mode=BLE_GAP_CONN_MODE_UND,.disc_mode=BLE_GAP_DISC_MODE_GEN};
    (void)ble_gap_adv_start(addr_type,NULL,BLE_HS_FOREVER,&params,gap_event,NULL);
}

static void on_sync(void)
{
    if (ble_hs_util_ensure_addr(0)!=0 || ble_hs_id_infer_auto(0,&addr_type)!=0) return;
    synced=true; advertise();
}
static void host_task(void *unused)
{
    (void)unused;nimble_port_run();nimble_port_freertos_deinit();
}
/* A single owner manages both services. Normal IoT mode coexists with Wi-Fi;
 * credential setup retains the original acknowledged Wi-Fi shutdown/cutover. */
static esp_err_t stop_ble(void)
{
    if (!active) return ESP_OK;
    /* The host initializes its timers from nimble_port_run. Stopping before
     * sync can race that initialization and dereference a null callout. */
    if (!synced) return ESP_ERR_INVALID_STATE;
    until_ms=0;synced=false;
    if (ble_gap_adv_active()) (void)ble_gap_adv_stop();
    if (connection!=BLE_HS_CONN_HANDLE_NONE)
        (void)ble_gap_terminate(connection,BLE_ERR_REM_USER_CONN_TERM);
    int rc=nimble_port_stop();
    if (rc!=0) return ESP_FAIL;
    esp_err_t err=nimble_port_deinit();
    if (err==ESP_OK) {
        active=false;connection=BLE_HS_CONN_HANDLE_NONE;
        display_test_provisioning_pin(0,false);
        printf("RADIO_MODE ble_off internal_free=%u\n",
               (unsigned)heap_caps_get_free_size(MALLOC_CAP_INTERNAL|MALLOC_CAP_8BIT));
    }
    return err;
}
static esp_err_t start_ble(bool provisioning)
{
    if (provisioning && !network_service_radio_off()) return ESP_ERR_INVALID_STATE;
    if(!provisioning)state="iot_init_port";
    esp_err_t err=nimble_port_init();if (err!=ESP_OK) return err;
    if(!provisioning)state="iot_init_services";
    synced=false;connection=BLE_HS_CONN_HANDLE_NONE;
    ble_hs_cfg.sync_cb=on_sync;
    ble_hs_cfg.sm_io_cap=BLE_HS_IO_DISPLAY_ONLY;
    ble_hs_cfg.sm_mitm=provisioning?1:0;ble_hs_cfg.sm_sc=1;
    /* NimBLE's sc_only also requires authenticated level 4 on every GATT
     * access. Headless SC JustWorks uses encryption plus application HMAC;
     * credential setup retains level 4 and authenticated characteristics. */
    ble_hs_cfg.sm_sc_only=provisioning?1:0;ble_hs_cfg.sm_bonding=1;
    ble_hs_cfg.sm_our_key_dist=BLE_SM_PAIR_KEY_DIST_ENC|BLE_SM_PAIR_KEY_DIST_ID;
    ble_hs_cfg.sm_their_key_dist=BLE_SM_PAIR_KEY_DIST_ENC|BLE_SM_PAIR_KEY_DIST_ID;
    ble_hs_cfg.store_status_cb=ble_store_util_status_rr;
    ble_store_config_init();
    ble_svc_gap_init();ble_svc_gatt_init();
    int rc=ble_gatts_count_cfg(services);if (rc==0) rc=ble_gatts_add_svcs(services);
    if (rc==0) rc=ble_gatts_count_cfg(ble_iot_services());
    if (rc==0) rc=ble_gatts_add_svcs(ble_iot_services());
    if (rc!=0) { (void)nimble_port_deinit();return ESP_FAIL; }
    uint8_t address[6];
    if (esp_read_mac(address,ESP_MAC_BT)!=ESP_OK) memset(address,0,sizeof(address));
    (void)snprintf(device_name,sizeof(device_name),"Spheribot-%02X%02X",address[4],address[5]);
    (void)ble_svc_gap_device_name_set(device_name);
    iot_mode=!provisioning;
    active=true;until_ms=provisioning?(uint32_t)(esp_timer_get_time()/1000)+180000:0;
    if(!provisioning)state="iot_init_host";
    nimble_port_freertos_init(host_task);
    printf("RADIO_MODE ble_on internal_free=%u\n",
           (unsigned)heap_caps_get_free_size(MALLOC_CAP_INTERNAL|MALLOC_CAP_8BIT));
    return ESP_OK;
}
static void monitor_task(void *unused)
{
    (void)unused;
    int64_t offline_since=esp_timer_get_time();
    bool opening=false;
    for (;;) {
        vTaskDelay(pdMS_TO_TICKS(250));
        int64_t now=esp_timer_get_time();
        if (xSemaphoreTake(lock,pdMS_TO_TICKS(100))!=pdTRUE) continue;
        bool is_trial=trial;
        bool cutover=is_trial && active && now>=cutover_at;
        xSemaphoreGive(lock);
        if (cutover) {
            if (stop_ble()!=ESP_OK) continue; /* Never start Wi-Fi after failed teardown. */
            xSemaphoreTake(lock,portMAX_DELAY);
            trial_deadline=esp_timer_get_time()+45000000;
            state="connecting";
            xSemaphoreGive(lock);
        }
        xSemaphoreTake(lock,portMAX_DELAY);
        if (trial && !active) {
            if (!submitted) {
                submitted=network_service_try_config(&candidate,&required_generation)==ESP_OK;
                if (submitted) network_service_radio_enable(true);
            }
            if (submitted && network_service_config_connected(&candidate,required_generation)) {
                state=net_config_store(&candidate)==ESP_OK ? "connected" : "save_failed";
                if (strcmp(state,"connected")!=0) network_service_restore_config();
                trial=false;memset(&candidate,0,sizeof(candidate));offline_since=now;
            } else if (trial_deadline && now>=trial_deadline) {
                state="failed_restored";trial=false;memset(&candidate,0,sizeof(candidate));
                network_service_restore_config();network_service_radio_enable(true);offline_since=now;
            }
        }
        is_trial=trial;
        bool expired=active && !iot_mode && !window_open() && !trial;
        xSemaphoreGive(lock);
        if (is_trial) continue;
        if (atomic_exchange(&close_requested,false)) {
            opening=false;atomic_store(&requested,false);
            if (stop_ble()!=ESP_OK) {atomic_store(&close_requested,true);continue;}
            xSemaphoreTake(lock,portMAX_DELAY);
            clear_payload();if (strcmp(state,"receiving")==0) state="idle";
            xSemaphoreGive(lock);
            network_service_radio_enable(true);offline_since=now;continue;
        }
        if (expired) {
            if (stop_ble()!=ESP_OK) continue;
            xSemaphoreTake(lock,portMAX_DELAY);clear_payload();xSemaphoreGive(lock);
            network_service_radio_enable(true);offline_since=now;continue;
        }
        if (network_service_wifi_connected()) offline_since=now;
        bool force=atomic_exchange(&requested,false);
        if (active) {
            if(iot_mode&&iot_start_marker==IOT_START_MARKER&&now-iot_stable_since>=10000000)
                iot_start_marker=0;
            if (iot_mode && (force || now-offline_since>=20000000)) {
                if (stop_ble()!=ESP_OK) {atomic_store(&requested,force);continue;}
                iot_retry_at=now+30000000;
            } else {advertise();continue;}
        }
        if (!opening && !force && network_service_wifi_connected() && now>=iot_retry_at && now>=15000000) {
            if(iot_recovery_only){state="iot_recovery_only";continue;}
            if(device_control_ota_is_active())continue;
            /* Degrade to Wi-Fi-only instead of sacrificing audio/control memory. */
            unsigned free=heap_caps_get_free_size(MALLOC_CAP_INTERNAL|MALLOC_CAP_8BIT);
            if(free<48000){state="iot_low_memory";iot_retry_at=now+30000000;continue;}
            iot_start_marker=IOT_START_MARKER;
            iot_stable_since=now;
            esp_err_t err=start_ble(false);
            if(err==ESP_OK) {
                const int64_t deadline=esp_timer_get_time()+5000000;
                while(!synced&&esp_timer_get_time()<deadline)vTaskDelay(pdMS_TO_TICKS(20));
                if(!synced) {
                    /* Keep the recovery marker: a reboot must not repeat this
                     * startup. Do not tear down a partially started host. */
                    state="iot_init_host";iot_recovery_only=true;continue;
                }
            }
            if(err==ESP_OK && heap_caps_get_free_size(MALLOC_CAP_INTERNAL|MALLOC_CAP_8BIT)<20000) {
                if(stop_ble()!=ESP_OK) {state="iot_radio_error";continue;}
                err=ESP_ERR_NO_MEM;
            }
            state=err==ESP_OK?"iot_ready":"iot_radio_error";
            if(err!=ESP_OK){iot_start_marker=0;iot_retry_at=now+30000000;}
            continue;
        }
        if (force || (!opening && now-offline_since>=30000000)) {
            network_service_radio_enable(false);opening=true;
        }
        if (opening && network_service_radio_off()) {
            esp_err_t err=start_ble(true);opening=false;
            printf("BLE_PROVISION_INIT %s\n",esp_err_to_name(err));
            if (err!=ESP_OK) {
                xSemaphoreTake(lock,portMAX_DELAY);state="radio_error";xSemaphoreGive(lock);
                network_service_radio_enable(true);offline_since=now;
            }
        }
    }
}
esp_err_t ble_provision_open(void)
{
    if (!initialized || !lock) return ESP_ERR_INVALID_STATE;
    if (xSemaphoreTake(lock,pdMS_TO_TICKS(200))!=pdTRUE) return ESP_ERR_TIMEOUT;
    if (trial) {xSemaphoreGive(lock);return ESP_ERR_INVALID_STATE;}
    if (active && !iot_mode) until_ms=(uint32_t)(esp_timer_get_time()/1000)+180000;
    else atomic_store(&requested,true);
    xSemaphoreGive(lock);return ESP_OK;
}
esp_err_t ble_provision_close(void)
{
    if (!initialized || !lock) return ESP_OK;
    if (xSemaphoreTake(lock,pdMS_TO_TICKS(200))!=pdTRUE) return ESP_ERR_TIMEOUT;
    if (trial) {xSemaphoreGive(lock);return ESP_ERR_INVALID_STATE;}
    until_ms=0; /* Reject further GATT writes before USB can replace configuration. */
    atomic_store(&close_requested,true);
    xSemaphoreGive(lock);return ESP_OK;
}
esp_err_t ble_provision_start(void)
{
    if (initialized) return ESP_OK;
    esp_reset_reason_t reset=esp_reset_reason();
    bool crash_reset=reset==ESP_RST_PANIC||reset==ESP_RST_SW||reset==ESP_RST_INT_WDT||
                     reset==ESP_RST_TASK_WDT||reset==ESP_RST_WDT;
    iot_recovery_only=iot_start_marker==IOT_START_MARKER&&crash_reset;
    if(!iot_recovery_only)iot_start_marker=0;
    printf("BLE_IOT_BOOT reset=%d recovery=%d\n",(int)reset,iot_recovery_only?1:0);
    if(ble_iot_start()!=ESP_OK)return ESP_ERR_NO_MEM;
    lock=xSemaphoreCreateMutex();if (!lock) return ESP_ERR_NO_MEM;
    if (xTaskCreate(monitor_task,"ble_provision",6144,NULL,3,NULL)!=pdPASS) {
        vSemaphoreDelete(lock);lock=NULL;return ESP_ERR_NO_MEM;
    }
    initialized=true;return ESP_OK;
}
void ble_provision_status_json(char *output,size_t capacity)
{
    if (!lock || xSemaphoreTake(lock,pdMS_TO_TICKS(10))!=pdTRUE) {
        (void)snprintf(output,capacity,"\"provisioning_id\":\"\",\"provisioning_state\":\"idle\"");return;
    }
    (void)snprintf(output,capacity,"\"provisioning_id\":\"%s\",\"provisioning_state\":\"%s\",\"iot_ble\":{\"state\":\"%s\",\"active\":%s,\"connected\":%s,\"internal_free\":%u,\"largest\":%u}",request_id,state,state,
        active&&iot_mode?"true":"false",connection!=BLE_HS_CONN_HANDLE_NONE?"true":"false",
        (unsigned)heap_caps_get_free_size(MALLOC_CAP_INTERNAL|MALLOC_CAP_8BIT),
        (unsigned)heap_caps_get_largest_free_block(MALLOC_CAP_INTERNAL|MALLOC_CAP_8BIT));
    xSemaphoreGive(lock);
}
