#include "robot_iot.h"
#include "json_boundary.h"
#include <stdio.h>
#include <string.h>
#include <math.h>
#include "cJSON.h"
#include "esp_random.h"
#include "nvs.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "freertos/event_groups.h"
#include "nimble/nimble_port.h"
#include "nimble/nimble_port_freertos.h"
#include "host/ble_hs.h"
#include "host/ble_store.h"
#include "host/ble_sm.h"
#include "host/util/util.h"
#include "services/gap/ble_svc_gap.h"
#include "services/gatt/ble_svc_gatt.h"
#include "psa/crypto.h"
void ble_store_config_init(void);
#define UUID_BYTES(last) 0x01,0xb1,0xa1,0x17,0xb8,0x62,0xcd,0x91,0xad,0x4c,0x78,0x6a,last,0xad,0x19,0xf8
static const ble_uuid128_t discovery_uuid=BLE_UUID128_INIT(UUID_BYTES(0x10)),service_uuid=BLE_UUID128_INIT(UUID_BYTES(0x20)),info_uuid=BLE_UUID128_INIT(UUID_BYTES(0x21)),rx_uuid=BLE_UUID128_INIT(UUID_BYTES(0x22)),status_uuid=BLE_UUID128_INIT(UUID_BYTES(0x23));
#define SYNC_BIT 1U
#define SCAN_BIT 2U
#define CONNECT_BIT 4U
#define ENCRYPT_BIT 8U
#define OP_BIT 16U
#define CLOSE_BIT 32U
static EventGroupHandle_t events;
static robot_iot_config_t config;
static uint8_t own_type;
static ble_addr_t target;
static bool found;
static uint16_t connection=BLE_HS_CONN_HANDLE_NONE,start_handle,end_handle,info_handle,rx_handle,status_handle;
static int operation_error;
static char read_buffer[600];
 static size_t read_used;
static uint32_t boot_id,counter;
static char last_id[49],pending[641];
static cJSON *parse_flat_object(const char *text,size_t maximum)
{
 if(!text)return NULL;
 size_t length=strnlen(text,maximum+1);
 if(length>maximum||!json_text_within_depth(text,length,1))return NULL;
 return cJSON_ParseWithLengthOpts(text,length+1,NULL,true);
}
static bool wait_bit(EventBits_t bit,unsigned ms){return (xEventGroupWaitBits(events,bit,pdTRUE,pdFALSE,pdMS_TO_TICKS(ms))&bit)!=0;
 }
static void complete(int status){operation_error=status;
 xEventGroupSetBits(events,OP_BIT);
 }
static int gap(struct ble_gap_event *event,void *arg)
{
 (void)arg;
 if(event->type==BLE_GAP_EVENT_DISC){struct ble_hs_adv_fields fields={0};
 if(ble_hs_adv_parse_fields(&fields,event->disc.data,event->disc.length_data)==0){for(unsigned i=0;i<fields.num_uuids128;i++)if(ble_uuid_cmp(&fields.uuids128[i].u,&discovery_uuid.u)==0){target=event->disc.addr;
 found=true;
 /* NimBLE cancel is synchronous and does not emit DISC_COMPLETE. Wake the
  * waiting application explicitly after scanning has stopped. */
 if(ble_gap_disc_cancel()==0)xEventGroupSetBits(events,SCAN_BIT);
 break;
 }}}
 else if(event->type==BLE_GAP_EVENT_DISC_COMPLETE)xEventGroupSetBits(events,SCAN_BIT);
 else if(event->type==BLE_GAP_EVENT_CONNECT){operation_error=event->connect.status;
 if(!operation_error)connection=event->connect.conn_handle;
 xEventGroupSetBits(events,CONNECT_BIT);
 }
 else if(event->type==BLE_GAP_EVENT_ENC_CHANGE){operation_error=event->enc_change.status;
 xEventGroupSetBits(events,ENCRYPT_BIT);
 }
 else if(event->type==BLE_GAP_EVENT_DISCONNECT){connection=BLE_HS_CONN_HANDLE_NONE;
 xEventGroupSetBits(events,CLOSE_BIT);
 }
 return 0;
}
static void sync_cb(void){if(ble_hs_util_ensure_addr(0)==0&&ble_hs_id_infer_auto(0,&own_type)==0)xEventGroupSetBits(events,SYNC_BIT);
 }
