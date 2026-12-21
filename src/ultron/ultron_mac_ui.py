"""Native macOS UI for the Ultron desktop app (AppKit).

On Windows the desktop app is a pystray tray icon plus a Tk floating orb. On a
Mac both of those want the main thread (and AppKit's NSApplication is a
per-process singleton), so here one small AppKit run loop owns everything:

- a menu-bar item (``NSStatusItem``) — the tray, with the same menu;
- a borderless, transparent, always-on-top orb window — click opens Ultron,
  drag moves it (position is remembered), right-click shows the menu;
- Pilot mode's status pill, drawn by ``pilot_pill`` and drawn above all apps.

The code is intentionally plain: the run loop pulls events every ~40 ms and
calls ``_tick``, which reads the shared ``UltronApp`` state (set from other
threads) and redraws only what changed. AppKit objects are only touched on the
main thread; the background threads just write attributes.
"""

from __future__ import annotations

import io
import logging
import subprocess
import threading
import time

import AppKit as A
import objc

log = logging.getLogger("ultron.desktop")


def _nsimage(png: bytes, pt_w: float, pt_h: float):
    """An NSImage from PNG bytes, sized in points (the pixels carry the Retina
    scale)."""
    img = A.NSImage.alloc().initWithData_(png)
    img.setSize_(A.NSMakeSize(float(pt_w), float(pt_h)))
    return img


class _OrbView(A.NSView):
    """Draws the current orb frame plus the "ULTRON" label, and handles the mouse."""

    @objc.python_method
    def setup(self, ctl) -> None:  # noqa: ANN001
        self.ctl = ctl

    def isFlipped(self) -> bool:  # top-left origin, like the rest of the app
        return True

    def acceptsFirstMouse_(self, _event) -> bool:
        return True

    def drawRect_(self, rect) -> None:  # noqa: ANN001
        ctl = self.ctl
        A.NSColor.clearColor().set()
        A.NSRectFill(rect)
        img = ctl.orb_nsimage()
        if img is not None:
            img.drawInRect_(A.NSMakeRect(0, 0, ctl.orb_w, ctl.orb_w))
        ctl.draw_label()

    def mouseDown_(self, event) -> None:  # noqa: ANN001
        self.ctl.mouse_down(event)

    def mouseDragged_(self, event) -> None:  # noqa: ANN001
        self.ctl.mouse_dragged(event)

    def mouseUp_(self, event) -> None:  # noqa: ANN001
        self.ctl.mouse_up(event)

    def rightMouseDown_(self, event) -> None:  # noqa: ANN001
        self.ctl.right_click(event)


class _PillView(A.NSView):
    """Draws Pilot mode's status pill image."""

    @objc.python_method
    def setup(self, ctl) -> None:  # noqa: ANN001
        self.ctl = ctl

    def isFlipped(self) -> bool:
        return True

    def drawRect_(self, rect) -> None:  # noqa: ANN001
        A.NSColor.clearColor().set()
        A.NSRectFill(rect)
        img = self.ctl._pill_ns
        if img is not None:
            img.drawInRect_(A.NSMakeRect(0, 0, self.ctl._pill_w, self.ctl._pill_h))


class _MenuDelegate(A.NSObject):
    """Menu target/delegate: rebuilds the menu before it opens and runs actions by tag."""

    @objc.python_method
    def setup(self, ui) -> None:  # noqa: ANN001
        self.ui = ui

    def menuNeedsUpdate_(self, menu) -> None:  # noqa: ANN001
        self.ui._fill_menu(menu)

    def handleAction_(self, sender) -> None:  # noqa: ANN001
        self.ui._run_action(sender)


_ORB_STATES = (
    "idle",
    "starting",
    "paused",
    "hearing",
    "speaking",
    "thinking",
    "follow",
    "error",
)


