"""The parts of macOS that zoomrec needs and Python doesn't offer.

There are two: an invisible display, and moving another app's window onto it. zoomrec can record
without them, so every failure here is a MacError, which it reports once and then carries on.

If a macOS update breaks something, this is the file to look at. Apple doesn't document two of the
features here, but many other apps use them too: CGVirtualDisplay and _AXUIElementGetWindow.
"""

import contextlib
import ctypes
import time
from ctypes import POINTER, byref, c_bool, c_char_p, c_double, c_int, c_long, c_uint32, c_void_p

FRAMEWORKS = "/System/Library/Frameworks/{0}.framework/{0}"
UTF8 = 0x08000100
POINT, SIZE = 1, 2  # The kinds of AXValue that we use.
MOUSE_UP, MODIFIER = 2, 12  # The kinds of CGEvent that we use.
SELF_ONLY = 0  # kCGConfigureForAppOnly: macOS forgets the change when zoomrec ends.


class MacError(Exception):
    """macOS can't do it, or won't let us."""


class Pair(ctypes.Structure):
    """A CGPoint or a CGSize. Both are two doubles."""

    _fields_ = [("a", c_double), ("b", c_double)]


class Rect(ctypes.Structure):
    _fields_ = [("x", c_double), ("y", c_double), ("width", c_double), ("height", c_double)]


def load(path, **functions):
    """Load a library, and declare the functions we use as name=(result, argument, ...)."""
    library = ctypes.CDLL(path)
    for name, (result, *arguments) in functions.items():
        function = getattr(library, name)
        function.restype, function.argtypes = result, arguments
    return library


try:
    cf = load(
        FRAMEWORKS.format("CoreFoundation"),
        CFRelease=(None, c_void_p),
        CFRetain=(c_void_p, c_void_p),
        CFEqual=(c_bool, c_void_p, c_void_p),
        CFStringCreateWithCString=(c_void_p, c_void_p, c_char_p, c_uint32),
        CFArrayCreate=(c_void_p, c_void_p, POINTER(c_void_p), c_long, c_void_p),
        CFArrayGetCount=(c_long, c_void_p),
        CFArrayGetValueAtIndex=(c_void_p, c_void_p, c_long),
        CFDictionaryCreate=(c_void_p, c_void_p, c_void_p, c_void_p, c_long, c_void_p, c_void_p),
        CFDictionaryGetValue=(c_void_p, c_void_p, c_void_p),
        CFNumberGetValue=(c_bool, c_void_p, c_int, c_void_p),
        CFBooleanGetValue=(c_bool, c_void_p),
        CFPreferencesGetAppBooleanValue=(c_bool, c_void_p, c_void_p, c_void_p),
    )
    cg = load(
        FRAMEWORKS.format("CoreGraphics"),
        CGWindowListCreateDescriptionFromArray=(c_void_p, c_void_p),
        CGRectMakeWithDictionaryRepresentation=(c_bool, c_void_p, POINTER(Rect)),
        CGMainDisplayID=(c_uint32,),
        CGDisplayBounds=(Rect, c_uint32),
        CGDisplayCopyDisplayMode=(c_void_p, c_uint32),
        CGDisplayModeGetPixelWidth=(c_long, c_void_p),
        CGBeginDisplayConfiguration=(c_int, POINTER(c_void_p)),
        CGConfigureDisplayOrigin=(c_int, c_void_p, c_uint32, c_int, c_int),
        CGCompleteDisplayConfiguration=(c_int, c_void_p, c_uint32),
        CGEventSourceSecondsSinceLastEventType=(c_double, c_int, c_uint32),
    )
    ax = load(
        FRAMEWORKS.format("ApplicationServices"),
        AXIsProcessTrustedWithOptions=(c_bool, c_void_p),
        GetFrontProcess=(c_int, c_void_p),
        GetProcessPID=(c_int, c_void_p, POINTER(c_int)),
        AXUIElementCreateApplication=(c_void_p, c_int),
        _AXUIElementGetWindow=(c_int, c_void_p, POINTER(c_uint32)),
        AXUIElementSetMessagingTimeout=(c_int, c_void_p, ctypes.c_float),
        AXUIElementCopyAttributeValue=(c_int, c_void_p, c_void_p, POINTER(c_void_p)),
        AXUIElementSetAttributeValue=(c_int, c_void_p, c_void_p, c_void_p),
        AXUIElementPerformAction=(c_int, c_void_p, c_void_p),
        AXValueCreate=(c_void_p, c_int, c_void_p),
    )
    objc = load(
        "/usr/lib/libobjc.dylib",
        objc_getClass=(c_void_p, c_char_p),
        sel_registerName=(c_void_p, c_char_p),
        dispatch_get_global_queue=(c_void_p, c_long, c_long),
    )
    ctypes.CDLL(FRAMEWORKS.format("AppKit"))  # For NSRunningApplication.
    TRUE, FALSE = (c_void_p.in_dll(cf, name) for name in ("kCFBooleanTrue", "kCFBooleanFalse"))
    PROBLEM = None
