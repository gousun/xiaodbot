"""Native checks for the real wake buffer and failed-init cleanup functions.

Run with Python and a host C compiler, without an ESP board or audio data.
"""
import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile


def extract(source, name):
    match = re.search(r"^static void " + name + r"\([^;{}]*\)\s*\{", source, re.M)
    if match is None:
        raise ValueError(f"Missing function {name}")
    end = source.index("{", match.start()) + 1
    depth = 1
    while depth:
        depth += (source[end] == "{") - (source[end] == "}")
        end += 1
    return source[match.start():end]


PRELUDE = r'''
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#define portMAX_DELAY 0
#define pdTRUE 1
static int16_t *s_ring, *s_model_frame;
static size_t s_ring_samples, s_ring_write, s_ring_count;
static size_t s_model_frame_samples, s_model_frame_used;
static void *s_ring_mutex, *s_owner_stopped, *s_mn_data, *s_models;
static bool s_mn_commands_allocated, lock_available=true;
static unsigned takes, gives, frees, deletes, commands_freed, models_freed, destroyed;
static int xSemaphoreTake(void *mutex, int timeout) {
    (void)mutex; (void)timeout; ++takes; return lock_available;
}
static void xSemaphoreGive(void *mutex) {(void)mutex; ++gives;}
static void heap_caps_free(void *p) {assert(p); ++frees; free(p);}
static void vSemaphoreDelete(void *p) {assert(p); ++deletes; free(p);}
static void esp_mn_commands_free(void) {++commands_freed;}
static void esp_srmodel_deinit(void *p) {assert(p); ++models_freed; free(p);}
static void destroy_model(void *p) {assert(p); ++destroyed; free(p);}
typedef struct {void (*destroy)(void*);} model_iface_t;
static model_iface_t model_interface={destroy_model};
static model_iface_t *s_mn=&model_interface;
'''

TESTS = r'''
static uint32_t random_state=3489823;
static uint32_t random_u32(void) {
    random_state=random_state*1664525U+1013904223U; return random_state;
}
int main(void) {
    const size_t capacities[]={1,2,3,7,64,257,4096};
    unsigned comparisons=0;
    for(size_t c=0;c<sizeof(capacities)/sizeof(capacities[0]);++c) {
        size_t cap=capacities[c];
        int16_t *allocation=calloc(cap+2,sizeof(int16_t));
        int16_t *reference=calloc(cap,sizeof(int16_t));
        int16_t *input=malloc((3*cap+3)*sizeof(int16_t));
        assert(allocation && reference && input);
        allocation[0]=1234;allocation[cap+1]=-2345;
        s_ring=allocation+1;s_ring_samples=cap;s_ring_write=0;s_ring_count=0;
        s_ring_mutex=(void*)1;
        size_t ref_write=0,ref_count=0;
        for(unsigned n=0;n<1500;++n) {
            size_t count=random_u32()%(3*cap+3);
            for(size_t j=0;j<count;++j)input[j]=(int16_t)random_u32();
            for(size_t j=0;j<count;++j) {
                reference[ref_write]=input[j];ref_write=(ref_write+1)%cap;
                if(ref_count<cap)++ref_count;
            }
            unsigned old_takes=takes,old_gives=gives;
            ring_append(input,count);
            assert(takes-old_takes==(count>0));assert(gives-old_gives==(count>0));
            assert(s_ring_write==ref_write && s_ring_count==ref_count);
            assert(memcmp(s_ring,reference,cap*sizeof(int16_t))==0);
            assert(allocation[0]==1234 && allocation[cap+1]==-2345);
            ++comparisons;
        }
        lock_available=false;
        ring_append(input,cap);
        assert(s_ring_write==ref_write && s_ring_count==ref_count);
        assert(memcmp(s_ring,reference,cap*sizeof(int16_t))==0);
        lock_available=true;
        ring_append(NULL,cap);
        assert(s_ring_write==ref_write && s_ring_count==ref_count);
        s_ring_mutex=NULL;
        ring_append(input,cap);
        assert(memcmp(s_ring,reference,cap*sizeof(int16_t))==0);
        free(allocation);free(reference);free(input);
    }
    s_ring=NULL;s_ring_mutex=NULL;
    int16_t sample=10;ring_append(&sample,1);
    for(unsigned mask=0;mask<128;++mask) {
        s_mn_commands_allocated=(mask&1)!=0;
        s_mn_data=(mask&2)?malloc(1):NULL;
        s_models=(mask&4)?malloc(1):NULL;
        s_model_frame=(mask&8)?malloc(2):NULL;
        s_ring=(mask&16)?malloc(2):NULL;
        s_owner_stopped=(mask&32)?malloc(1):NULL;
        s_ring_mutex=(mask&64)?malloc(1):NULL;
        unsigned old_frees=frees,old_deletes=deletes,old_commands=commands_freed;
        unsigned old_models=models_freed,old_destroyed=destroyed;
        s_model_frame_samples=8;s_model_frame_used=3;s_ring_samples=8;s_ring_write=4;s_ring_count=2;
        wake_init_cleanup();
        assert(frees-old_frees==(unsigned)(((mask&8)!=0)+((mask&16)!=0)));
        assert(deletes-old_deletes==(unsigned)(((mask&32)!=0)+((mask&64)!=0)));
        assert(commands_freed-old_commands==((mask&1)!=0));
        assert(models_freed-old_models==((mask&4)!=0));
        assert(destroyed-old_destroyed==((mask&2)!=0));
        assert(!s_mn_commands_allocated && !s_mn_data && !s_models && !s_model_frame);
        assert(!s_ring && !s_owner_stopped && !s_ring_mutex);
        assert(!s_model_frame_samples && !s_model_frame_used && !s_ring_samples && !s_ring_write && !s_ring_count);
        unsigned total=frees+deletes+commands_freed+models_freed+destroyed;
        wake_init_cleanup();
        assert(total==frees+deletes+commands_freed+models_freed+destroyed);
    }
    printf("{\"buffer_comparisons\":%u,\"cleanup_allocation_cases\":128,\"passed\":true}\n",comparisons);
    return 0;
}
'''


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--main-dir", type=Path, default=Path(__file__).resolve().parents[1] / "main")
    parser.add_argument("--cc", default=os.environ.get("CC", "gcc"))
    args = parser.parse_args()
    source = (args.main_dir / "wake_service.c").read_text(encoding="utf-8-sig")
    code = PRELUDE + extract(source, "ring_append") + "\n" + extract(source, "wake_init_cleanup") + TESTS
    env = dict(os.environ)
    compiler = Path(args.cc)
    if compiler.is_absolute():
        env["PATH"] = str(compiler.parent) + os.pathsep + env.get("PATH", "")
    with tempfile.TemporaryDirectory(prefix="spheribot-wake-") as directory:
        root = Path(directory)
        harness, exe = root / "check.c", root / "check.exe"
        harness.write_text(code, encoding="utf-8")
        subprocess.run([args.cc, "-std=c11", "-O2", "-Wall", "-Wextra", "-Werror", str(harness), "-o", str(exe)], env=env, check=True)
        result = subprocess.run([str(exe)], env=env, capture_output=True, text=True, check=True)
        print(json.dumps(json.loads(result.stdout)))


if __name__ == "__main__":
    main()
