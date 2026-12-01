"""UnamOS floating overlay — pill at bottom center of the ACTIVE screen.

The active screen is the one holding the mouse pointer (where the user is
looking), not the built-in display. With an external monitor as main display,
pinning to the built-in panel meant the pill rendered on a screen the user
never watched — the original "overlay doesn't work" bug.
"""
import logging
import re
import objc
from AppKit import (
    NSEvent, NSPanel, NSTextField, NSColor, NSFont, NSBox,
    NSMakeRect, NSMakePoint, NSMakeSize, NSBackingStoreBuffered,
    NSTextAlignmentCenter, NSTextAlignmentLeft, NSLineBreakByWordWrapping,
    NSFontAttributeName, NSForegroundColorAttributeName,
    NSStringDrawingUsesLineFragmentOrigin,
    NSStringDrawingUsesFontLeading,
    NSScreen, NSScrollView, NSTextView, NSButton, NSBezelStyleShadowlessSquare,
    NSPasteboard, NSPasteboardTypeString,
    NSWindowCollectionBehaviorCanJoinAllSpaces,
    NSWindowCollectionBehaviorStationary,
    NSWindowCollectionBehaviorIgnoresCycle,
    NSWindowCollectionBehaviorFullScreenAuxiliary,
    NSWindowStyleMaskNonactivatingPanel,
)
from Foundation import (
    NSString, NSObject, NSMakeRange,
    NSAttributedString, NSMutableAttributedString,
)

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


# ── Reader: scrollable window for long-form answers ─────────────────────────

_READER_BG     = (0.10, 0.10, 0.12, 0.98)
_READER_BORDER = (1.0, 1.0, 1.0, 0.10)


class _ReaderCtl(NSObject):
    """ObjC target for the reader's close button."""
    def initWithHide_(self, fn):
        self = objc.super(_ReaderCtl, self).init()
        if self is None:
            return None
        self._fn = fn
        return self

    def close_(self, sender):
        try:
            self._fn()
        except Exception:
            pass