except (OSError, AttributeError, ValueError) as error:  # Not a Mac, or not one we know.
    PROBLEM = error


def text(string):
    """Make a macOS string. We need only a few, so keep them all."""
    if string not in text.made:
        text.made[string] = cf.CFStringCreateWithCString(None, string.encode(), UTF8)
    return text.made[string]


text.made = {}


def send(target, message, *values, types=(), result=c_void_p):
    """Call an Objective-C method."""
    call = ctypes.CFUNCTYPE(result, c_void_p, c_void_p, *types)(("objc_msgSend", objc))
    return call(target, objc.sel_registerName(message.encode()), *values)


def new(name):
    kind = objc.objc_getClass(name.encode())
    if not kind:
        raise MacError(f"this macOS has no {name}")
    return send(send(kind, "alloc"), "init")


def window_info(number):
    """Return a window's process, whether it's on a desktop that shows now, and its frame."""
    if PROBLEM:
        raise MacError(str(PROBLEM))
    numbers = cf.CFArrayCreate(None, (c_void_p * 1)(number), 1, None)
    found = cg.CGWindowListCreateDescriptionFromArray(numbers)
    cf.CFRelease(numbers)
    try:
        if not found or not cf.CFArrayGetCount(found):
            raise MacError("the window is gone")
        window = cf.CFArrayGetValueAtIndex(found, 0)
        pid, frame = c_int(), Rect()
        cf.CFNumberGetValue(cf.CFDictionaryGetValue(window, text("kCGWindowOwnerPID")), 9, byref(pid))
        cg.CGRectMakeWithDictionaryRepresentation(
            cf.CFDictionaryGetValue(window, text("kCGWindowBounds")), byref(frame)
        )
        on = cf.CFDictionaryGetValue(window, text("kCGWindowIsOnscreen"))
        return pid.value, bool(on) and cf.CFBooleanGetValue(on), frame
    finally:
        if found:
            cf.CFRelease(found)


def ask_for_control():
    """Raise MacError unless we may move windows. The first time, macOS shows how to allow it."""
    if PROBLEM:
        raise MacError(str(PROBLEM))
    prompt = c_void_p.in_dll(ax, "kAXTrustedCheckOptionPrompt")
    options = cf.CFDictionaryCreate(None, byref(prompt), byref(TRUE), 1, None, None)
    trusted = ax.AXIsProcessTrustedWithOptions(options)
    cf.CFRelease(options)
    if not trusted:
        raise MacError(
            "your terminal app isn't on in System Settings > Privacy & Security > Accessibility"
        )