static void host(void *arg){(void)arg;
 nimble_port_run();
 nimble_port_freertos_deinit();
 }
static int svc_cb(uint16_t conn,const struct ble_gatt_error *error,const struct ble_gatt_svc *svc,void *arg)
{(void)conn;
 (void)arg;
 if(error->status==0&&svc){start_handle=svc->start_handle;
 end_handle=svc->end_handle;
 }else complete(error->status==BLE_HS_EDONE?0:error->status);
 return 0;
 }
static int chr_cb(uint16_t conn,const struct ble_gatt_error *error,const struct ble_gatt_chr *chr,void *arg)
{(void)conn;
 (void)arg;
 if(error->status==0&&chr){if(ble_uuid_cmp(&chr->uuid.u,&info_uuid.u)==0)info_handle=chr->val_handle;
 else if(ble_uuid_cmp(&chr->uuid.u,&rx_uuid.u)==0)rx_handle=chr->val_handle;
 else if(ble_uuid_cmp(&chr->uuid.u,&status_uuid.u)==0)status_handle=chr->val_handle;
 }else complete(error->status==BLE_HS_EDONE?0:error->status);
 return 0;
 }
static int read_cb(uint16_t conn,const struct ble_gatt_error *error,struct ble_gatt_attr *attr,void *arg)
{
 (void)conn;
 (void)arg;
 if(error->status==0&&attr&&attr->om){size_t len=OS_MBUF_PKTLEN(attr->om);
 if(read_used+len>=sizeof(read_buffer)){complete(BLE_HS_ENOMEM);
 return BLE_HS_ENOMEM;
 }if(ble_hs_mbuf_to_flat(attr->om,read_buffer+read_used,len,NULL)!=0){complete(BLE_HS_EUNKNOWN);
 return BLE_HS_EUNKNOWN;
 }read_used+=len;
 read_buffer[read_used]=0;
 }
 else complete(error->status==BLE_HS_EDONE?0:error->status);
 return 0;
}
static int write_cb(uint16_t conn,const struct ble_gatt_error *error,struct ble_gatt_attr *attr,void *arg){(void)conn;
 (void)attr;
 (void)arg;
 complete(error->status);
 return 0;
 }
static bool read_value(uint16_t handle){read_used=0;
 read_buffer[0]=0;
 xEventGroupClearBits(events,OP_BIT);
 return ble_gattc_read_long(connection,handle,0,read_cb,NULL)==0&&wait_bit(OP_BIT,4000)&&operation_error==0;
 }
static bool write_value(const void *data,unsigned length){xEventGroupClearBits(events,OP_BIT);
 return ble_gattc_write_flat(connection,rx_handle,data,length,write_cb,NULL)==0&&wait_bit(OP_BIT,3000)&&operation_error==0;
 }
static void disconnect(void){if(connection!=BLE_HS_CONN_HANDLE_NONE){xEventGroupClearBits(events,CLOSE_BIT);
 ble_gap_terminate(connection,BLE_ERR_REM_USER_CONN_TERM);
 (void)wait_bit(CLOSE_BIT,3000);
 }connection=BLE_HS_CONN_HANDLE_NONE;
 }
