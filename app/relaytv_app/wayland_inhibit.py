# SPDX-License-Identifier: GPL-3.0-only
"""Native idle inhibition for wlroots desktops running the player under XWayland.

An X11 window has no wl_surface on which to request idle inhibition. Map one
transparent, input-empty pixel on the overlay layer for the playback lifetime.
No toplevel, keyboard focus, exclusive zone or simulated input is involved.
"""

from __future__ import annotations

import select
import signal
import sys

from pywayland.client import Display
from pywayland.protocol.wayland import WlBuffer, WlCompositor, WlOutput, WlSurface
from pywayland.protocol_core import Argument, ArgumentType as T, Interface, Proxy


# Debian's PyWayland ships only core bindings. These v1 client declarations
# follow the request order in wlr-layer-shell-unstable-v1, single-pixel-buffer-v1
# and idle-inhibit-unstable-v1. Connection teardown destroys all objects.
class LayerSurface(Interface):
    name = "zwlr_layer_surface_v1"
    version = 1


class LayerShell(Interface):
    name = "zwlr_layer_shell_v1"
    version = 1


class PixelManager(Interface):
    name = "wp_single_pixel_buffer_manager_v1"
    version = 1


class IdleManager(Interface):
    name = "zwp_idle_inhibit_manager_v1"
    version = 1


class IdleInhibitor(Interface):
    name = "zwp_idle_inhibitor_v1"
    version = 1


_uint = Argument(T.Uint)
_int = Argument(T.Int)


class LayerProxy(Proxy):
    interface = LayerSurface

    @LayerSurface.request(_uint, _uint)
    def set_size(self, width, height):
        self._marshal(0, width, height)

    @LayerSurface.request(_uint)
    def set_anchor(self): ...

    @LayerSurface.request(_int)
    def set_exclusive_zone(self): ...

    @LayerSurface.request(_int, _int, _int, _int)
    def set_margin(self): ...

    @LayerSurface.request(_uint)
    def set_keyboard_interactivity(self): ...

    @LayerSurface.request(Argument(T.Object))
    def get_popup(self): ...

    @LayerSurface.request(_uint)
    def ack_configure(self, serial):
        self._marshal(6, serial)

    @LayerSurface.event(_uint, _uint, _uint)
    def configure(self): ...

    @LayerSurface.event()
    def closed(self): ...


class LayerShellProxy(Proxy):
    interface = LayerShell

    @LayerShell.request(
        Argument(T.NewId, interface=LayerSurface),
        Argument(T.Object, interface=WlSurface),
        Argument(T.Object, interface=WlOutput, nullable=True),
        _uint,
        Argument(T.String),
    )
    def get_layer_surface(self, surface):
        return self._marshal_constructor(0, LayerSurface, surface, None, 3, "relaytv")


class PixelProxy(Proxy):
    interface = PixelManager

    @PixelManager.request()
    def destroy(self): ...

    @PixelManager.request(Argument(T.NewId, interface=WlBuffer), _uint, _uint, _uint, _uint)
    def transparent_pixel(self):
        return self._marshal_constructor(1, WlBuffer, 0, 0, 0, 0)


class IdleProxy(Proxy):
    interface = IdleInhibitor


class ManagerProxy(Proxy):
    interface = IdleManager

    @IdleManager.request()
    def destroy(self): ...

    @IdleManager.request(
        Argument(T.NewId, interface=IdleInhibitor), Argument(T.Object, interface=WlSurface)
    )
    def create_inhibitor(self, surface):
        return self._marshal_constructor(1, IdleInhibitor, surface)


for proxy in (LayerProxy, LayerShellProxy, PixelProxy, IdleProxy, ManagerProxy):
    proxy.interface.proxy_class = proxy
    proxy.interface._gen_c()


def hold_wayland_inhibitor() -> bool:
    with Display() as display:
        registry = display.get_registry()
        globals_by_name = {}
        registry.dispatcher["global"] = lambda _, key, name, version: globals_by_name.update(
            {name: key}
        )
        display.roundtrip()
        required = (WlCompositor, LayerShell, PixelManager, IdleManager)
        if not all(interface.name in globals_by_name for interface in required):
            return False
        compositor, shell, pixels, manager = (
            registry.bind(globals_by_name[interface.name], interface, 1) for interface in required
        )
        surface = compositor.create_surface()
        layer = shell.get_layer_surface(surface)
        pixel = pixels.transparent_pixel()
        region = compositor.create_region()
        surface.set_input_region(region)
        layer.set_size(1, 1)
        closed = False

        def configure(_, serial, width, height):
            layer.ack_configure(serial)
            surface.attach(pixel, 0, 0)
            surface.damage(0, 0, 1, 1)
            surface.commit()

        def close(_):
            nonlocal closed
            closed = True

        layer.dispatcher["configure"] = configure
        layer.dispatcher["closed"] = close
        surface.commit()
        display.roundtrip()
        inhibitor = manager.create_inhibitor(surface)
        display.roundtrip()
        signal.alarm(0)
        print("RelayTV display inhibitor: Wayland", file=sys.stderr, flush=True)
        while not closed:
            display.flush()
            if sys.stdin in select.select([sys.stdin, display.get_fd()], [], [])[0]:
                break
            display.dispatch(block=True)
        del inhibitor
        return True