class InvisibleDisplay:
    """A second display that nobody sees. A window on it always counts as visible.

    It's gone when this object is closed, or when zoomrec ends for any reason. macOS then moves
    its windows back to the real display.
    """

    WIDTH, HEIGHT = 1920, 1080

    def __init__(self):
        # Without this setting, which is on unless changed, full screen covers every display.
        if cf.CFPreferencesGetAppBooleanValue(text("spans-displays"), text("com.apple.spaces"), None):
            raise MacError('"Displays have separate Spaces" is off in System Settings > Desktop & Dock')
        about = new("CGVirtualDisplayDescriptor")
        send(about, "setName:", text("zoomrec"), types=[c_void_p])
        send(about, "setSizeInMillimeters:", Pair(530, 300), types=[Pair])
        send(about, "setQueue:", objc.dispatch_get_global_queue(0, 0), types=[c_void_p])
        for name, value in {
            "VendorID": 0x7A72, "ProductID": 1, "SerialNum": 1,
            "MaxPixelsWide": self.WIDTH * 2, "MaxPixelsHigh": self.HEIGHT * 2,
        }.items():
            send(about, f"set{name}:", value, types=[c_uint32])
        self.display = send(
            send(objc.objc_getClass(b"CGVirtualDisplay"), "alloc"), "initWithDescriptor:", about,
            types=[c_void_p],
        )
        send(about, "release")
        if not self.display:
            raise MacError("macOS didn't create the invisible display")
        mode = send(
            send(objc.objc_getClass(b"CGVirtualDisplayMode"), "alloc"),
            "initWithWidth:height:refreshRate:", self.WIDTH, self.HEIGHT, 60.0,
            types=[c_uint32, c_uint32, c_double],
        )
        modes = send(objc.objc_getClass(b"NSArray"), "arrayWithObject:", mode, types=[c_void_p])
        settings = new("CGVirtualDisplaySettings")
        send(settings, "setHiDPI:", 1, types=[c_uint32])  # As sharp as the Mac's own screen.
        send(settings, "setModes:", modes, types=[c_void_p])
        works = send(self.display, "applySettings:", settings, types=[c_void_p], result=c_bool)
        send(settings, "release")
        self.id = send(self.display, "displayID", result=c_uint32)
        if not works or not self.id:
            self.close()
            raise MacError("macOS didn't turn on the invisible display")

    def tuck_away(self):
        """Let it touch the real display only at a corner, so the mouse doesn't wander onto it."""
        main, _ = main_display()
        change = c_void_p()
        if cg.CGBeginDisplayConfiguration(byref(change)) == 0:
            cg.CGConfigureDisplayOrigin(change, self.id, int(main.width), int(main.height))
            cg.CGCompleteDisplayConfiguration(change, SELF_ONLY)

    def bounds(self):
        return cg.CGDisplayBounds(self.id)

    def holds(self, frame):
        mine = self.bounds()
        return mine.x <= frame.x < mine.x + mine.width and mine.y <= frame.y < mine.y + mine.height

    def close(self):
        if self.display:
            send(self.display, "release")
            self.display = None


def front_app():
    """Return the process of the app that you're using now, or 0 if macOS doesn't say.

    These functions are old, but the newer ways give an error for some apps, or an old answer.
    """
    process, pid = (c_uint32 * 2)(), c_int()
    ax.GetFrontProcess(process)
    ax.GetProcessPID(process, byref(pid))
    return pid.value


def main_display():
    """Return its frame, and how many pixels there are to a point."""
    screen = cg.CGMainDisplayID()
    frame, mode = cg.CGDisplayBounds(screen), cg.CGDisplayCopyDisplayMode(screen)
    pixels = cg.CGDisplayModeGetPixelWidth(mode)
    cf.CFRelease(mode)
    return frame, pixels / frame.width


def finder():
    found = send(
        objc.objc_getClass(b"NSRunningApplication"), "runningApplicationsWithBundleIdentifier:",
        text("com.apple.finder"), types=[c_void_p],
    )
    return send(send(found, "firstObject"), "processIdentifier", result=c_int)


def focus(pid):
    """Give an app the keyboard."""
    if pid:
        app = ax.AXUIElementCreateApplication(pid)
        ax.AXUIElementSetAttributeValue(app, text("AXFrontmost"), TRUE)
        cf.CFRelease(app)


def just_clicked():
    """Did you just click, or let go of a key like Cmd, as in Cmd+Tab?"""
    return min(cg.CGEventSourceSecondsSinceLastEventType(0, kind) for kind in (MOUSE_UP, MODIFIER)) < 1.5