class MacUI:
    """Menu-bar item + floating orb + Pilot pill on a single AppKit run loop."""

    ORB_PT = 96.0

    def __init__(self, app) -> None:  # noqa: ANN001
        from ultron import ultron_desktop as ud

        self.app = app
        self.ud = ud
        self.icon = None  # kept for UltronApp.set_state; the tick reads app.state
        self.title = ""
        self._stop = False
        self._actions: list = []
        self._press: tuple | None = None

        screen = A.NSScreen.mainScreen()
        self._scale = float(screen.backingScaleFactor()) if screen else 1.0
        self.orb_w = self.ORB_PT
        self.label_h = round(self.orb_w * 0.3)
        self.total_h = self.orb_w + self.label_h
        self.size_px = round(self.orb_w * self._scale)
        self.tick = 0

        self.pil_png: dict[str, list[bytes]] = {}
        self._orb_ns: dict[tuple[str, int], object] = {}
        self._orb_state = "starting"
        self._orb_index = 0
        self._orb_shown = False
        self._last_state = ""
        self._status_icons: dict[str, object] = {}

        self._pill_shown = False
        self._pill_status = ""
        self._pill_last: tuple = ()
        self._pill_ns = None
        self._pill_w = 440.0
        self._pill_h = 44.0

        self._setup_appkit()
        self._build_windows()

    # -- setup ---------------------------------------------------------------------------

    def _setup_appkit(self) -> None:
        self.nsapp = A.NSApplication.sharedApplication()
        # Accessory: no Dock icon, but windows and a menu-bar item are allowed.
        self.nsapp.setActivationPolicy_(A.NSApplicationActivationPolicyAccessory)
        self.nsapp.finishLaunching()

        self.status = A.NSStatusBar.systemStatusBar().statusItemWithLength_(
            A.NSVariableStatusItemLength
        )
        self.status.setVisible_(True)
        self.button = self.status.button()
        self.button.setToolTip_("Ultron: starting up")
        self.status.setImage_(self._status_icon((110, 110, 110)))

        self.delegate = _MenuDelegate.alloc().init()
        self.delegate.setup(self)
        self.menu = A.NSMenu.alloc().initWithTitle_("Ultron")
        self.menu.setAutoenablesItems_(False)
        self.menu.setDelegate_(self.delegate)
        self.status.setMenu_(self.menu)

    def _make_window(self, x: float, y: float, w: float, h: float, level: int, ignores: bool):
        win = A.NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
            A.NSMakeRect(x, y, w, h),
            A.NSWindowStyleMaskBorderless,
            A.NSBackingStoreBuffered,
            False,
        )
        win.setOpaque_(False)
        win.setBackgroundColor_(A.NSColor.clearColor())
        win.setHasShadow_(False)
        win.setLevel_(level)
        win.setIgnoresMouseEvents_(ignores)
        win.setReleasedWhenClosed_(False)
        win.setHidesOnDeactivate_(False)
        win.setCollectionBehavior_(
            A.NSWindowCollectionBehaviorCanJoinAllSpaces
            | A.NSWindowCollectionBehaviorStationary
            | A.NSWindowCollectionBehaviorIgnoresCycle
            | A.NSWindowCollectionBehaviorFullScreenAuxiliary
        )
        return win

    def _build_windows(self) -> None:
        # -- the orb (bottom-right of the main screen by default) --
        pos = self.app.s.get("widget_pos")
        if pos and len(pos) == 2:
            x, y = float(pos[0]), float(pos[1])
        else:
            vf = A.NSScreen.mainScreen().visibleFrame()
            x = float(vf.origin.x + vf.size.width - self.orb_w - 24)
            y = float(vf.origin.y + 24)
        x, y = self._clamp(x, y)
        self.orb_win = self._make_window(
            x, y, self.orb_w, self.total_h, A.NSStatusWindowLevel, ignores=False
        )
        self.orb_win.setAlphaValue_(0.6)
        self.orb_view = _OrbView.alloc().initWithFrame_(
            A.NSMakeRect(0, 0, self.orb_w, self.total_h)
        )
        self.orb_view.setup(self)
        self.orb_win.setContentView_(self.orb_view)

        # -- Pilot's status pill (top centre, below the menu bar) --
        vf = A.NSScreen.mainScreen().visibleFrame()
        px = float(vf.origin.x + (vf.size.width - self._pill_w) / 2)
        py = float(vf.origin.y + vf.size.height - 10 - self._pill_h)
        self.pill_win = self._make_window(
            px, py, self._pill_w, self._pill_h, A.NSStatusWindowLevel + 1, ignores=True
        )
        self.pill_win.setAlphaValue_(1.0)
        self.pill_view = _PillView.alloc().initWithFrame_(
            A.NSMakeRect(0, 0, self._pill_w, self._pill_h)
        )
        self.pill_view.setup(self)
        self.pill_win.setContentView_(self.pill_view)

    # -- menu bar icon -------------------------------------------------------------------

    def _status_icon(self, rgb: tuple[int, int, int]):
        from PIL import Image

        img = self.app._image(rgb)  # 64x64 PIL circle, same as the Windows tray icon
        px = max(18, round(18 * self._scale))
        img = img.resize((px, px), Image.LANCZOS)
        buf = io.BytesIO()
        img.save(buf, "PNG")
        return _nsimage(buf.getvalue(), 18.0, 18.0)

    # -- menu ----------------------------------------------------------------------------

    def _fill_menu(self, menu) -> None:  # noqa: ANN001
        app, ud = self.app, self.ud
        self._actions = []
        menu.removeAllItems()

        def add(title, fn=None, checked=None, key=""):  # noqa: ANN001
            item = A.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
                title, "handleAction:" if fn is not None else None, key
            )
            if fn is not None:
                item.setTarget_(self.delegate)
                item.setTag_(len(self._actions))
                self._actions.append(fn)
            if checked is not None:
                item.setState_(1 if checked else 0)
            menu.addItem_(item)
            return item

        add("Open Ultron", lambda: self._spawn(ud.open_hud), key="o")
        add(
            "Floating widget",
            lambda: app.toggle_widget(),
            checked=bool(app.s.get("widget", True)),
        )
        add(
            'Listening ("Ultron")',
            lambda: self._toggle("listening"),
            checked=bool(app.s.get("listening", True)),
        )
        add(
            "Private voice (offline, robotic)",
            lambda: self._toggle("private_voice"),
            checked=bool(app.s.get("private_voice", False)),
        )

        sub = A.NSMenu.alloc().initWithTitle_("Microphone")
        sub.setAutoenablesItems_(False)
        try:
            mics = ud.list_mics()
        except Exception:  # noqa: BLE001 - PortAudio missing/broken: still show the menu
            log.warning("Could not list microphones", exc_info=True)
            mics = []
        if not mics:
            none = A.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
                "No microphone found", None, ""
            )
            none.setEnabled_(False)
            sub.addItem_(none)
        for name in mics:
            it = A.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
                name, "handleAction:", ""
            )
            it.setTarget_(self.delegate)
            it.setTag_(len(self._actions))
            self._actions.append(lambda n=name: self._set_mic(n))
            it.setState_(1 if app.s.get("mic") == name else 0)
            sub.addItem_(it)
        parent = A.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
            "Microphone", None, ""
        )
        parent.setSubmenu_(sub)
        menu.addItem_(parent)

        try:
            auto = ud.autostart_on()
        except Exception:  # noqa: BLE001
            auto = False
        add(
            "Start with macOS login",
            lambda: self._spawn(lambda: ud.set_autostart(not auto)),
            checked=auto,
        )
        add(
            "Pilot mode (I drive the Mac)",
            lambda: self._spawn(lambda: app._set_pilot(not app.pilot)),
            checked=bool(app.pilot),
        )
        menu.addItem_(A.NSMenuItem.separatorItem())
        add(
            "Support Ultron",
            lambda: self._spawn(
                lambda: ud.webbrowser.open(
                    "https://github.com/codeWithNitish01/OpenUltron#support-ultron"
                )
            ),
        )
        add("Quit Ultron", lambda: app.quit(self, None), key="q")

    def _run_action(self, sender) -> None:  # noqa: ANN001
        idx = int(sender.tag())
        if 0 <= idx < len(self._actions):
            try:
                self._actions[idx]()
            except Exception:  # noqa: BLE001 - never let a menu action kill the loop
                log.exception("Menu action failed")

    @staticmethod
    def _spawn(fn) -> None:  # noqa: ANN001
        threading.Thread(target=fn, daemon=True).start()

    def _toggle(self, key: str) -> None:
        app, ud = self.app, self.ud
        app.s[key] = not app.s[key]
        ud.save_settings(app.s)
        if key == "listening" and not app.s[key]:
            app.mouth.stop()

    def _set_mic(self, name: str) -> None:
        app, ud = self.app, self.ud
        app.s["mic"] = name
        ud.save_settings(app.s)
        app.ears.restart.set()

    def notify(self, message: str, title: str = "Ultron") -> None:
        """Reminder pop-up: Notification Center via osascript (no bundle id needed)."""

        def go() -> None:
            script = (
                "on run argv\n"
                "display notification (item 1 of argv) with title (item 2 of argv)\n"
                "end run"
            )
            try:
                subprocess.run(
                    ["osascript", "-e", script, message, title],
                    capture_output=True,
                    timeout=10,
                )
            except Exception:  # noqa: BLE001 - a missing notification is harmless
                pass

        threading.Thread(target=go, daemon=True, name="ultron-notify").start()

    def stop(self) -> None:
        self._stop = True

    # -- orb -----------------------------------------------------------------------------

    def _clamp(self, x: float, y: float) -> tuple[float, float]:
        frames = []
        for s in A.NSScreen.screens() or []:
            f = s.frame()
            frames.append(
                (float(f.origin.x), float(f.origin.y), float(f.size.width), float(f.size.height))
            )
        if not frames:
            return x, y
        left = min(f[0] for f in frames)
        right = max(f[0] + f[2] for f in frames)
        bottom = min(f[1] for f in frames)
        top = max(f[1] + f[3] for f in frames)
        x = min(max(left, x), max(left, right - self.orb_w))
        y = min(max(bottom, y), max(bottom, top - self.total_h))
        return x, y

    def _render_orb(self) -> None:
        ud = self.ud
        out: dict[str, list[bytes]] = {}
        try:
            for st in _ORB_STATES:
                frames = ud.orb_frames(st, self.size_px)
                pngs = []
                for f in frames:
                    buf = io.BytesIO()
                    f.save(buf, "PNG")
                    pngs.append(buf.getvalue())
                out[st] = pngs
        except Exception:  # noqa: BLE001
            log.exception("Orb rendering failed")
        self.pil_png = out

    def orb_nsimage(self):
        frames = self.pil_png.get(self._orb_state) or self.pil_png.get("idle")
        if not frames:
            return None
        key_state = self._orb_state if self._orb_state in self.pil_png else "idle"
        i = self._orb_index % len(frames)
        key = (key_state, i)
        img = self._orb_ns.get(key)
        if img is None:
            img = _nsimage(frames[i], self.orb_w, self.orb_w)
            self._orb_ns[key] = img
        return img

    def draw_label(self) -> None:
        """The red "ULTRON" under the orb, with a dark shadow for legibility."""
        from Foundation import NSString

        text = NSString.stringWithString_("ULTRON")
        font = A.NSFont.boldSystemFontOfSize_(13.0 if self._scale < 2 else 14.0)
        attrs = {
            A.NSFontAttributeName: font,
            A.NSKernAttributeName: 1.6,
        }
        size = text.sizeWithAttributes_(attrs)
        x = (self.orb_w - float(size.width)) / 2
        y = self.orb_w + (self.label_h - float(size.height)) / 2
        shadow = {**attrs, A.NSForegroundColorAttributeName: A.NSColor.colorWithCalibratedRed_green_blue_alpha_(0.10, 0.01, 0.01, 0.85)}
        main = {**attrs, A.NSForegroundColorAttributeName: A.NSColor.colorWithCalibratedRed_green_blue_alpha_(1.0, 0.23, 0.18, 1.0)}
        text.drawAtPoint_withAttributes_(A.NSMakePoint(x + 1, y + 1), shadow)
        text.drawAtPoint_withAttributes_(A.NSMakePoint(x, y), main)

    @objc.python_method
    def mouse_down(self, _event) -> None:  # noqa: ANN001
        loc = A.NSEvent.mouseLocation()
        o = self.orb_win.frame().origin
        self._press = (float(loc.x), float(loc.y), float(o.x), float(o.y), False)

    @objc.python_method
    def mouse_dragged(self, _event) -> None:  # noqa: ANN001
        if not self._press:
            return
        loc = A.NSEvent.mouseLocation()
        mx, my, ox, oy, moved = self._press
        dx, dy = float(loc.x) - mx, float(loc.y) - my
        if moved or abs(dx) + abs(dy) > 4:
            self._press = (mx, my, ox, oy, True)
            x, y = self._clamp(ox + dx, oy + dy)
            self.orb_win.setFrameOrigin_(A.NSMakePoint(x, y))

    @objc.python_method
    def mouse_up(self, _event) -> None:  # noqa: ANN001
        press, self._press = self._press, None
        if press and press[4]:
            o = self.orb_win.frame().origin
            self.app.s["widget_pos"] = [float(o.x), float(o.y)]
            try:
                self.ud.save_settings(self.app.s)
            except OSError:
                log.warning("Could not save widget position")
        elif press:
            self._spawn(self.ud.open_hud)

    @objc.python_method
    def right_click(self, event) -> None:  # noqa: ANN001
        try:
            self._fill_menu(self.menu)
            A.NSMenu.popUpContextMenu_withEvent_forView_(
                self.menu, event, self.orb_view
            )
        except Exception:  # noqa: BLE001
            log.exception("Could not open the orb menu")

    # -- per-tick sync -------------------------------------------------------------------

    def _apply_status(self, state: str) -> None:
        app = self.app
        rgb = app.COLORS.get(state, app.COLORS["idle"])
        img = self._status_icons.get(state)
        if img is None:
            img = self._status_icons[state] = self._status_icon(rgb)
        try:
            self.button.setImage_(img)
            self.button.setToolTip_(app.TIPS.get(state, self.app.TIPS["idle"]))
        except Exception:  # noqa: BLE001
            pass

    def _sync_orb(self, state: str) -> None:
        app, ud = self.app, self.ud
        visible = bool(app.s.get("widget", True))
        if visible != self._orb_shown:
            self._orb_shown = visible
            if visible:
                self.orb_win.orderFrontRegardless()
            else:
                self.orb_win.orderOut_(None)
        if not visible:
            return
        alpha = ud.Widget.ALPHA.get(state, 0.9)
        if abs(self.orb_win.alphaValue() - alpha) > 0.01:
            self.orb_win.setAlphaValue_(alpha)
        self._orb_state = state
        self._orb_index = (
            self.tick if state in ud.Widget.ACTIVE else self.tick // 2
        )
        self.orb_view.setNeedsDisplay_(True)

    def _sync_pill(self, now: float) -> None:
        from ultron import pilot_pill

        app = self.app
        status = app.pilot or ""
        if status != self._pill_status:
            self._pill_status = status
            if status:
                self.pill_win.orderFrontRegardless()
                self._pill_shown = True
            else:
                self.pill_win.orderOut_(None)
                self._pill_shown = False
        if not status:
            return
        info = app.pilot_info
        working = pilot_pill.mood(status) == "busy" and status != "ready"
        secs = (
            now - info["since"] if working and info["since"] else info["took"]
        )
        frame = (status, info["step"], round(secs, 1), self.tick if working else 0)
        if frame == self._pill_last:  # idle: nothing moves, nothing to redraw
            return
        self._pill_last = frame
        img = pilot_pill.render(status, info["step"], secs, self.tick, self._scale)
        buf = io.BytesIO()
        img.save(buf, "PNG")
        self._pill_ns = _nsimage(
            buf.getvalue(),
            float(pilot_pill.W),
            float(pilot_pill.H),
        )
        self.pill_view.setNeedsDisplay_(True)

    def _tick(self) -> None:
        self.tick += 1
        state = self.app.state or "starting"
        if state != self._last_state:
            self._last_state = state
            self._apply_status(state)
        self._sync_orb(state)
        self._sync_pill(time.time())

    # -- run loop ------------------------------------------------------------------------

    def _pump(self) -> None:
        ev = self.nsapp.nextEventMatchingMask_untilDate_inMode_dequeue_(
            A.NSEventMaskAny,
            A.NSDate.dateWithTimeIntervalSinceNow_(0.04),
            A.NSDefaultRunLoopMode,
            True,
        )
        if ev is not None:
            self.nsapp.sendEvent_(ev)

    def start(self) -> None:
        """Show the orb and start rendering its frames in the background."""
        self.orb_win.orderFrontRegardless()
        self._orb_shown = bool(self.app.s.get("widget", True))
        if not self._orb_shown:
            self.orb_win.orderOut_(None)
        threading.Thread(target=self._render_orb, daemon=True, name="ultron-orb").start()

    def run(self) -> None:
        while (
            not self.app.done
            and not self._stop
            and not self.app.quit_requested.is_set()
        ):
            self._pump()
            self._tick()
        if not self.app.done:
            self.app.quit(self, None)
        for win in (self.orb_win, self.pill_win):
            try:
                win.orderOut_(None)
            except Exception:  # noqa: BLE001
                pass
