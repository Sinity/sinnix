// Keep the pointer capability between short-lived wlrctl invocations.
#include <string.h>
#include <wayland-client.h>
#include "pointer.h"

static struct zwlr_virtual_pointer_manager_v1 *manager;

static void global(void *data, struct wl_registry *registry, uint32_t name,
                   const char *interface, uint32_t version) {
    if (!strcmp(interface, zwlr_virtual_pointer_manager_v1_interface.name))
        manager = wl_registry_bind(registry, name,
                                   &zwlr_virtual_pointer_manager_v1_interface, 1);
}

static void removed(void *data, struct wl_registry *registry, uint32_t name) {}

int main(void) {
    struct wl_display *display = wl_display_connect(NULL);
    if (!display) return 1;
    const struct wl_registry_listener listener = {global, removed};
    wl_registry_add_listener(wl_display_get_registry(display), &listener, NULL);
    if (wl_display_roundtrip(display) < 0 || !manager) return 1;
    zwlr_virtual_pointer_manager_v1_create_virtual_pointer(manager, NULL);
    while (wl_display_dispatch(display) >= 0) {}
    return 1;
}
