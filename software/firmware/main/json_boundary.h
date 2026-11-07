#pragma once
#include <stdbool.h>
#include <stddef.h>
#include <string.h>

/* A non-recursive preflight before cJSON runs on small FreeRTOS task stacks.
 * Full JSON syntax/schema validation still belongs to the caller and cJSON. */
static inline bool json_text_within_depth(const char *text, size_t length, unsigned maximum)
{
    if (!text || !length || !maximum) return false;
    bool quoted = false;
    unsigned depth = 0;
    for (size_t i = 0; i < length; ++i) {
        if (text[i] == 0) return false;
        if (quoted && text[i] == '\\') {
            if (i + 1 >= length || text[i + 1] == 0) return false;
            if (i + 5 < length && text[i + 1] == 'u' &&
                    memcmp(text + i + 2, "0000", 4) == 0) return false;
            ++i;
            continue;
        }
        if (text[i] == '"') { quoted = !quoted; continue; }
        if (quoted) continue;
        if (text[i] == '{' || text[i] == '[') {
            if (++depth > maximum) return false;
        } else if (text[i] == '}' || text[i] == ']') {
            if (!depth) return false;
            --depth;
        }
    }
    return !quoted && depth == 0;
}