static bool connect_robot(void)
{
 found=false;
 start_handle=end_handle=info_handle=rx_handle=status_handle=0;
 xEventGroupClearBits(events,SCAN_BIT|CONNECT_BIT|ENCRYPT_BIT|OP_BIT|CLOSE_BIT);
 struct ble_gap_disc_params params={.itvl=0x30,.window=0x20,.filter_duplicates=1};
 if(ble_gap_disc(own_type,5000,&params,gap,NULL)!=0||!wait_bit(SCAN_BIT,6000)||!found)return false;
 if(ble_gap_connect(own_type,&target,6000,NULL,gap,NULL)!=0||!wait_bit(CONNECT_BIT,7000)||operation_error)return false;
 struct ble_gap_conn_desc desc;
 if(ble_gap_conn_find(connection,&desc)!=0)return false;
 if(!desc.sec_state.encrypted){int err=ble_gap_security_initiate(connection);
 if(err!=0&&err!=BLE_HS_EALREADY)return false;
 if(!wait_bit(ENCRYPT_BIT,8000)||operation_error)return false;
 }
 xEventGroupClearBits(events,OP_BIT);
 if(ble_gattc_disc_svc_by_uuid(connection,&service_uuid.u,svc_cb,NULL)!=0||!wait_bit(OP_BIT,4000)||operation_error||!start_handle)return false;
 xEventGroupClearBits(events,OP_BIT);
 return ble_gattc_disc_all_chrs(connection,start_handle,end_handle,chr_cb,NULL)==0&&wait_bit(OP_BIT,4000)&&operation_error==0&&info_handle&&rx_handle&&status_handle;
}
static bool sign(const char *nonce,const char *body,char hex[65])
{
 psa_key_attributes_t attributes=PSA_KEY_ATTRIBUTES_INIT;
 psa_set_key_usage_flags(&attributes,PSA_KEY_USAGE_SIGN_MESSAGE);
 psa_set_key_algorithm(&attributes,PSA_ALG_HMAC(PSA_ALG_SHA_256));
 psa_set_key_type(&attributes,PSA_KEY_TYPE_HMAC);
 psa_set_key_bits(&attributes,256);
 psa_key_id_t key=0;
 uint8_t mac[32];
 size_t length=0;
 char input[800];
 int n=snprintf(input,sizeof(input),"%s%s",nonce,body);
 if(n<0||n>=(int)sizeof(input))return false;
 psa_status_t err=psa_import_key(&attributes,config.key,32,&key);
 if(err==PSA_SUCCESS)err=psa_mac_compute(key,PSA_ALG_HMAC(PSA_ALG_SHA_256),(const uint8_t*)input,n,mac,sizeof(mac),&length);
 if(key)(void)psa_destroy_key(key);
 psa_reset_key_attributes(&attributes);
 if(err!=PSA_SUCCESS||length!=32)return false;
 for(unsigned i=0;i<32;i++)snprintf(hex+2*i,3,"%02x",mac[i]);
 return true;
}
static esp_err_t exchange(const char *body,const char *mid,bool hello)
{
 if(!connect_robot()){disconnect();
 return ESP_ERR_NOT_FOUND;
 }
 esp_err_t result=ESP_FAIL;
 const char *stage="info_read";
 char nonce[33]={0};
 cJSON *info=NULL,*outer=NULL;
 if(!read_value(info_handle))goto done;
 stage="info_parse";
 info=parse_flat_object(read_buffer,sizeof(read_buffer)-1);
 const cJSON *n=info?cJSON_GetObjectItemCaseSensitive(info,"nonce"):NULL;
 if(!cJSON_IsString(n)||strlen(n->valuestring)!=32)goto done;
 memcpy(nonce,n->valuestring,32);
 char mac[65];
 stage="sign";
 if(!sign(nonce,body,mac))goto done;
 outer=cJSON_CreateObject();
 if(!outer)goto done;
 cJSON_AddStringToObject(outer,"body",body);
 cJSON_AddStringToObject(outer,"mac",mac);
 char *wire=cJSON_PrintUnformatted(outer);
 if(!wire)goto done;
 stage="write";
 size_t length=strlen(wire);
 bool sent=length<=1024;
 uint8_t packet[20]={1};
 if(sent)sent=write_value(packet,1);
 for(size_t offset=0;sent&&offset<length;){unsigned count=length-offset>19?19:(unsigned)(length-offset);
 packet[0]=2;
 memcpy(packet+1,wire+offset,count);
 sent=write_value(packet,count+1);
 offset+=count;
 }
 packet[0]=3;
 if(sent)sent=write_value(packet,1);
 cJSON_free(wire);
 if(!sent)goto done;
 stage="ack";
 for(unsigned i=0;i<40;i++){
  if(!read_value(status_handle))goto done;
  cJSON *ack=parse_flat_object(read_buffer,sizeof(read_buffer)-1);
 const cJSON *state=ack?cJSON_GetObjectItemCaseSensitive(ack,"state"):NULL;
  if(cJSON_IsString(state)&&hello&&strcmp(state->valuestring,"pending")==0){cJSON_Delete(ack);
 result=ESP_ERR_NOT_FOUND;
 goto done;
 }
  if(cJSON_IsString(state)&&(strcmp(state->valuestring,"queued")==0||strcmp(state->valuestring,"registered")==0)){
   const cJSON *m=cJSON_GetObjectItemCaseSensitive(ack,"mid"),*a=cJSON_GetObjectItemCaseSensitive(ack,"mac"),*an=cJSON_GetObjectItemCaseSensitive(ack,"nonce");
 char signed_part[90],expected[65];
   snprintf(signed_part,sizeof(signed_part),"%s:%s",mid,state->valuestring);
 bool valid=cJSON_IsString(m)&&strcmp(m->valuestring,mid)==0&&cJSON_IsString(an)&&strcmp(an->valuestring,nonce)==0&&cJSON_IsString(a)&&strlen(a->valuestring)==64&&sign(nonce,signed_part,expected);
   unsigned different=0;
 if(valid)for(unsigned j=0;j<64;j++)different|=(unsigned)(a->valuestring[j]^expected[j]);
   result=valid&&different==0?ESP_OK:ESP_ERR_INVALID_CRC;
 cJSON_Delete(ack);
 goto done;
  }
  if(cJSON_IsString(state)&&(strcmp(state->valuestring,"rejected")==0||strcmp(state->valuestring,"disabled")==0)){cJSON_Delete(ack);
 result=ESP_ERR_INVALID_CRC;
 goto done;
 }
  cJSON_Delete(ack);
 vTaskDelay(pdMS_TO_TICKS(100));
 }
 done:if(result!=ESP_OK)printf("IOT_EXCHANGE stage=%s gatt_error=%d read_bytes=%u result=%s\n",stage,operation_error,(unsigned)read_used,esp_err_to_name(result));
 cJSON_Delete(info);
 cJSON_Delete(outer);
 disconnect();
 return result;
}
static esp_err_t store_pending(const char *value){nvs_handle_t h;
 esp_err_t err=nvs_open("robot_iot",NVS_READWRITE,&h);
 if(err!=ESP_OK)return err;
 err=value[0]?nvs_set_str(h,"pending",value):nvs_erase_key(h,"pending");
 if(err==ESP_ERR_NVS_NOT_FOUND&&!value[0])err=ESP_OK;
 if(err==ESP_OK)err=nvs_commit(h);
 nvs_close(h);return err;
}
esp_err_t robot_iot_flush(void)
{
 if(!pending[0])return ESP_OK;
 /* Never transmit a volatile-only event: retries after a reset must use the
  * same durable message id even if NVS is full or temporarily unavailable. */
 esp_err_t persisted=store_pending(pending);
 if(persisted!=ESP_OK)return persisted;
 cJSON *d=parse_flat_object(pending,sizeof(pending)-1);
 const cJSON *m=d?cJSON_GetObjectItemCaseSensitive(d,"mid"):NULL;
 if(!cJSON_IsString(m)){cJSON_Delete(d);
 return ESP_ERR_INVALID_STATE;
 }
 esp_err_t result=ESP_FAIL;
 for(unsigned i=0;i<3;i++){result=exchange(pending,m->valuestring,false);
 if(result==ESP_OK||result==ESP_ERR_INVALID_CRC)break;
 vTaskDelay(pdMS_TO_TICKS(500));
 }
 cJSON_Delete(d);
 if(result==ESP_OK){result=store_pending("");
 if(result==ESP_OK)pending[0]=0;
 }return result;
}
esp_err_t robot_iot_init(const robot_iot_config_t *c)
{
 if(!c||!c->key||!c->device_id||!c->fields_json||events)return ESP_ERR_INVALID_ARG;
 if(psa_crypto_init()!=PSA_SUCCESS)return ESP_FAIL;
 config=*c;
 boot_id=esp_random();
 nvs_handle_t h;
 esp_err_t stored=nvs_open("robot_iot",NVS_READWRITE,&h);
 if(stored!=ESP_OK)return stored;
 size_t length=sizeof(pending);stored=nvs_get_str(h,"pending",pending,&length);
 nvs_close(h);
 if(stored==ESP_ERR_NVS_NOT_FOUND)pending[0]=0;
 else if(stored!=ESP_OK)return stored;
 events=xEventGroupCreate();
 if(!events)return ESP_ERR_NO_MEM;
 esp_err_t err=nimble_port_init();
 if(err!=ESP_OK){vEventGroupDelete(events);events=NULL;return err;}
 ble_hs_cfg.sync_cb=sync_cb;
 ble_hs_cfg.sm_io_cap=BLE_HS_IO_NO_INPUT_OUTPUT;
 ble_hs_cfg.sm_mitm=0;
 ble_hs_cfg.sm_sc=1;
 ble_hs_cfg.sm_bonding=1;
 ble_hs_cfg.store_status_cb=ble_store_util_status_rr;
 ble_store_config_init();
 
 
 
 nimble_port_freertos_init(host);
 return wait_bit(SYNC_BIT,5000)?ESP_OK:ESP_ERR_TIMEOUT;
}
esp_err_t robot_iot_hello(void)
{
 cJSON *d=cJSON_CreateObject(),*fields=parse_flat_object(config.fields_json,640);
 if(!d||!cJSON_IsObject(fields)){cJSON_Delete(d);
 cJSON_Delete(fields);
 return ESP_ERR_INVALID_ARG;
 }
 cJSON_AddStringToObject(d,"id",config.device_id);
 cJSON_AddStringToObject(d,"kind","hello");
 cJSON_AddStringToObject(d,"model",config.model?config.model:"IoT device");
 cJSON_AddItemToObject(d,"fields",fields);
 char *body=cJSON_PrintUnformatted(d);
 cJSON_Delete(d);
 if(!body)return ESP_ERR_NO_MEM;
 esp_err_t result=exchange(body,"hello",true);
 cJSON_free(body);
 return result;
}
const char *robot_iot_last_message_id(void){return last_id;
 }
