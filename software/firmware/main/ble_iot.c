/* One bounded BLE-to-PC message relay. Keys and wake policy are owned by PC.
 * An ATT write acknowledgement is not an accepted application message. */
#include "ble_iot.h"
#include "network_service.h"
#include <string.h>
#include <stdio.h>
#include "esp_random.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "freertos/queue.h"
#include "freertos/semphr.h"
#include "host/ble_hs.h"
#define UUID_BYTES(last) 0x01,0xb1,0xa1,0x17,0xb8,0x62,0xcd,0x91,0xad,0x4c,0x78,0x6a,last,0xad,0x19,0xf8
static const ble_uuid128_t service_uuid=BLE_UUID128_INIT(UUID_BYTES(0x20));
static const ble_uuid128_t info_uuid=BLE_UUID128_INIT(UUID_BYTES(0x21));
static const ble_uuid128_t rx_uuid=BLE_UUID128_INIT(UUID_BYTES(0x22));
static const ble_uuid128_t ack_uuid=BLE_UUID128_INIT(UUID_BYTES(0x23));
static SemaphoreHandle_t lock;
static QueueHandle_t queue;
static uint16_t connection=BLE_HS_CONN_HANDLE_NONE;
static char nonce[33],payload[1025],status[280];
static size_t used;
static bool receiving,busy;
typedef struct {char nonce[33];char payload[1025];} message_t;
static bool hex(const char *s,size_t length) {if(!s||strlen(s)!=length)return false;for(size_t i=0;i<length;i++)if(!((s[i]>='0'&&s[i]<='9')||(s[i]>='a'&&s[i]<='f')))return false;return true;}
void ble_iot_connected(uint16_t conn)
{
 if(!lock||xSemaphoreTake(lock,pdMS_TO_TICKS(100))!=pdTRUE)return;
 connection=conn;used=0;receiving=false;busy=false;
 uint8_t random[16];esp_fill_random(random,sizeof(random));
 for(unsigned i=0;i<16;i++)snprintf(nonce+2*i,3,"%02x",random[i]);
 snprintf(status,sizeof(status),"{\"state\":\"idle\"}");xSemaphoreGive(lock);
}
void ble_iot_disconnected(void)
{
 if(!lock||xSemaphoreTake(lock,pdMS_TO_TICKS(100))!=pdTRUE)return;
 connection=BLE_HS_CONN_HANDLE_NONE;nonce[0]=0;used=0;receiving=false;busy=false;memset(payload,0,sizeof(payload));xSemaphoreGive(lock);
}
static int access(uint16_t conn,uint16_t attr,struct ble_gatt_access_ctxt *ctx,void *arg)
{
 (void)attr;
 struct ble_gap_conn_desc desc;
 if(ble_gap_conn_find(conn,&desc)!=0||!desc.sec_state.encrypted)return BLE_ATT_ERR_INSUFFICIENT_ENC;
 if(!lock||xSemaphoreTake(lock,pdMS_TO_TICKS(100))!=pdTRUE)return BLE_ATT_ERR_UNLIKELY;
 int rc=0;
 if(connection!=conn||nonce[0]==0)rc=BLE_ATT_ERR_INSUFFICIENT_AUTHOR;
 else if(ctx->op==BLE_GATT_ACCESS_OP_READ_CHR){
  char info[100];snprintf(info,sizeof(info),"{\"proto\":1,\"nonce\":\"%s\",\"max_bytes\":1024}",nonce);
  const char *text=arg==(void*)1?info:status;
  if(os_mbuf_append(ctx->om,text,strlen(text))!=0)rc=BLE_ATT_ERR_INSUFFICIENT_RES;
 }else if(ctx->op==BLE_GATT_ACCESS_OP_WRITE_CHR){
  uint8_t part[128];uint16_t length=OS_MBUF_PKTLEN(ctx->om);
  if(!length||length>sizeof(part)||ble_hs_mbuf_to_flat(ctx->om,part,sizeof(part),NULL)!=0)rc=BLE_ATT_ERR_INVALID_ATTR_VALUE_LEN;
  else if(busy)rc=BLE_ATT_ERR_UNLIKELY;
  else if(part[0]==1&&length==1){used=0;receiving=true;memset(payload,0,sizeof(payload));snprintf(status,sizeof(status),"{\"state\":\"receiving\"}");}
  else if(part[0]==2&&receiving&&length>1&&used+length-1<=1024){memcpy(payload+used,part+1,length-1);used+=length-1;}
  else if(part[0]==3&&length==1&&receiving&&used>0){
   message_t message={0};memcpy(message.nonce,nonce,sizeof(nonce));memcpy(message.payload,payload,used);receiving=false;
   if(memchr(payload,0,used)!=NULL||xQueueSend(queue,&message,0)!=pdTRUE)rc=BLE_ATT_ERR_UNLIKELY;
   else{busy=true;snprintf(status,sizeof(status),"{\"state\":\"waiting_pc\"}");}
   memset(payload,0,sizeof(payload));used=0;
  }else rc=BLE_ATT_ERR_VALUE_NOT_ALLOWED;
 }else rc=BLE_ATT_ERR_UNLIKELY;
 xSemaphoreGive(lock);return rc;
}
static const struct ble_gatt_svc_def services[]={
 {.type=BLE_GATT_SVC_TYPE_PRIMARY,.uuid=&service_uuid.u,.characteristics=(struct ble_gatt_chr_def[]){
  {.uuid=&info_uuid.u,.access_cb=access,.arg=(void*)1,.flags=BLE_GATT_CHR_F_READ|BLE_GATT_CHR_F_READ_ENC},
  {.uuid=&rx_uuid.u,.access_cb=access,.flags=BLE_GATT_CHR_F_WRITE|BLE_GATT_CHR_F_WRITE_ENC},
  {.uuid=&ack_uuid.u,.access_cb=access,.arg=(void*)2,.flags=BLE_GATT_CHR_F_READ|BLE_GATT_CHR_F_READ_ENC},{0}}},{0}};
