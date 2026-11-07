cmake_minimum_required(VERSION 3.16)
include($ENV{IDF_PATH}/tools/cmake/project.cmake)
project(spheribot_bringup)

# sdkconfig.defaults does not override an existing build directory's sdkconfig.
# Catch stale heap settings before producing an image for concurrent camera/audio.
if(NOT CONFIG_SPIRAM_TRY_ALLOCATE_WIFI_LWIP OR
   CONFIG_SPIRAM_MALLOC_ALWAYSINTERNAL GREATER 1024 OR
   CONFIG_SPIRAM_MALLOC_RESERVE_INTERNAL LESS 65536)
    message(FATAL_ERROR
        "Concurrent camera/audio requires network buffers in PSRAM, malloc internal threshold <=1024 and internal DMA reserve >=65536. Update the build sdkconfig; sdkconfig.defaults alone does not override cached values.")
endif()
