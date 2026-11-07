#include <stdint.h>
#include <stdlib.h>
#include <string.h>

#include "esp_heap_caps.h"

/* Keep the private esp_peer media_lib ABI local to this project source. */
void *media_lib_malloc(size_t size);
void *media_lib_calloc(size_t nmemb, size_t size);
void *media_lib_realloc(void *ptr, size_t size);
void media_lib_free(void *ptr);

/* Strong RTC-only replacements for esp_peer's weak media_lib allocators. */
void *media_lib_malloc(size_t size)
{
    if (size == 0) return NULL;
    return heap_caps_malloc(size, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
}

void *media_lib_calloc(size_t nmemb, size_t size)
{
    if (nmemb == 0 || size == 0 || nmemb > SIZE_MAX / size) return NULL;
    const size_t total = nmemb * size;
    void *ptr = heap_caps_malloc(total, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    if (ptr != NULL) memset(ptr, 0, total);
    return ptr;
}

void *media_lib_realloc(void *ptr, size_t size)
{
    if (ptr == NULL) return media_lib_malloc(size);
    if (size == 0) {
        heap_caps_free(ptr);
        return NULL;
    }
    return heap_caps_realloc(ptr, size, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
}

void media_lib_free(void *ptr)
{
    heap_caps_free(ptr);
}

/* Force this translation unit out of the component archive so its strong
 * symbols override the weak defaults from esp_peer's archive. */
void rtc_peer_allocator_link_anchor(void)
{
}
