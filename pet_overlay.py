"""
Borderless, truly transparent mascot window for the macOS pet (AppKit via
pyobjc). Tk 9 cannot composite an alpha window, so the robot is drawn in a
clear NSPanel that floats on every Space (fullscreen apps included), while
tkinter keeps owning the menu, dialogs and info windows in the same process:
Tk's aqua event loop pumps NSApp, so the panel needs no second run loop.

The panel reports clicks back through a callback (Tk screen coordinates) so
pet_app can pop its Tk menu at the pointer.
"""

import logging

import objc

logger = logging.getLogger("pet-overlay")
from AppKit import (
    NSBezierPath, NSColor, NSFont, NSFontAttributeName,
    NSForegroundColorAttributeName, NSImage, NSMakeRect, NSPanel, NSScreen,
    NSView, NSWindowCollectionBehaviorCanJoinAllSpaces,
    NSWindowCollectionBehaviorFullScreenAuxiliary, NSWindowStyleMaskBorderless,
    NSCompositingOperationSourceOver, NSStatusWindowLevel,
)
from Foundation import NSMakePoint, NSString, NSZeroRect

LABEL_H = 20


class _PetView(NSView):
    """Draws the current frame + status label; detects click vs drag."""

    def initWithFrame_(self, frame):
        self = objc.super(_PetView, self).initWithFrame_(frame)
        if self is None:
            return None
        self.image = None
        self.label = ""
        self.label_rgb = (0.81, 0.89, 1.0)
        self.dim = False
        self.rec_dot = False
        self.on_click = None
        self._down_origin = None
        return self

    def isFlipped(self):
        return False

    def drawRect_(self, rect):
        # An exception escaping drawRect_ aborts the whole process (PyObjC
        # rethrows into AppKit); never let one out.
        try:
            self._draw()
        except Exception:
            logger.exception("pet overlay draw failed")

    def _draw(self):
        b = self.bounds()
        if self.image is not None:
            img_rect = NSMakeRect(0, LABEL_H, b.size.width,
                                  b.size.height - LABEL_H)
            self.image.drawInRect_fromRect_operation_fraction_(
                img_rect, NSZeroRect, NSCompositingOperationSourceOver,
                0.35 if self.dim else 1.0)
        if self.rec_dot:
            NSColor.systemRedColor().set()
            d = 10
            NSBezierPath.bezierPathWithOvalInRect_(
                NSMakeRect(b.size.width - d - 6, b.size.height - d - 6, d, d)
            ).fill()
        if self.label:
            r, g, bl = self.label_rgb
            attrs = {
                NSFontAttributeName: NSFont.boldSystemFontOfSize_(11),
                NSForegroundColorAttributeName:
                    NSColor.colorWithCalibratedRed_green_blue_alpha_(r, g, bl, 1.0),
            }
            text = NSString.stringWithString_(self.label)
            size = text.sizeWithAttributes_(attrs)
            text.drawAtPoint_withAttributes_(
                NSMakePoint((b.size.width - size.width) / 2, 3), attrs)

    # Click vs drag: the window moves itself (movableByWindowBackground);
    # a mouseUp with an unmoved window origin is a click.
    def mouseDown_(self, event):
        f = self.window().frame()
        self._down_origin = (f.origin.x, f.origin.y)

    def mouseUp_(self, event):
        # Record the click only; calling into Tk from an ObjC frame nested in
        # Tcl's event loop corrupted the Python thread state (fatal abort in
        # PyEval_RestoreThread). The Tk timer polls take_click() instead.
        f = self.window().frame()
        if self._down_origin and self.on_click is not None:
            dx = abs(f.origin.x - self._down_origin[0])
            dy = abs(f.origin.y - self._down_origin[1])
            if dx < 3 and dy < 3:
                loc = event.locationInWindow()
                sp = self.window().convertPointToScreen_(loc)
                self.on_click.append((sp.x, sp.y))
        self._down_origin = None


class PetOverlay:
    """The clear floating panel; one instance per pet process."""

    def __init__(self, frame_paths, base_width, click_callback=None, scale=1.0):
        # click_callback is unused (kept for signature compatibility); clicks
        # are queued and fetched from the Tk loop via take_click().
        self._clicks = []
        self.images = [NSImage.alloc().initWithContentsOfFile_(str(p))
                       for p in frame_paths]
        self.images = [i for i in self.images if i is not None]
        if not self.images:
            raise RuntimeError("no mascot frames")
        sz = self.images[0].size()
        self.aspect = sz.height / sz.width
        self.base_width = base_width
        self.scale = scale

        w, h = self._dims()
        # screens()[0] is the primary display (global origin), deterministic
        # across launches; mainScreen() follows keyboard focus.
        screen = NSScreen.screens()[0].frame()
        x = screen.size.width - w - 40
        y = screen.size.height - h - 60
        self.panel = NSPanel.alloc().initWithContentRect_styleMask_backing_defer_(
            NSMakeRect(x, y, w, h), NSWindowStyleMaskBorderless, 2, False)
        self.panel.setOpaque_(False)
        self.panel.setBackgroundColor_(NSColor.clearColor())
        self.panel.setHasShadow_(False)
        self.panel.setLevel_(NSStatusWindowLevel)
        self.panel.setCollectionBehavior_(
            NSWindowCollectionBehaviorCanJoinAllSpaces
            | NSWindowCollectionBehaviorFullScreenAuxiliary)
        self.panel.setMovableByWindowBackground_(True)
        self.panel.setHidesOnDeactivate_(False)
        self.panel.setReleasedWhenClosed_(False)

        self.view = _PetView.alloc().initWithFrame_(NSMakeRect(0, 0, w, h))
        self.view.on_click = self._clicks
        self.panel.setContentView_(self.view)
        self.panel.orderFrontRegardless()

    def take_click(self):
        """Pop the oldest pending click (cocoa screen coords) or None."""
        if self._clicks:
            return self._clicks.pop(0)
        return None

    def _dims(self):
        w = self.base_width * self.scale
        return w, w * self.aspect + LABEL_H

    def set_scale(self, scale):
        self.scale = scale
        f = self.panel.frame()
        top = f.origin.y + f.size.height
        w, h = self._dims()
        self.panel.setFrame_display_(
            NSMakeRect(f.origin.x, top - h, w, h), True)
        self.view.setFrame_(NSMakeRect(0, 0, w, h))
        self.view.setNeedsDisplay_(True)

    def render(self, frame_index, label, label_rgb, dim, rec_dot):
        v = self.view
        v.image = self.images[frame_index % len(self.images)]
        v.label = label
        v.label_rgb = label_rgb
        v.dim = dim
        v.rec_dot = rec_dot
        v.setNeedsDisplay_(True)

    def show(self):
        self.panel.orderFrontRegardless()

    def hide(self):
        self.panel.orderOut_(None)

    def close(self):
        self.panel.orderOut_(None)
        self.panel.close()

    def tk_pointer_coords(self, sx, sy):
        """Cocoa screen point (bottom-left origin) → Tk coords (top-left)."""
        screen = NSScreen.screens()[0].frame()
        return int(sx), int(screen.size.height - sy)