class Reader:
    """A dark, scrollable window for long results (brainstorm, research,
    summaries) that don't fit the pill. Composites via NonactivatingPanel,
    scroll wheel to read, ✕ to close; the text is also copied to the clipboard.
    """
    def __init__(self):
        self._panel = None
        self._tv = None
        self._accent = None
        self._ctl = None

    def _screen(self):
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

    def _build(self, W, H, x, y):
        panel = NSPanel.alloc().initWithContentRect_styleMask_backing_defer_(
            NSMakeRect(x, y, W, H), NSWindowStyleMaskNonactivatingPanel,
            NSBackingStoreBuffered, False)
        panel.setLevel_(1500)
        panel.setOpaque_(False)
        panel.setBackgroundColor_(NSColor.clearColor())
        panel.setHasShadow_(True)
        panel.setCollectionBehavior_(
            NSWindowCollectionBehaviorCanJoinAllSpaces |
            NSWindowCollectionBehaviorFullScreenAuxiliary)
        cv = panel.contentView()

        box = NSBox.alloc().initWithFrame_(NSMakeRect(0, 0, W, H))
        box.setBoxType_(4)
        box.setBorderWidth_(1.0)
        box.setBorderColor_(NSColor.colorWithCalibratedRed_green_blue_alpha_(*_READER_BORDER))
        box.setFillColor_(NSColor.colorWithCalibratedRed_green_blue_alpha_(*_READER_BG))
        box.setCornerRadius_(18.0)
        cv.addSubview_(box)
        self._box = box

        accent = NSTextField.alloc().initWithFrame_(NSMakeRect(24, H - 46, W - 90, 26))
        accent.setEditable_(False); accent.setBordered_(False)
        accent.setDrawsBackground_(False); accent.setSelectable_(False)
        accent.setTextColor_(NSColor.colorWithCalibratedRed_green_blue_alpha_(*_ACCENT))
        try:
            accent.setFont_(NSFont.systemFontOfSize_weight_(15, 0.4))
        except Exception:
            accent.setFont_(NSFont.systemFontOfSize_(15))
        cv.addSubview_(accent)
        self._accent = accent

        self._ctl = _ReaderCtl.alloc().initWithHide_(self.hide)
        btn = NSButton.alloc().initWithFrame_(NSMakeRect(W - 42, H - 46, 26, 26))
        btn.setTitle_("✕")
        btn.setBezelStyle_(NSBezelStyleShadowlessSquare)
        btn.setBordered_(False)
        btn.setTarget_(self._ctl)
        btn.setAction_("close:")
        cv.addSubview_(btn)
        self._btn = btn

        scroll = NSScrollView.alloc().initWithFrame_(NSMakeRect(16, 16, W - 32, H - 62))
        scroll.setHasVerticalScroller_(True)
        scroll.setDrawsBackground_(False)
        scroll.setBorderType_(0)
        tv = NSTextView.alloc().initWithFrame_(NSMakeRect(0, 0, W - 48, H - 62))
        tv.setEditable_(False)
        tv.setDrawsBackground_(False)
        tv.setSelectable_(True)
        tv.setTextColor_(NSColor.colorWithCalibratedRed_green_blue_alpha_(*_TEXT))
        tv.setFont_(NSFont.systemFontOfSize_(15))
        tv.textContainer().setWidthTracksTextView_(True)
        tv.setVerticallyResizable_(True)
        tv.setHorizontallyResizable_(False)
        tv.setTextContainerInset_(NSMakeSize(6, 8))
        scroll.setDocumentView_(tv)
        cv.addSubview_(scroll)
        self._scroll = scroll
        self._tv = tv
        self._panel = panel

    def _md_attributed(self, text: str):
        """Render lightweight markdown (## headers, **bold**, • bullets) into a
        styled NSAttributedString so the reader shows formatting, not raw
        asterisks. We control the content, so a small parser beats a full lib."""
        base = 15.0
        body = NSFont.systemFontOfSize_(base)
        bold = NSFont.boldSystemFontOfSize_(base)
        head = NSFont.boldSystemFontOfSize_(base + 4)
        text_c = NSColor.colorWithCalibratedRed_green_blue_alpha_(*_TEXT)
        accent_c = NSColor.colorWithCalibratedRed_green_blue_alpha_(*_ACCENT)
        out = NSMutableAttributedString.alloc().init()

        def add(s, font, color):
            if not s:
                return
            out.appendAttributedString_(
                NSAttributedString.alloc().initWithString_attributes_(
                    s, {NSFontAttributeName: font, NSForegroundColorAttributeName: color}))

        lines = text.split("\n")
        for i, line in enumerate(lines):
            s = line.rstrip()
            stripped = s.lstrip()
            if stripped.startswith("#"):
                add(stripped.lstrip("#").strip(), head, accent_c)
            else:
                # normalize bullets, then split on ** for bold runs
                s = re.sub(r"^(\s*)[-*]\s+", r"\1•  ", s)
                for j, part in enumerate(re.split(r"\*\*", s)):
                    part = part.replace("**", "")
                    add(part, bold if j % 2 == 1 else body, text_c)
            if i != len(lines) - 1:
                add("\n", body, text_c)
        return out

    @staticmethod
    def _plain(text: str) -> str:
        """Markdown stripped to clean text for the clipboard."""
        t = re.sub(r"\*\*(.+?)\*\*", r"\1", text)
        t = re.sub(r"(?m)^\s*#{1,6}\s*", "", t)
        return t

    def show(self, text: str, title: str = "UnamOS"):
        text = (text or "").strip()
        sf = self._screen().frame()
        W = int(min(760, sf.size.width * 0.62))
        H = int(sf.size.height * 0.6)
        x = sf.origin.x + (sf.size.width - W) / 2
        y = sf.origin.y + (sf.size.height - H) / 2
        if self._panel is None:
            self._build(W, H, x, y)
        else:
            self._panel.setFrame_display_(NSMakeRect(x, y, W, H), True)
            self._box.setFrame_(NSMakeRect(0, 0, W, H))
            self._accent.setFrame_(NSMakeRect(24, H - 46, W - 90, 26))
            self._btn.setFrame_(NSMakeRect(W - 42, H - 46, 26, 26))
            self._scroll.setFrame_(NSMakeRect(16, 16, W - 32, H - 62))
        self._accent.setStringValue_(f"✦  {title}")
        # Render markdown into styled text (bold headers/names, bullets).
        try:
            self._tv.textStorage().setAttributedString_(self._md_attributed(text))
        except Exception as e:
            log.debug("markdown render failed, plain text: %s", e)
            self._tv.setString_(text)
        self._tv.scrollRangeToVisible_(NSMakeRange(0, 0))
        # Clipboard gets the clean (markdown-stripped) text, paste-ready.
        try:
            pb = NSPasteboard.generalPasteboard()
            pb.clearContents()
            pb.setString_forType_(self._plain(text), NSPasteboardTypeString)
        except Exception:
            pass
        self._panel.setAlphaValue_(1.0)
        self._panel.orderFrontRegardless()
        log.info("Reader shown (%d chars): %s", len(text), title)

    def hide(self):
        if self._panel is not None:
            self._panel.setAlphaValue_(0.0)
            log.info("Reader hidden.")

    def is_visible(self) -> bool:
        return self._panel is not None and self._panel.alphaValue() > 0.5
