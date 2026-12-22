"""Признаки русскоязычной веб-версии Телемоста."""
import re
import time
from urllib.parse import urlsplit

from .connection import manual_script, timeout

JOIN = '[data-testid="enter-conference-button"]:visible'
LEAVE = '[data-testid="end-call-alt-button"], [data-testid="end-call-button"]'


def leave_button(page):
    return page.locator(LEAVE).or_(page.get_by_role(
        "button", name=re.compile(r"^(Покинуть (встречу|конференцию)|Выйти из встречи|Завершить звонок)$", re.I)
    )).filter(visible=True).first


def prepare(page, url, limit, blocked):
    parts = urlsplit(url)
    page.goto(url, wait_until="domcontentloaded", timeout=timeout(limit, 40))
    public = parts.path.startswith("/j/")
    join = page.locator(JOIN).or_(page.get_by_role("button", name="Подключиться", exact=True)).first
    proceed = page.get_by_text("Продолжить в браузере", exact=True).first
    deadline = time.monotonic() + (8 if public else 40)
    while not join.is_visible():
        if reason := blocked(page):
            return reason
        if proceed.is_visible():
            proceed.click(timeout=timeout(limit, 2))
            if public:
                public = False
                deadline = time.monotonic() + 40
        if time.monotonic() >= deadline:
            if public:
                private = parts._replace(path=parts.path.replace("/j/", "/private-join/", 1))
                page.goto(private.geturl(), wait_until="domcontentloaded", timeout=timeout(limit, 40))
                public = False
                deadline = time.monotonic() + 40
                continue
            raise RuntimeError("Экран подготовки не найден. Проверьте авторизацию профиля.")
        page.wait_for_timeout(timeout(limit, 0.1))
    if reason := blocked(page):
        return reason
    controls = []
    for device, ru in (("mic", "микрофон"), ("camera", "камеру")):
        def control(action, verb):
            return page.locator(f'[data-testid="turn-{action}-{device}-button"]').or_(
                page.get_by_role("button", name=re.compile(rf"^{verb} {ru}(?:$|\s*\()", re.I))
            ).filter(visible=True)

        enabled = control("off", "Выключить")
        disabled = control("on", "Включить")
        if enabled.count() == 1 and not disabled.count():
            enabled.click(timeout=timeout(limit, 2))
        try:
            disabled.wait_for(state="visible", timeout=timeout(limit, 2.5))
        except Exception as exc:
            raise RuntimeError(f"Не удалось подтвердить, что {ru} выключили.") from exc
        controls.append((enabled, disabled))
    for enabled, disabled in controls:
        if enabled.count() or disabled.count() != 1:
            raise RuntimeError("Перед входом изменилось состояние камеры или микрофона.")
    return join


SYSTEM = '[role="dialog"], [role="alertdialog"], [role="alert"], [role="status"], h1, h2'
NON_SYSTEM = '[role="log"], [data-testid*="chat"], [data-testid*="caption"], [class*="TextName_"]'


def system_message(page, labels):
    return page.get_by_text(re.compile(rf"^(?:{labels})[.!…]*$", re.I)).and_(
        page.locator(f":is({SYSTEM}), :is({SYSTEM}) *")
    ).and_(page.locator(f":not(:is({NON_SYSTEM}), :is({NON_SYSTEM}) *)")).filter(visible=True).count() > 0


def ended(page):
    return system_message(page, "Организатор завершил встречу(?: для всех)?|Встреча завершена|"
                          "Оцените качество связи|Вас исключили из (?:встречи|конференции)")


def disconnected(page):
    return system_message(page, "Соединение потеряно|Связь прервана|Соединение с (?:встречей|конференцией) потеряно")


def denied(page):
    return system_message(page, "Организатор отклонил (?:ваш )?запрос(?: на подключение)?|"
                          "Вам отказано в подключении|Ваш запрос отклон[её]н")


denied_in_room = denied


def blocker(page):
    if ended(page):
        return "meeting_ended"
    if denied(page):
        return "admission_denied"
    return None


MANUAL = manual_script(
    r"Покинуть (?:встречу|конференцию)|Выйти из встречи|Завершить звонок",
    exact_selector=LEAVE,
)


