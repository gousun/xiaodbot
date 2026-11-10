/* 小D IoT 演示节点：DHT11 接 IO6，按钮接 IO11。
 * 短按上报温度，长按（≥1.2 s）上报湿度；每次按键只发一条事件，
 * 避免一次按键触发两轮播报。串口命令与 hello 重试逻辑保持原样。 */
#include <stdio.h>
#include <stdbool.h>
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
#include "esp_timer.h"
#if __has_include("demo_identity.h")
#include "demo_identity.h"
#else
#include "demo_identity.example.h"
#endif

#define BTN_GPIO        11
#define DHT_GPIO         6
#define LONG_PRESS_US  1200000
#define DHT_RETRY            3
#define DEBOUNCE_TICKS       3

static uint8_t key[32];

static bool wait_level(int level, int timeout_us)
{
    int64_t start = esp_timer_get_time();
    while (gpio_get_level(DHT_GPIO) != level) {
        if (esp_timer_get_time() - start > timeout_us) return false;
    }
    return true;
}

/* DHT11 单总线读一次：先拉低 18 ms 触发，再按高电平宽度区分 0/1。
 * 失败返回 false，由调用方重试；校验和不通过的样本不采用。 */
static bool dht11_read(float *temp_c, float *rh)
{
    uint8_t data[5] = {0};
    gpio_set_direction(DHT_GPIO, GPIO_MODE_INPUT_OUTPUT_OD);
    gpio_set_level(DHT_GPIO, 0);
    vTaskDelay(pdMS_TO_TICKS(20));
    gpio_set_level(DHT_GPIO, 1);                     /* 释放总线，外部上拉拉高 */
    if (!wait_level(0, 300)) return false;           /* 传感器应答：低 80 us */
    if (!wait_level(1, 300)) return false;           /* 应答高 80 us */
    if (!wait_level(0, 300)) return false;           /* 第一 bit 起始 */
    for (int i = 0; i < 40; i++) {
        if (!wait_level(1, 150)) return false;
        int64_t high_at = esp_timer_get_time();
        if (!wait_level(0, 200)) return false;
        int64_t width = esp_timer_get_time() - high_at;
        data[i / 8] <<= 1;
        if (width > 50) data[i / 8] |= 1;            /* 26-28 us 为 0，70 us 为 1 */
    }
    if ((uint8_t)(data[0] + data[1] + data[2] + data[3]) != data[4]) return false;
    *rh = data[0] + data[1] * 0.1f;
    *temp_c = data[2] + data[3] * 0.1f;
    return true;
}

static void publish_reading(bool humidity)
{
    float temp_c = 0, rh = 0;
    for (int attempt = 0; attempt < DHT_RETRY; attempt++) {
        if (dht11_read(&temp_c, &rh)) {
            esp_err_t err = humidity ? robot_iot_send_float("humidity", rh)
                                     : robot_iot_send_float("temperature", temp_c);
            printf("IOT_PRESS field=%s temp=%.1f rh=%.1f result=%s\n",
                   humidity ? "humidity" : "temperature", temp_c, rh, esp_err_to_name(err));
            fflush(stdout);
            return;
        }
        vTaskDelay(pdMS_TO_TICKS(1200));             /* DHT11 采样间隔不小于 1 s */
    }
    printf("IOT_PRESS field=%s result=ESP_ERR_TIMEOUT\n", humidity ? "humidity" : "temperature");
    fflush(stdout);
}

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
 /* 字段表必须与 PC 端登记的一致，否则任一侧都会拒绝该字段。 */
 robot_iot_config_t cfg={.device_id=DEMO_DEVICE_ID,.model="ESP32-S3 DHT11 demo",.key=key,
  .fields_json="{\"temperature\":\"float\",\"humidity\":\"float\",\"door_open\":\"bool\",\"button\":\"event\",\"job_finished\":\"event\",\"alarm\":\"bool\",\"count\":\"int\",\"note\":\"text\",\"mode\":\"enum\"}"};
 ESP_ERROR_CHECK(robot_iot_init(&cfg));
 printf("IOT_READY id=%s dht=IO%d btn=IO%d\n",DEMO_DEVICE_ID,DHT_GPIO,BTN_GPIO);
 fflush(stdout);

 gpio_config_t btn={.pin_bit_mask=1ULL<<BTN_GPIO,.mode=GPIO_MODE_INPUT,
                    .pull_up_en=GPIO_PULLUP_ENABLE,.pull_down_en=GPIO_PULLDOWN_DISABLE,
                    .intr_type=GPIO_INTR_DISABLE};
 gpio_config(&btn);
 gpio_config_t dht={.pin_bit_mask=1ULL<<DHT_GPIO,.mode=GPIO_MODE_INPUT_OUTPUT_OD,
                    .pull_up_en=GPIO_PULLUP_ENABLE,.intr_type=GPIO_INTR_DISABLE};
 gpio_config(&dht);
 gpio_set_level(DHT_GPIO, 1);

 char line[256]={0},last_field[41]={0},last_type[12]={0},last_value[150]={0},last_mid[49]={0};
 size_t used=0;
 bool registered=false;
 unsigned ticks=0;
 int stable=1,flip=0;                 /* 按钮电平与连续相同采样计数 */
 int64_t pressed_at=0;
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
    else if(strcmp(line,"IOT read")==0){publish_reading(false);
 }
    else if(strcmp(line,"IOT read humidity")==0){publish_reading(true);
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
  /* 按钮：连续 3 次采样一致才认账，松开时按按压时长区分短按/长按。 */
  int level=gpio_get_level(BTN_GPIO);
 if(level!=stable){if(++flip>=DEBOUNCE_TICKS){stable=level;
 flip=0;
 if(stable==0)pressed_at=esp_timer_get_time();
 else if(pressed_at){int64_t held=esp_timer_get_time()-pressed_at;
 pressed_at=0;
 publish_reading(held>=LONG_PRESS_US);
 }}}else flip=0;
  vTaskDelay(pdMS_TO_TICKS(20));
 }
}
