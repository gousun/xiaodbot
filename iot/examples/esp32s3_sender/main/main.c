#include <stdio.h>
#include <string.h>
#include <stdlib.h>
#include <unistd.h>
#include <fcntl.h>
#include "robot_iot.h"
#include "nvs_flash.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "driver/gpio.h"
#include "driver/usb_serial_jtag.h"
#include "driver/usb_serial_jtag_vfs.h"
#if __has_include("demo_identity.h")
#include "demo_identity.h"
#else
#include "demo_identity.example.h"
#endif
static uint8_t key[32];
void app_main(void)
{
 usb_serial_jtag_driver_config_t usb={.rx_buffer_size=2048,.tx_buffer_size=2048};
 ESP_ERROR_CHECK(usb_serial_jtag_driver_install(&usb));
 usb_serial_jtag_vfs_use_driver();
 esp_err_t err=nvs_flash_init();
 if(err==ESP_ERR_NVS_NO_FREE_PAGES||err==ESP_ERR_NVS_NEW_VERSION_FOUND){ESP_ERROR_CHECK(nvs_flash_erase());
 err=nvs_flash_init();
 }ESP_ERROR_CHECK(err);
 if(strlen(DEMO_DEVICE_KEY_HEX)!=64||strcmp(DEMO_DEVICE_ID,"configure-me")==0){printf("IOT_SETUP_REQUIRED\n");
 return;
 }
 for(unsigned i=0;i<32;i++){char n[3]={DEMO_DEVICE_KEY_HEX[2*i],DEMO_DEVICE_KEY_HEX[2*i+1],0};
 key[i]=(uint8_t)strtoul(n,NULL,16);
 }
 robot_iot_config_t cfg={.device_id=DEMO_DEVICE_ID,.model="ESP32-S3 demo",.key=key,.fields_json="{\"temperature\":\"float\",\"door_open\":\"bool\",\"button\":\"event\",\"job_finished\":\"event\",\"alarm\":\"bool\",\"count\":\"int\",\"note\":\"text\",\"mode\":\"enum\"}"};
 ESP_ERROR_CHECK(robot_iot_init(&cfg));
 printf("IOT_READY id=%s\n",DEMO_DEVICE_ID);
 fflush(stdout);
 gpio_config_t button={.pin_bit_mask=1ULL<<0,.mode=GPIO_MODE_INPUT,.pull_up_en=GPIO_PULLUP_ENABLE};
 gpio_config(&button);
 char line[256]={0},last_field[41]={0},last_type[12]={0},last_value[150]={0},last_mid[49]={0};
 size_t used=0;
 bool registered=false;
 unsigned ticks=0;
 int level=1;
 for(;;){
  if(!registered&&ticks++%150==0){err=robot_iot_hello();
 registered=err==ESP_OK;
 printf("IOT_HELLO result=%s\n",esp_err_to_name(err));
 fflush(stdout);
 }
  uint8_t byte;
 while(usb_serial_jtag_read_bytes(&byte,1,0)==1){
   int ch=byte;
   if(ch=='\n'||ch=='\r'){
    line[used]=0;
 used=0;
    if(strcmp(line,"IOT hello")==0){err=robot_iot_hello();
 registered=err==ESP_OK;
 printf("IOT_HELLO result=%s\n",esp_err_to_name(err));
 }
    else if(strcmp(line,"IOT wrong_key")==0){key[0]^=1;
 err=robot_iot_hello();
 key[0]^=1;
 printf("IOT_NEGATIVE result=%s\n",esp_err_to_name(err));
 }
    else if(strcmp(line,"IOT retry")==0){err=robot_iot_flush();
 printf("IOT_RETRY result=%s\n",esp_err_to_name(err));
 }
    else if(strcmp(line,"IOT repeat")==0&&last_mid[0]){err=robot_iot_publish(last_mid,last_field,last_type,last_value);
 printf("IOT_REPEAT result=%s\n",esp_err_to_name(err));
 }
    else if(strncmp(line,"IOT send ",9)==0){char type[12],field[41],value[150];
 if(sscanf(line+9,"%11s %40s %149[^\n]",type,field,value)==3){err=robot_iot_publish(NULL,field,type,value);
 snprintf(last_field,sizeof(last_field),"%s",field);
 snprintf(last_type,sizeof(last_type),"%s",type);
 snprintf(last_value,sizeof(last_value),"%s",value);
 snprintf(last_mid,sizeof(last_mid),"%s",robot_iot_last_message_id());
 printf("IOT_SEND result=%s\n",esp_err_to_name(err));
 }}
    fflush(stdout);
   }else if(ch>=32&&used<sizeof(line)-1)line[used++]=(char)ch;
  }
  int current=gpio_get_level(0);
 if(level==1&&current==0){err=robot_iot_send_event("button","pressed");
 printf("IOT_BUTTON result=%s\n",esp_err_to_name(err));
 fflush(stdout);
 }level=current;
  vTaskDelay(pdMS_TO_TICKS(100));
 }
}