class Window:
    """One window of another app. It works from any desktop, also if the window is on another one."""

    def __init__(self, number):
        self.number = number
        self.element = None
        self.app = ax.AXUIElementCreateApplication(window_info(number)[0])
        ax.AXUIElementSetMessagingTimeout(self.app, 2)  # Don't hang if the app does.

    def get(self, element, name):
        """Read an attribute. The caller owns the result."""
        value = c_void_p()
        return value.value if ax.AXUIElementCopyAttributeValue(element, text(name), byref(value)) == 0 else None

    def flag(self, element, name):
        value = self.get(element, name)
        if not value:
            return False
        answer = cf.CFBooleanGetValue(value)
        cf.CFRelease(value)
        return answer

    def number_of(self, element):
        number = c_uint32()
        ax._AXUIElementGetWindow(element, byref(number))
        return number.value

    def items(self, element, name):
        """Read a list. The caller owns the items."""
        found = self.get(element, name)
        if not found:
            return []
        count = cf.CFArrayGetCount(found)
        items = [cf.CFRetain(cf.CFArrayGetValueAtIndex(found, index)) for index in range(count)]
        cf.CFRelease(found)
        return items

    def siblings(self):
        """Return the app's windows that it lists now. The caller owns them."""
        found = [self.get(self.app, name) for name in ("AXMainWindow", "AXFocusedWindow")]
        return [element for element in found if element] + self.items(self.app, "AXWindows")

    def find(self):
        """Find the window in the app, and remember it.

        While Zoom is on another desktop, macOS shows us only its main window, and that can be
        Zoom's home window instead of the meeting. So call this while the window can be seen.
        """
        if self.element:
            return self.element
        for element in self.siblings():
            if not self.element and self.number_of(element) == self.number:
                self.element = element
            else:
                cf.CFRelease(element)
        if not self.element:
            raise MacError("couldn't reach the window")
        return self.element

    def bring_to_front(self):
        ax.AXUIElementPerformAction(self.find(), text("AXRaise"))
        focus(window_info(self.number)[0])

    def is_minimized(self):
        return self.flag(self.find(), "AXMinimized")

    def is_full_screen(self):
        return self.flag(self.find(), "AXFullScreen")

    def set(self, name, value, element=None):
        if ax.AXUIElementSetAttributeValue(element or self.find(), text(name), value) != 0:
            raise MacError(f"couldn't change the window's {name[2:].lower()}")

    def press_menu(self, element, wanted):
        """Choose a menu item by its internal name, which is the same in every language."""
        for item in self.items(element, "AXChildren"):
            name = self.get(item, "AXIdentifier")
            if name and cf.CFEqual(name, text(wanted)):
                ax.AXUIElementPerformAction(item, text("AXPress"))
            else:
                self.press_menu(item, wanted)
            for thing in filter(None, (name, item)):
                cf.CFRelease(thing)

    def leave_minimal_view(self, wait=2):
        """Zoom's yellow button hides the meeting, and shows a small box instead. Undo that.

        Only then macOS says that the window we got hold of is gone (-25202), though it exists.
        """
        if not self.element or ax.AXUIElementCopyAttributeValue(
            self.element, text("AXMinimized"), byref(c_void_p())
        ) != -25202:
            return False
        cf.CFRelease(self.element)
        self.element = None
        bar = self.get(self.app, "AXMenuBar")
        if bar:
            self.press_menu(bar, "onSwitchMinimalVideo:")
            cf.CFRelease(bar)
        deadline = time.monotonic() + wait
        while not self.element:
            with contextlib.suppress(MacError):
                self.find()
            if time.monotonic() > deadline:
                raise MacError("couldn't leave Zoom's minimal view")
            time.sleep(0.05)
        return True

    def leave_full_screen(self, wait=2):
        self.set("AXFullScreen", FALSE)
        deadline = time.monotonic() + wait
        while self.is_full_screen() and time.monotonic() < deadline:
            time.sleep(0.1)
        time.sleep(0.3)  # The animation.

    def move(self, x, y, width, height, element=None):
        # Position first, so that the size isn't limited by the old display. Then again, because
        # the new size can push the window from its place.
        for name, kind, pair in (
            ("AXPosition", POINT, Pair(x, y)),
            ("AXSize", SIZE, Pair(width, height)),
            ("AXPosition", POINT, Pair(x, y)),
        ):
            value = ax.AXValueCreate(kind, byref(pair))
            try:
                self.set(name, value, element)
            finally:
                cf.CFRelease(value)

    def move_siblings(self, display, x, y):
        """Bring the app's other windows back too, such as a question that popped up over there."""
        for element in self.siblings():
            with contextlib.suppress(MacError):
                frame = window_info(self.number_of(element))[2]
                if display.holds(frame):
                    self.move(x, y, frame.width, frame.height, element)
            cf.CFRelease(element)

    def close(self):
        for thing in (self.element, self.app):
            if thing:
                cf.CFRelease(thing)
        self.element = self.app = None
