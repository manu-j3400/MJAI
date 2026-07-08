"""UnamOS floating overlay — pill at bottom center of the ACTIVE screen.

The active screen is the one holding the mouse pointer (where the user is
looking), not the built-in display. With an external monitor as main display,
pinning to the built-in panel meant the pill rendered on a screen the user
never watched — the original "overlay doesn't work" bug.
"""
import logging
from AppKit import (
    NSEvent, NSPanel, NSTextField, NSColor, NSFont, NSBox,
    NSMakeRect, NSMakePoint, NSMakeSize, NSBackingStoreBuffered,
    NSTextAlignmentCenter, NSTextAlignmentLeft, NSLineBreakByWordWrapping,
    NSFontAttributeName, NSStringDrawingUsesLineFragmentOrigin,
    NSStringDrawingUsesFontLeading,
    NSScreen,
    NSWindowCollectionBehaviorCanJoinAllSpaces,
    NSWindowCollectionBehaviorStationary,
    NSWindowCollectionBehaviorIgnoresCycle,
    NSWindowCollectionBehaviorFullScreenAuxiliary,
    NSWindowStyleMaskNonactivatingPanel,
)
from Foundation import NSString

_W      = 680
_H      = 72
_Y      = 200       # pixels from bottom of the active screen
_CORNER = 20.0
_LEVEL  = 1500      # above screensaver level (NSScreenSaverWindowLevel = 1000)

# UnamOS identity: calm charcoal bar, a ✦ accent that carries state color,
# soft gray text, and a live mode chip on the right (DEEP/FLOW/REST…) in the
# mode's own color — the pill doubles as a focus-mode indicator.
_PILL   = (0.115, 0.115, 0.135, 0.96)   # background
_BORDER = (1.0, 1.0, 1.0, 0.08)          # hairline border
_ACCENT = (0.94, 0.45, 0.32, 1.0)        # default ✦ color (UnamOS orange)
_TEXT   = (0.90, 0.90, 0.92, 1.0)        # label color

# Mode → signature color (chip text + ✦ when idle in that mode)
MODE_COLORS = {
    "BOOT":  (0.95, 0.72, 0.30, 1.0),   # amber — warming up
    "DEEP":  (0.55, 0.58, 1.00, 1.0),   # indigo — deep focus
    "FLOW":  (0.35, 0.85, 0.70, 1.0),   # teal — in the groove
    "REST":  (0.62, 0.62, 0.68, 1.0),   # soft gray — off the clock
    "COMMS": (0.94, 0.45, 0.32, 1.0),   # orange — people time
    "ADMIN": (0.80, 0.55, 0.95, 1.0),   # violet — errands and inbox
    "GRIND": (0.93, 0.35, 0.45, 1.0),   # red — heads down
    "HUNT":  (0.60, 0.85, 0.40, 1.0),   # green — exploring
}

log = logging.getLogger(__name__)


