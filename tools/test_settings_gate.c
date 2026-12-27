#include <stdio.h>
#include "nvmtl_settings_gate.h"

static int failures;

static void check(int condition, const char *name)
{
    printf("%s %s\n", condition ? "ok  " : "FAIL", name);
    failures += !condition;
}

int main(void)
{
    check(nvmtl_is_system_settings_bundle("com.apple.systempreferences"),
          "matches the System Settings app");
    check(nvmtl_is_system_settings_bundle("com.apple.systempreferences.wifi"),
          "matches a System Settings extension");
    check(!nvmtl_is_system_settings_bundle("com.apple.systempreferenceshelper"),
          "does not match identifiers that only share a prefix");
    check(!nvmtl_is_system_settings_bundle("com.apple.finder"),
          "does not match other Apple applications");
    check(!nvmtl_is_system_settings_bundle(NULL),
          "handles a missing bundle identifier");
    printf("%s: 5 checks, %d failures\n", failures ? "FAIL" : "PASS", failures);
    return failures != 0;
}