def admit(page, url, rec, journal, args, limit):
    join = prepare(page, url, limit, blocker)
    if isinstance(join, str):
        return join
    journal.event("prepared")
    rec.check()
    if reason := blocker(page):
        return reason
    journal.phase = "admission"
    join.click(timeout=timeout(limit, 10))
    journal.event("join_requested")
    deadline = min(limit, time.monotonic() + args.admission_timeout)
    waiting = False
    leave = leave_button(page)
    while True:
        rec.check()
        if reason := blocker(page):
            return reason
        if time.monotonic() >= deadline:
            return "admission_timeout"
        in_lobby = page.get_by_text(re.compile(
            r"^(?:Вы в комнате ожидания|Организатор видит ваш\s+запрос|Ожидайте допуска|Запрос отправлен)", re.I
        )).filter(visible=True).first.is_visible()
        if in_lobby and not waiting:
            journal.event("waiting_admission")
            waiting = True
        if not in_lobby and leave.is_visible():
            state = page.evaluate(SNAPSHOT)
            if state["others"] is not None or state["speakers"] is not None:
                if time.monotonic() < deadline:
                    return None
                return blocker(page) or "admission_timeout"
        if (remaining := deadline - time.monotonic()) > 0:
            page.wait_for_timeout(min(100, remaining * 1000))


# У текущей и предыдущей сеток активный класс выставляется на самой плитке.
# Скрытая до наведения подпись всё ещё содержит отображаемое имя в title.
SNAPSHOT = r"""() => {
    const visible = el => el.checkVisibility({opacityProperty: true, visibilityProperty: true}) &&
        el.getClientRects().length > 0;
    const active = '[class*="rootStroke_"], [class*="Participant_dominant_"]';
    const structural = 'div:has(> [class*="avatarWithNameBlock_"]), ' +
        'div:has(> [class*="Participant__inner_"])';
    const roots = [...document.querySelectorAll(active + ', ' + structural)].filter(visible);
    const tiles = new Set(roots.filter(tile => tile.matches(active))
        .map(tile => tile.closest(structural) || tile));
    const observations = new Map();
    for (const tile of tiles) {
        const labels = [...tile.querySelectorAll('[class*="TextName_"]')]
            .filter(label => label.closest(structural) === (tile.matches(structural) ? tile : null));
        const owned = labels.filter(label => {
            for (let node = label.parentElement; node !== tile; node = node.parentElement) {
                if (tiles.has(node)) return false;
            }
            return true;
        });
        // Два вложенных признака одной плитки могут указывать на один элемент подписи.
        const label = owned.length === 1 ? owned[0] :
            owned.length === 0 && labels.length === 1 ? labels[0] : null;
        observations.set(label || tile, label?.title.trim() || null);
    }
    const counts = new Set();
    for (const el of document.querySelectorAll('[data-testid="participants-button"] [class*="badge_"]')) {
        if (!visible(el)) continue;
        const digits = el.textContent.trim();
        if (/^\d+$/.test(digits)) counts.add(Number(digits));
    }
    const total = counts.size === 1 ? [...counts][0] : null;
    return {others: total > 0 ? total - 1 : null, speakers: roots.length ? [...observations.values()].sort() : null};
}"""


class Presence:
    def __init__(self, entered, first_timeout, grace, *, leave_on_unknown=False):
        self.entered = entered
        self.first_timeout = first_timeout
        self.grace = grace
        self.leave_on_unknown = leave_on_unknown
        self.seen = False
        self.alone_since = None

    def observe(self, others, now):
        if others is not None and others > 0:
            self.seen = True
        if self.seen and (others == 0 or (others is None and self.leave_on_unknown)):
            if self.alone_since is None:
                self.alone_since = now
            if now - self.alone_since >= self.grace:
                return "participants_left"
        else:
            self.alone_since = None
        if not self.seen and now - self.entered >= self.first_timeout:
            if others is None:
                return "participants_unknown"
            return "participants_timeout"
        return None


def room_snapshot(page):
    return page.evaluate(SNAPSHOT)


def room_visible(page, state):
    return leave_button(page).is_visible() and (
        state["others"] is not None or state["speakers"] is not None
    )
