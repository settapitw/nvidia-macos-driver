#ifndef NVMTL_SETTINGS_GATE_H
#define NVMTL_SETTINGS_GATE_H

#include <string.h>

static inline int nvmtl_is_system_settings_bundle(const char *identifier)
{
    static const char prefix[] = "com.apple.systempreferences";
    const size_t length = sizeof prefix - 1;
    return identifier && !strncmp(identifier, prefix, length)
        && (identifier[length] == '\0' || identifier[length] == '.');
}

#endif