const struct ble_gatt_svc_def *ble_iot_services(void){return services;}
void ble_iot_result(const cJSON *reply)
{
 if(!cJSON_IsObject(reply))return;
 const cJSON *n=cJSON_GetObjectItemCaseSensitive(reply,"nonce");
 if(!cJSON_IsString(n)||!hex(n->valuestring,32))return;
 char *json=cJSON_PrintUnformatted(reply);if(!json)return;
 if(strlen(json)<sizeof(status)&&lock&&xSemaphoreTake(lock,pdMS_TO_TICKS(100))==pdTRUE){
  if(connection!=BLE_HS_CONN_HANDLE_NONE&&strcmp(nonce,n->valuestring)==0){snprintf(status,sizeof(status),"%s",json);busy=false;}
  xSemaphoreGive(lock);
 }
 cJSON_free(json);
}
static bool valid_envelope_text(const char *text)
{
 if(!text)return false;
 size_t length=strnlen(text,1025);
 if(!length||length>1024)return false;
 bool in_string=false;unsigned depth=0;
 for(size_t i=0;i<length;i++){
  if(in_string&&text[i]=='\\'){
   if(i+5<length&&text[i+1]=='u'&&memcmp(text+i+2,"0000",4)==0)return false;
   ++i;continue;
  }
  if(text[i]=='"'){in_string=!in_string;continue;}
  if(in_string)continue;
  if(text[i]=='['||text[i]==']')return false;
  if(text[i]=='{'&&++depth>1)return false;
  if(text[i]=='}'){if(!depth)return false;--depth;}
 }
 return !in_string&&depth==0;
}
static void worker(void *unused)
{
 (void)unused;message_t message;
 while(xQueueReceive(queue,&message,portMAX_DELAY)==pdTRUE){
  /* Reject nesting before cJSON recursion on this bounded 4 KB worker stack. */
  cJSON *outer=valid_envelope_text(message.payload)?cJSON_ParseWithLengthOpts(message.payload,strlen(message.payload)+1,NULL,true):NULL;
  cJSON *body=outer?cJSON_GetObjectItemCaseSensitive(outer,"body"):NULL,*mac=outer?cJSON_GetObjectItemCaseSensitive(outer,"mac"):NULL;
  bool valid=cJSON_IsObject(outer)&&cJSON_GetArraySize(outer)==2&&cJSON_IsString(body)&&strlen(body->valuestring)<=640&&cJSON_IsString(mac)&&hex(mac->valuestring,64);
  cJSON *wire=valid?cJSON_CreateObject():NULL;
  if(wire){cJSON_AddStringToObject(wire,"type","iot.message");cJSON_AddNumberToObject(wire,"proto",1);cJSON_AddStringToObject(wire,"nonce",message.nonce);cJSON_AddStringToObject(wire,"body",body->valuestring);cJSON_AddStringToObject(wire,"mac",mac->valuestring);}
  char *json=wire?cJSON_PrintUnformatted(wire):NULL;
  bool sent=json&&strlen(json)<=2047&&network_service_queue_iot_message(json);
  if(!sent&&xSemaphoreTake(lock,pdMS_TO_TICKS(100))==pdTRUE){if(strcmp(nonce,message.nonce)==0){snprintf(status,sizeof(status),"{\"state\":\"%s\"}",valid?"offline":"rejected");busy=false;}xSemaphoreGive(lock);}
  cJSON_free(json);cJSON_Delete(wire);cJSON_Delete(outer);memset(&message,0,sizeof(message));
 }
}
esp_err_t ble_iot_start(void)
{
 if(lock)return ESP_OK;
 lock=xSemaphoreCreateMutex();
 if(!lock)return ESP_ERR_NO_MEM;
 queue=xQueueCreate(2,sizeof(message_t));
 if(!queue){vSemaphoreDelete(lock);lock=NULL;return ESP_ERR_NO_MEM;}
 if(xTaskCreate(worker,"ble_iot",4096,NULL,2,NULL)!=pdPASS){
  vQueueDelete(queue);vSemaphoreDelete(lock);queue=NULL;lock=NULL;return ESP_ERR_NO_MEM;
 }
 return ESP_OK;
}