static bool identifier(const char *text,size_t limit)
{
 if(!text||!text[0]||strlen(text)>limit)return false;
 for(const char *p=text;*p;p++)if(!((*p>='a'&&*p<='z')||(*p>='A'&&*p<='Z')||(*p>='0'&&*p<='9')||*p=='_'||*p=='-'))return false;
 return true;
}
esp_err_t robot_iot_publish(const char *mid,const char *field,const char *type,const char *json_value)
{
 if(!events||!identifier(field,40)||!type||!json_value||(mid&&!identifier(mid,48)))return ESP_ERR_INVALID_ARG;
 cJSON *schema=parse_flat_object(config.fields_json,640);
 const cJSON *declared=schema?cJSON_GetObjectItemCaseSensitive(schema,field):NULL;
 bool declared_type=cJSON_IsString(declared)&&strcmp(declared->valuestring,type)==0;
 cJSON_Delete(schema);
 if(!declared_type)return ESP_ERR_INVALID_ARG;
 size_t value_length=strnlen(json_value,1025);
 if(value_length>1024||!json_text_within_depth(json_value,value_length,1))return ESP_ERR_INVALID_ARG;
 cJSON *value=cJSON_ParseWithOpts(json_value,NULL,true);
 bool valid=!strcmp(type,"bool")?cJSON_IsBool(value):
  !strcmp(type,"int")?cJSON_IsNumber(value)&&isfinite(value->valuedouble)&&fabs(value->valuedouble)<=1e9&&floor(value->valuedouble)==value->valuedouble:
  !strcmp(type,"float")?cJSON_IsNumber(value)&&isfinite(value->valuedouble)&&fabs(value->valuedouble)<=1e9:
  (!strcmp(type,"text")||!strcmp(type,"enum")||!strcmp(type,"event"))&&cJSON_IsString(value)&&strlen(value->valuestring)<=128;
 if(!valid){cJSON_Delete(value);return ESP_ERR_INVALID_ARG;}
 esp_err_t old=robot_iot_flush();
 if(old!=ESP_OK){cJSON_Delete(value);return old;}
 cJSON *d=cJSON_CreateObject();
 if(!value||!d){cJSON_Delete(value);
 cJSON_Delete(d);
 return ESP_ERR_INVALID_ARG;
 }
 if(mid)snprintf(last_id,sizeof(last_id),"%s",mid);
 else snprintf(last_id,sizeof(last_id),"%08lx-%08lx",(unsigned long)boot_id,(unsigned long)++counter);
 cJSON_AddStringToObject(d,"id",config.device_id);
 cJSON_AddStringToObject(d,"kind","event");
 cJSON_AddStringToObject(d,"mid",last_id);
 cJSON_AddStringToObject(d,"key",field);
 cJSON_AddStringToObject(d,"type",type);
 cJSON_AddItemToObject(d,"value",value);
 char *body=cJSON_PrintUnformatted(d);
 cJSON_Delete(d);
 if(!body)return ESP_ERR_NO_MEM;
 if(strlen(body)>=sizeof(pending)){cJSON_free(body);
 return ESP_ERR_INVALID_SIZE;
 }snprintf(pending,sizeof(pending),"%s",body);
 cJSON_free(body);
 return robot_iot_flush();
}
esp_err_t robot_iot_send_bool(const char *f,int v){return robot_iot_publish(NULL,f,"bool",v?"true":"false");
 }
esp_err_t robot_iot_send_int(const char *f,int32_t v){char n[32];
 snprintf(n,sizeof(n),"%ld",(long)v);
 return robot_iot_publish(NULL,f,"int",n);
 }
esp_err_t robot_iot_send_float(const char *f,double v){if(!isfinite(v))return ESP_ERR_INVALID_ARG;
 char n[40];
 /* 两位小数足够传感器精度；%.6f 会把 45.3 写成 45.299999，落库和界面都难看。 */
 snprintf(n,sizeof(n),"%.2f",v);
 return robot_iot_publish(NULL,f,"float",n);
}
static esp_err_t string_value(const char *f,const char *v,const char *type){cJSON *s=cJSON_CreateString(v);
 if(!s)return ESP_ERR_NO_MEM;
 char *json=cJSON_PrintUnformatted(s);
 cJSON_Delete(s);
 if(!json)return ESP_ERR_NO_MEM;
 esp_err_t result=robot_iot_publish(NULL,f,type,json);
 cJSON_free(json);
 return result;
 }
esp_err_t robot_iot_send_text(const char *f,const char *v){return string_value(f,v,"text");
 }
esp_err_t robot_iot_send_event(const char *f,const char *v){return string_value(f,v,"event");
 }
