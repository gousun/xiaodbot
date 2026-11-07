#pragma once
#include <stdbool.h>
#include <stdint.h>

/* Original procedural artwork, shared by the native preview and LCD renderer. */
typedef enum {
    EYE_NEUTRAL, EYE_HAPPY, EYE_AMUSED, EYE_CURIOUS, EYE_SURPRISED,
    EYE_COMFORT, EYE_SAD, EYE_SLEEPY, EYE_THINKING, EYE_ATTENTIVE,
    EYE_EXPRESSION_COUNT
} eye_expression_t;

int eye_expression_from_name(const char *name);
uint16_t eye_face_pixel(unsigned expression, uint32_t time_ms, bool listening,
                        bool speaking, int x, int y);
