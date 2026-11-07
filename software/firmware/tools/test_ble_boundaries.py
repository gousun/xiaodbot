"""Compile actual firmware functions with fault-injected host resources."""
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest

MAIN=Path(__file__).resolve().parents[1]/'main'


def extract(source,name):
    match=re.search(r'^(?:static )?(?:bool|esp_err_t) '+name+r'\([^;]*?\)\s*\{',source,re.M)
    if not match:raise ValueError(name)
    return source[match.start():source.index('\n}',match.end())+2]


PRELUDE=r'''
#include <assert.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdatomic.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
typedef int esp_err_t;
#define ESP_OK 0
#define ESP_ERR_NO_MEM 1
#define pdPASS 1
static int64_t clock_us;
static atomic_uint until_ms;
static int64_t esp_timer_get_time(void){return clock_us;}
static void *lock,*queue;
typedef struct {char nonce[33];char payload[1025];} message_t;
static int allocation_step,fail_at,live,task_calls;
static void *allocate(void){if(++allocation_step==fail_at)return NULL;++live;return malloc(1);}
static void *xSemaphoreCreateMutex(void){return allocate();}
static void *xQueueCreate(int count,size_t size){assert(count==2);assert(size==sizeof(message_t));return allocate();}
static void vSemaphoreDelete(void *p){assert(p);--live;free(p);}
static void vQueueDelete(void *p){assert(p);--live;free(p);}
static void worker(void *unused){(void)unused;}
static int xTaskCreate(void (*fn)(void*),const char *name,int stack,void *arg,int priority,void *handle){
 (void)fn;(void)name;(void)stack;(void)arg;(void)priority;(void)handle;
 ++task_calls;return ++allocation_step==fail_at?0:pdPASS;
}
'''

CASES=r'''
int main(void){
 const char *normal="{\"payload\":{\"keys\":[{\"joints\":{\"head\":90}}]}}";
 assert(json_text_within_depth(normal,strlen(normal),16));
 assert(!json_text_within_depth(normal,strlen(normal),1));
 const char *nul_escape="{\"id\":\"a\\u0000b\"}";
 assert(!json_text_within_depth(nul_escape,strlen(nul_escape),16));
 const char embedded_nul[]={ '{', '}', 0, 'x' };
 assert(!json_text_within_depth(embedded_nul,sizeof(embedded_nul),16));
 const uint32_t times[]={0,1,0x7fffffffU,0x80000001U,0xffffffffU};
 for(unsigned i=0;i<sizeof(times)/sizeof(times[0]);i++){
  clock_us=(int64_t)times[i]*1000;atomic_store(&until_ms,0);assert(!window_open());
 }
 clock_us=(int64_t)(UINT32_MAX-50)*1000;atomic_store(&until_ms,49);assert(window_open());
 clock_us=49000;assert(!window_open());clock_us=50000;assert(!window_open());
 assert(valid_envelope_text("{\"body\":\"{\\\"value\\\":1}\",\"mac\":\"abc\"}"));
 assert(!valid_envelope_text("{\"body\":{\"nested\":1}}"));
 assert(!valid_envelope_text("{\"body\":[]}"));
 assert(!valid_envelope_text("{\"body\":\"hello\\u0000world\"}"));
 assert(valid_envelope_text("{\"body\":\"hello\\\\u0000world\"}"));
 char nested[1003];for(int i=0;i<500;i++)nested[i]='[';for(int i=500;i<1000;i++)nested[i]=']';nested[1000]=0;
 assert(!valid_envelope_text(nested));
 char large[1026];memset(large,'x',1025);large[1025]=0;assert(!valid_envelope_text(large));
 assert(!valid_envelope_text(NULL));assert(!valid_envelope_text(""));
 for(int failed=1;failed<=3;failed++){
  fail_at=failed;allocation_step=0;task_calls=0;
  assert(ble_iot_start()==ESP_ERR_NO_MEM);assert(!lock&&!queue);assert(live==0);
  fail_at=0;allocation_step=0;task_calls=0;
  assert(ble_iot_start()==ESP_OK);assert(lock&&queue&&live==2&&task_calls==1);
  assert(ble_iot_start()==ESP_OK);assert(live==2&&task_calls==1);
  vQueueDelete(queue);vSemaphoreDelete(lock);queue=NULL;lock=NULL;assert(live==0);
 }
 puts("deadline wraparound, bounded JSON and 3 allocation-failure stages passed");
 return 0;
}
'''


class FirmwareBoundaryTests(unittest.TestCase):
    def test_actual_c_functions_under_wraparound_and_resource_failure(self):
        compiler=shutil.which('gcc')
        if not compiler:self.skipTest('host GCC not installed')
        iot=(MAIN/'ble_iot.c').read_text(encoding='utf-8')
        provisioning=(MAIN/'ble_provision.c').read_text(encoding='utf-8')
        code=PRELUDE+'\n#include "json_boundary.h"\n'+extract(provisioning,'window_open')+'\n'+extract(iot,'valid_envelope_text')+'\n'+extract(iot,'ble_iot_start')+'\n'+CASES
        with tempfile.TemporaryDirectory() as temporary:
            folder=Path(temporary);source=folder/'check.c';binary=folder/'check.exe'
            source.write_text(code,encoding='utf-8')
            subprocess.run([compiler,'-std=gnu11','-Wall','-Wextra','-Werror','-I',str(MAIN),str(source),'-o',str(binary)],check=True,capture_output=True,timeout=30)
            completed=subprocess.run([str(binary)],check=True,capture_output=True,timeout=10)
            self.assertIn(b'3 allocation-failure stages passed',completed.stdout)


if __name__=='__main__':unittest.main(verbosity=2)
