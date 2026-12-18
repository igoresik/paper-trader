"""Error reports, only when the setting is on (it is off until you switch it on). A report carries the error's type,
the places in the code it passed through, and the app, Windows and Python versions. Never a message, a name, a
symbol, a price or a trade. The window's own errors are the one exception: their short message goes along."""

import json
import logging
import platform
import re
import sys
import threading
import urllib.request
import uuid

from . import __version__, settings

log = logging.getLogger("papertrader")
KEY = "phc_nrqpkXhS2aJ8Np3tdPWftSKNit7DdRez4RRUcsB4vVMb"  # public by design: it can only send events
URL = "https://eu.i.posthog.com/capture/"
MAX_PER_START = 20

_run = uuid.uuid4().hex  # a new random id each start, so reports from one install can't be linked up
_seen = set()
_lock = threading.Lock()
_installed = False


def _place(path):
    """The part of a file path inside the app or a library, never the folder it is installed in."""
    parts = re.split(r"[\\/]", path)
    for marker in ("papertrader", "site-packages"):
        if marker in parts:
            return "/".join(parts[len(parts) - 1 - parts[::-1].index(marker):])
    return parts[-1]


def _frames(error):
    out, tb = [], error.__traceback__
    while tb is not None:
        place = _place(tb.tb_frame.f_code.co_filename)
        out.append({"filename": place, "function": tb.tb_frame.f_code.co_name, "lineno": tb.tb_lineno,
                    "in_app": place.startswith("papertrader/"), "platform": "python"})
        tb = tb.tb_next
    return out


def _send(properties):
    event = {"api_key": KEY, "event": "$exception", "distinct_id": _run, "properties": {
        "$process_person_profile": False, "$lib": "papertrader", "$lib_version": __version__, "app": "paper-trader",
        "app_version": __version__, "os": f"{platform.system()} {platform.release()}",
        "python": platform.python_version(), **properties}}
    request = urllib.request.Request(URL, json.dumps(event).encode(), {"Content-Type": "application/json"})
    try:
        urllib.request.urlopen(request, timeout=5).close()
    except Exception as error:  # offline or blocked: a report is never worth a second error
        log.info("error report not sent: %s", error)


def _allowed(fingerprint):
    """Switched on, not sent already this start, and under the cap."""
    try:
        if not settings.get()["send_error_reports"]:
            return False
    except Exception:  # the settings themselves may be what broke
        return False
    with _lock:
        if fingerprint in _seen or len(_seen) >= MAX_PER_START:
            return False
        _seen.add(fingerprint)
    return True


def report(error, handled=True):
    frames = _frames(error)
    last = next((f for f in reversed(frames) if f["in_app"]), frames[-1] if frames else {})
    if not _allowed((type(error).__name__, last.get("filename"), last.get("lineno"))):
        return
    exception = {"type": type(error).__name__, "value": "", "mechanism": {"handled": handled, "synthetic": False},
                 "stacktrace": {"type": "raw", "frames": frames}}
    threading.Thread(target=_send, args=({"$exception_list": [exception]},), daemon=True).start()


def report_window(name, message, source, line, column):
    """An error caught in the window itself (the UI sends it here). Its short message is kept: they are how the
    window's bugs are told apart, and they come from the page's own code."""
    place = _place(source or "")
    if not _allowed(("window", name, place, line)):
        return
    exception = {"type": name, "value": message, "mechanism": {"handled": False, "synthetic": False},
                 "stacktrace": {"type": "raw", "frames": [{"filename": place, "function": "?", "lineno": line,
                                                            "colno": column, "in_app": True, "platform": "web:javascript"}]}}
    threading.Thread(target=_send, args=({"$exception_list": [exception]},), daemon=True).start()


class _Handler(logging.Handler):
    def emit(self, record):
        if record.levelno >= logging.ERROR and record.exc_info and record.exc_info[1] is not None:
            try:
                report(record.exc_info[1])
            except Exception:
                pass


def install():
    """Watch the app's own errors, the web server's and the background tasks'. Safe to call more than once."""
    global _installed
    if _installed:
        return
    _installed = True
    handler = _Handler()
    for name in ("papertrader", "uvicorn.error", "asyncio"):
        logging.getLogger(name).addHandler(handler)
    previous, previous_thread = sys.excepthook, threading.excepthook

    def crashed(kind, error, tb):
        report(error, handled=False)
        previous(kind, error, tb)

    def thread_crashed(args):
        if args.exc_value is not None:
            report(args.exc_value, handled=False)
        previous_thread(args)

    sys.excepthook, threading.excepthook = crashed, thread_crashed