class Overlay:
    def __init__(self):
        self._panel  = None
        self._box    = None
        self._label  = None
        self._accent = None
        self._chip_box   = None
        self._chip_label = None
        self._mode = ""

    # ── Screen selection ───────────────────────────────────────────────────────

    def _screen(self):
        """Screen the user is working on: the one holding the mouse pointer,
        falling back to the screen with keyboard focus."""
        try:
            p = NSEvent.mouseLocation()
            for s in NSScreen.screens():
                f = s.frame()
                if (f.origin.x <= p.x <= f.origin.x + f.size.width and
                        f.origin.y <= p.y <= f.origin.y + f.size.height):
                    return s
        except Exception:
            pass
        s = NSScreen.mainScreen()
        return s if s is not None else NSScreen.screens()[0]

    def _origin(self):
        sf = self._screen().frame()
        x  = sf.origin.x + (sf.size.width  - _W) / 2
        y  = sf.origin.y + _Y
        return x, y

    # ── Build ──────────────────────────────────────────────────────────────────

    def _build(self):
        x, y = self._origin()

        # styleMask MUST NOT be 0: macOS 26's window server refuses to
        # composite borderless (styleMask=0) windows entirely — they exist in
        # the window list but are never drawn (verified via
        # CGWindowListCopyWindowInfo: onscreen=False at every level).
        # NonactivatingPanel both composites and never steals focus.
        panel = NSPanel.alloc().initWithContentRect_styleMask_backing_defer_(
            NSMakeRect(x, y, _W, _H), NSWindowStyleMaskNonactivatingPanel,
            NSBackingStoreBuffered, False
        )
        panel.setLevel_(_LEVEL)
        panel.setOpaque_(False)
        panel.setBackgroundColor_(NSColor.clearColor())
        # macOS 26: shadow on a transparent borderless window can stall the
        # window's render pipeline — backing store stays empty (2KB) and the
        # compositor never draws it. Shadow off; the pill needs none anyway.
        panel.setHasShadow_(False)
        panel.setIgnoresMouseEvents_(True)
        # FullScreenAuxiliary is what lets the pill draw OVER fullscreen apps —
        # without it, a fullscreen editor/browser hides the pill entirely.
        panel.setCollectionBehavior_(
            NSWindowCollectionBehaviorCanJoinAllSpaces |
            NSWindowCollectionBehaviorStationary |
            NSWindowCollectionBehaviorIgnoresCycle |
            NSWindowCollectionBehaviorFullScreenAuxiliary
        )
        panel.setAlphaValue_(0.0)

        cv = panel.contentView()
        # Force Core Animation backing — macOS 26 renders window content via
        # the layer pipeline; non-layer-backed drawing can produce an empty
        # backing store in bundled apps.
        cv.setWantsLayer_(True)

        # NSBox (NSBoxCustom) is the most reliable AppKit way to draw a colored
        # rounded rect. It uses NSBezierPath internally — no CGColor conversion,
        # no CALayer, no custom drawRect_ needed.
        box = NSBox.alloc().initWithFrame_(NSMakeRect(0, 0, _W, _H))
        box.setBoxType_(4)    # NSBoxCustom
        box.setFillColor_(
            NSColor.colorWithCalibratedRed_green_blue_alpha_(*_PILL)
        )
        box.setBorderColor_(
            NSColor.colorWithCalibratedRed_green_blue_alpha_(*_BORDER)
        )
        box.setBorderWidth_(1.0)
        box.setCornerRadius_(_CORNER)
        cv.addSubview_(box)

        # ✦ accent — UnamOS's mark; its color carries state (orange while
        # listening, mode color when idle)
        accent = NSTextField.alloc().initWithFrame_(NSMakeRect(26, 17, 32, _H - 34))
        accent.setEditable_(False)
        accent.setBordered_(False)
        accent.setDrawsBackground_(False)
        accent.setSelectable_(False)
        accent.setStringValue_("✦")
        accent.setTextColor_(
            NSColor.colorWithCalibratedRed_green_blue_alpha_(*_ACCENT)
        )
        accent.setFont_(NSFont.systemFontOfSize_(21))
        cv.addSubview_(accent)

        # Text label — left-aligned next to the accent, soft gray.
        # Width leaves room for the mode chip on the right.
        lbl = NSTextField.alloc().initWithFrame_(NSMakeRect(66, 17, _W - 190, _H - 34))
        lbl.setEditable_(False)
        lbl.setBordered_(False)
        lbl.setDrawsBackground_(False)
        lbl.setSelectable_(False)
        lbl.setAlignment_(NSTextAlignmentLeft)
        lbl.setTextColor_(
            NSColor.colorWithCalibratedRed_green_blue_alpha_(*_TEXT)
        )
        try:
            lbl.setFont_(NSFont.systemFontOfSize_weight_(17, 0.25))
        except Exception:
            lbl.setFont_(NSFont.systemFontOfSize_(17))
        cv.addSubview_(lbl)

        # Mode chip — right side, mode name in its signature color on a
        # tinted rounded background (laid out by _layout_chip)
        chip_box = NSBox.alloc().initWithFrame_(NSMakeRect(_W - 100, 22, 80, 28))
        chip_box.setBoxType_(4)
        chip_box.setBorderWidth_(0.0)
        chip_box.setCornerRadius_(14.0)
        chip_box.setFillColor_(NSColor.clearColor())
        cv.addSubview_(chip_box)

        chip_lbl = NSTextField.alloc().initWithFrame_(NSMakeRect(_W - 90, 26, 70, 17))
        chip_lbl.setEditable_(False)
        chip_lbl.setBordered_(False)
        chip_lbl.setDrawsBackground_(False)
        chip_lbl.setSelectable_(False)
        chip_lbl.setAlignment_(NSTextAlignmentCenter)
        try:
            chip_lbl.setFont_(NSFont.systemFontOfSize_weight_(13, 0.4))
        except Exception:
            chip_lbl.setFont_(NSFont.systemFontOfSize_(13))
        cv.addSubview_(chip_lbl)

        self._accent = accent
        self._chip_box = chip_box
        self._chip_label = chip_lbl

        self._panel = panel
        self._box   = box
        self._label = lbl
        self._layout_chip()

        # Force layout so NSBox draws before the first show() call.
        cv.setNeedsDisplay_(True)
        box.setNeedsDisplay_(True)

        # orderFrontRegardless at alpha=0 registers the panel in all Spaces
        # before the first hotkey press — prevents it from disappearing on
        # Space switch later.
        panel.orderFrontRegardless()
        sf = self._screen().frame()
        log.info(
            "Overlay built at x=%.0f y=%.0f (screen %.0fx%.0f origin %.0f,%.0f)",
            x, y, sf.size.width, sf.size.height, sf.origin.x, sf.origin.y,
        )

    # ── Public API ─────────────────────────────────────────────────────────────

    def set_pill_color(self, r: float, g: float, b: float, a: float = 0.97):
        """Change the pill background colour at runtime."""
        if self._box:
            self._box.setFillColor_(
                NSColor.colorWithCalibratedRed_green_blue_alpha_(r, g, b, a)
            )

    def set_mode(self, mode: str):
        """Update the mode chip (right side of the pill). Main thread only."""
        mode = (mode or "").upper().strip()
        if mode == self._mode:
            return
        self._mode = mode
        if self._panel is not None:
            self._layout_chip()

    def _mode_color(self):
        return MODE_COLORS.get(self._mode, _ACCENT)

    def _layout_chip(self):
        if self._chip_label is None:
            return
        if not self._mode:
            self._chip_label.setStringValue_("")
            self._chip_box.setFillColor_(NSColor.clearColor())
            return
        r, g, b, a = self._mode_color()
        self._chip_label.setStringValue_(self._mode)
        self._chip_label.setTextColor_(
            NSColor.colorWithCalibratedRed_green_blue_alpha_(r, g, b, 1.0)
        )
        self._chip_label.sizeToFit()
        tw = self._chip_label.frame().size.width
        w = tw + 26
        x = _W - w - 18
        self._chip_box.setFrame_(NSMakeRect(x, (_H - 28) / 2, w, 28))
        self._chip_box.setFillColor_(
            NSColor.colorWithCalibratedRed_green_blue_alpha_(r, g, b, 0.14)
        )
        self._chip_label.setFrame_(NSMakeRect(x, (_H - 28) / 2 + 5.5, w, 17))
        # Idle accent adopts the mode color too
        self._accent.setTextColor_(
            NSColor.colorWithCalibratedRed_green_blue_alpha_(r, g, b, 1.0)
        )

    def _apply_compact_layout(self):
        """Single-line pill (listening/thinking/short states)."""
        x, y = self._origin()
        self._panel.setFrame_display_(NSMakeRect(x, y, _W, _H), True)
        self._box.setFrame_(NSMakeRect(0, 0, _W, _H))
        self._accent.setFrame_(NSMakeRect(26, 17, 32, _H - 34))
        self._label.cell().setWraps_(False)
        self._label.setAlignment_(NSTextAlignmentLeft)
        self._label.setFrame_(NSMakeRect(66, 17, _W - 190, _H - 34))
        self._layout_chip()   # chip back on the right

    def _measure_height(self, text: str, width: float, font) -> float:
        try:
            ns = NSString.stringWithString_(text)
            rect = ns.boundingRectWithSize_options_attributes_(
                NSMakeSize(width, 1600),
                NSStringDrawingUsesLineFragmentOrigin | NSStringDrawingUsesFontLeading,
                {NSFontAttributeName: font},
            )
            return float(rect.size.height)
        except Exception:
            return 20.0 * (1 + len(text) // 60)

    def show(self, text: str, color=None):
        if self._panel is None:
            self._build()
        # Follow the user + reset to single-line geometry on every show.
        try:
            self._apply_compact_layout()
        except Exception:
            pass
        self._label.setStringValue_(text)
        # State color goes to the ✦ accent; the text stays calm gray.
        # No color → accent falls back to the current mode's color.
        self._accent.setTextColor_(
            color or NSColor.colorWithCalibratedRed_green_blue_alpha_(*self._mode_color())
        )
        self._panel.setAlphaValue_(1.0)
        self._panel.orderFrontRegardless()
        f = self._panel.frame()
        log.info(
            "Overlay: %s [visible=%s activeSpace=%s at (%.0f,%.0f)]",
            text, self._panel.isVisible(), self._panel.isOnActiveSpace(),
            f.origin.x, f.origin.y,
        )

    def show_response(self, text: str, color=None):
        """Expandable multi-line pill for an answer to a spoken question —
        grows vertically to fit (capped), left-aligned, no mode chip."""
        if self._panel is None:
            self._build()
        text = (text or "").strip()
        inner_w = _W - 92     # left indent (past ✦) + right padding
        pad_v = 30
        h = self._measure_height(text, inner_w, self._label.font())
        pill_h = int(min(max(h + pad_v, _H), 320))   # clamp 72..320px
        x, y = self._origin()
        self._panel.setFrame_display_(NSMakeRect(x, y, _W, pill_h), True)
        self._box.setFrame_(NSMakeRect(0, 0, _W, pill_h))
        # Accent pinned top-left; chip hidden in answer mode
        self._accent.setFrame_(NSMakeRect(26, pill_h - 40, 32, 26))
        self._chip_label.setStringValue_("")
        self._chip_box.setFillColor_(NSColor.clearColor())
        # Multi-line wrapped label filling the body
        self._label.cell().setWraps_(True)
        self._label.cell().setLineBreakMode_(NSLineBreakByWordWrapping)
        self._label.setAlignment_(NSTextAlignmentLeft)
        self._label.setFrame_(NSMakeRect(66, 15, inner_w, pill_h - pad_v))
        self._label.setStringValue_(text)
        self._accent.setTextColor_(
            color or NSColor.colorWithCalibratedRed_green_blue_alpha_(*self._mode_color())
        )
        self._panel.setAlphaValue_(1.0)
        self._panel.orderFrontRegardless()
        log.info("Overlay response (%dpx): %s", pill_h, text[:60])

    def update(self, text: str, color=None):
        if self._panel is None:
            self.show(text, color)
            return
        self._label.setStringValue_(text)
        if color:
            self._accent.setTextColor_(color)
        log.info("Overlay update: %s", text)

    def hide(self):
        if self._panel is None:
            return
        # setAlphaValue_(0) only — never orderOut_. orderOut_ removes the panel
        # from the window hierarchy, breaking the CanJoinAllSpaces registration
        # so it won't show on other Spaces after a desktop switch.
        self._panel.setAlphaValue_(0.0)
        log.info("Overlay hidden.")
