"""Жизненный цикл цели браузера и ограничения на повторный допуск."""
from contextlib import suppress
import time

from playwright.sync_api import Error as BrowserError


MAX_ATTEMPTS = 2
RECOVERY_SECONDS = 90
CONFIRM_SECONDS = 2


class BudgetExpired(Exception):
    pass


def timeout(deadline, seconds):
    remaining = min(seconds, deadline - time.monotonic())
    if remaining <= 0:
        raise BudgetExpired
    return max(1, int(remaining * 1000))


class Target:
    def __init__(self, context, page, manual):
        self.context = context
        self.page = page
        self.manual = manual
        self.browser = context.browser
        self.context_closed = self.disconnected = self.crashed = self.closed = False
        self.leave_requested = False
        page.on("crash", lambda _: setattr(self, "crashed", True))
        page.on("close", lambda _: setattr(self, "closed", True))
        context.on("close", lambda _: setattr(self, "context_closed", True))
        if self.browser is not None:
            self.browser.on("disconnected", lambda _: setattr(self, "disconnected", True))
        page.expose_binding("__mkLeave", self._leave)
        page.add_init_script(manual)

    def _leave(self, source):
        if source["frame"] == self.page.main_frame:
            self.leave_requested = True

    def broken_browser(self):
        return self.disconnected or (
            self.browser is not None and not self.browser.is_connected())

    def broken_context(self):
        return self.context_closed or self.broken_browser()

    def loss(self):
        if self.broken_browser():
            return "browser_unavailable"
        if self.context_closed:
            return "context_closed"
        if self.crashed:
            return "target_crashed"
        if self.closed or self.page.is_closed():
            return "target_closed_unknown"
        return None

    def close(self):
        if self.page.is_closed() or self.broken_context():
            return
        with suppress(BrowserError):
            self.page.close()
        if not self.page.is_closed() and not self.broken_context():
            # Нельзя открывать вторую комнату, пока прежняя цель остаётся живой.
            self.context.close()


def manual_script(button_names, *, exact_selector=None):
    return f"""(() => {{
        if (window !== window.top) return;
        const names = /^(?:{button_names})(?:\\s*\\([^)]*\\))?$/i;
        document.addEventListener('click', event => {{
            if (!event.isTrusted) return;
            const button = event.target.closest('button, [role=button]');
            if (!button) return;
            const name = button.getAttribute('aria-label') || button.textContent;
            if (button.matches({(exact_selector or ":not(*)")!r}) || names.test(name.trim()))
                void window.__mkLeave().catch(() => {{}});
        }}, true);
    }})();"""


def safe_exception(exc):
    names = {"AudioError", "BrowserError", "BudgetExpired", "Error", "TimeoutError",
             "TargetClosedError", "OSError", "PermissionError", "FileNotFoundError",
             "RuntimeError", "ValueError"}
    name = type(exc).__name__
    return name if name in names else "Exception"
