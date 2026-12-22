"""Локальный участник Google Meet."""
import argparse
import json
from dataclasses import dataclass, field
import os
import re
import socket
import subprocess
import sys
import time
from urllib.parse import urlsplit

from . import __main__ as cli
from .connection import manual_script, timeout
from .transcribe import Reply, check_output, markdown, save_markdown

PROFILE = "chrome-google-meet"
JOIN = (r"Join now|Join|Ask to join|Присоединиться|Подключиться|Попросить присоединиться|"
        r"Запросить (?:доступ|разрешение на подключение|участие)")
LEAVE = r"Leave call|Leave meeting|Покинуть (?:вызов|звонок|встречу|видеовстречу)|Выйти из (?:вызова|звонка|встречи)"
PREVIEW = r"Ready to join\?|Готовы присоединиться\?|Готовы подключиться\?"
WAITING = (
    r"Asking to be let in|You['’]re in the waiting room|"
    r"You['’]ll join the call when someone lets you in|Please wait until a meeting host brings you into the call|"
    r"Waiting for the host to let you in|"
    r"Вы в (?:комнате ожидания|зале ожидания)|Ожидание допуска|Запрос на подключение отправлен|"
    r"Ожидайте, пока организатор разрешит вам подключиться|"
    r"Вы присоединитесь к (?:встрече|звонку), когда кто-нибудь вас впустит"
)
DENIED = (
    r"Your request to join was denied|.+ denied your request(?: to join(?: (?:the|this) (?:call|meeting))?)?|You (?:were denied|"
    r"weren['’]t allowed to join(?: (?:the|this) call)?|can['’]t join this (?:video )?call)|"
    r"Ваш запрос на подключение отклон[её]н|Организатор отклонил ваш запрос на подключение|"
    r"Вам отказано в подключении|Не удалось присоединиться к видеовстрече|"
    r"Вам запрещено участвовать в этой видеовстрече"
)
EXPIRED = r"No one responded to your request to join(?: the call)?|Никто не ответил на ваш запрос на подключение"
ENDED = (
    r"(?:This )?Meeting (?:has )?ended|Call ended|You (?:left the meeting|were removed from the (?:meeting|call))|"
    r"(?:Организатор завершил встречу|Встреча завершена|Видеовстреча завершена|Вас исключили из (?:встречи|видеовстречи))"
)
AUTH = r"Sign in to join(?: this (?:call|meeting))?|Войдите в аккаунт(?:, чтобы (?:присоединиться|подключиться))?"
AUTH_ERROR = "Требуется вход в Google. Повторите python -m meetkeeper.google_meet --setup."
DIALOG = 'dialog[open], [role="dialog"], [role="alertdialog"], [aria-modal="true"]'
CONVERSATION = ('[jsname="tgaKEf"], [jsname="DS9Ooe"], [role="log"], '
                '[aria-label="In-call messages" i], [aria-label="Сообщения в чате" i]')
CONSENT = (r"Your call audio and video will be shared with .+|"
           r"(?:Аудио|Звук) и видео (?:этого|вашего) (?:вызова|звонка) будут переданы .+")
MANUAL_HINT = "Google Meet требует ручного действия перед входом. Проверьте диалог в отдельном профиле."


def link(value):
    if re.fullmatch(r"https://meet\.google\.com/[a-z]{3}-[a-z]{4}-[a-z]{3}/?(?:[?#][^\s]*)?", value):
        return value
    raise argparse.ArgumentTypeError("Нужна HTTPS-ссылка Google Meet с кодом вида abc-defg-hij.")


def setup(profile, chrome):
    lock = profile / "SingletonLock"
    if lock.is_symlink():
        host, _, pid = os.readlink(lock).rpartition("-")
        if host == socket.gethostname() and pid.isdecimal():
            try:
                os.kill(int(pid), 0)
            except ProcessLookupError:
                pass
            except PermissionError:
                raise RuntimeError("Профиль Chrome занят. Закройте окно профиля бота.") from None
            else:
                raise RuntimeError("Профиль Chrome занят. Закройте окно профиля бота.")
    print("Войдите в аккаунт бота и проверьте его имя. Затем закройте окно Chrome.", flush=True)
    with subprocess.Popen(
        [chrome, f"--user-data-dir={profile}", "--new-window", "--no-first-run",
         "--disable-background-mode", "https://accounts.google.com/"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    ) as browser:
        try:
            if browser.wait():
                raise RuntimeError("Не удалось открыть профиль Chrome. Проверьте графический сеанс и профиль.")
        except KeyboardInterrupt:
            browser.terminate()
            raise
    input("Если вход выполнен, нажмите Enter в терминале. ")


VISIBLE = """el => {
    if (!el.checkVisibility({opacityProperty: true, visibilityProperty: true}) ||
            el.closest('[aria-hidden="true"], [inert]')) return false;
    const rect = el.getBoundingClientRect();
    let left = Math.max(0, rect.left), right = Math.min(innerWidth, rect.right);
    let top = Math.max(0, rect.top), bottom = Math.min(innerHeight, rect.bottom);
    for (let ancestor = el.parentElement; ancestor && right > left && bottom > top;
            ancestor = ancestor.parentElement) {
        const style = getComputedStyle(ancestor);
        const clipsX = style.overflowX !== 'visible', clipsY = style.overflowY !== 'visible';
        if (!clipsX && !clipsY) continue;
        const bounds = ancestor.getBoundingClientRect();
        if (clipsX) {
            left = Math.max(left, bounds.left + ancestor.clientLeft);
            right = Math.min(right, bounds.left + ancestor.clientLeft + ancestor.clientWidth);
        }
        if (clipsY) {
            top = Math.max(top, bounds.top + ancestor.clientTop);
            bottom = Math.min(bottom, bounds.top + ancestor.clientTop + ancestor.clientHeight);
        }
    }
    return right > left && bottom > top;
}"""

def visible(locator):
    indexes = locator.evaluate_all(f"els => els.flatMap((el, i) => ({VISIBLE})(el) ? [i] : [])")
    return [locator.nth(i) for i in indexes]


def buttons(page, labels, suffix=""):
    return visible(page.get_by_role("button", name=re.compile(rf"^(?:{labels}){suffix}$", re.I)))


def leave_button(page):
    matches = buttons(page, LEAVE, r"(?:\s*\([^)]*\))?")
    return matches[0] if len(matches) == 1 else None


CC_REGION = """el => {
    if (!el.matches('[role="region"]')) return false;
    const references = (el.getAttribute('aria-labelledby') || '').trim().split(/\\s+/)
        .map(id => document.getElementById(id)).filter(Boolean);
    const name = references.length
        ? references.map(node => node.getAttribute('aria-label') || node.textContent).join(' ')
        : el.getAttribute('aria-label') || el.title;
    return /^(?:Субтитры|Автоматические субтитры|Captions|Closed captions|Live captions)$/i
        .test(name?.trim().replace(/\\s+/g, ' '));
}"""


def message(page, labels, *, within=None):
    pattern = re.compile(rf"^(?:{labels})[.!…]*$", re.I)
    matches = page.get_by_text(pattern).or_(page.get_by_label(pattern))
    matches = matches.and_(page.locator(f":not(:is({CONVERSATION}), :is({CONVERSATION}) *)"))
    if within:
        matches = matches.and_(page.locator(f":is({within}), :is({within}) *"))
        return matches.evaluate_all(f"""els => els.some(el => ({VISIBLE})(el) &&
            ![...document.querySelectorAll('[role="region"]')]
                .some(region => region.contains(el) && ({CC_REGION})(region)))""")
    return bool(visible(matches))


def ended(page):
    system = f'{DIALOG}, [role="alert"], [role="status"]'
    if message(page, ENDED, within=system):
        return True
    headings = 'h1, h2, [role="heading"]'
    return (message(page, ENDED, within=headings) and leave_button(page) is None
            and not page.evaluate(SNAPSHOT, True))


def blocker(page):
    if message(page, DENIED):
        print("Google Meet отказал во входе. Проверьте, приглашён ли аккаунт бота напрямую.", file=sys.stderr)
        return "admission_denied"
    if message(page, EXPIRED):
        return "admission_timeout"
    if ended(page):
        return "meeting_ended"
    if (urlsplit(page.url).hostname == "accounts.google.com" or message(page, AUTH)
            or visible(page.locator('input[autocomplete="name"]'))):
        raise RuntimeError(AUTH_ERROR)
    if visible(page.locator(DIALOG)) or message(page, CONSENT):
        print(MANUAL_HINT, file=sys.stderr)
        return "admission_needs_manual"
    return None


def devices(page, switched, limit):
    unconfirmed = None
    for en, ru in (("microphone", "микрофон"), ("camera", "камеру")):
        enabled = buttons(page, rf"Turn off {en}|Выключить {ru}", r"(?:\s*\([^)]*\))?")
        disabled = buttons(page, rf"Turn on {en}|Включить {ru}", r"(?:\s*\([^)]*\))?")
        if en not in switched and len(enabled) == 1 and not disabled:
            enabled[0].click(timeout=timeout(limit, 1.5))
            switched.add(en)
        if enabled or len(disabled) != 1:
            unconfirmed = unconfirmed or ru
    return unconfirmed


# Кандидаты по Vexa и gMeetTranscriptCapture. Счётчик читается только с кнопки
# состава. WeakMap сохраняет идентификатор блока CC при правке текста.
SNAPSHOT = """roomOnly => {
    const visible = """ + VISIBLE + """;
    const tileSelector = '[data-participant-id], [data-self-name]';
    const active = '.Oaajhc, .HX2H7, .wEsLMd, .OgVli';
    const silent = '.gjg47c';
    const grids = [...document.querySelectorAll('[jsname="BOHaEe"], [role="grid"]')].filter(visible);
    const tiles = [...new Set([
        ...grids.flatMap(grid => [...grid.querySelectorAll(tileSelector)]),
        ...document.querySelectorAll('div[jsname="E2KThb"][data-participant-id]'),
    ])]
        .filter(tile => visible(tile) && (tile.dataset.participantId || tile.dataset.selfName) &&
            !tile.closest('[role="dialog"], [role="alertdialog"], [role="listitem"]') &&
            !tile.parentElement.closest(tileSelector));
    if (roomOnly) return Boolean(tiles.length);
    const named = (element, selector) =>
        [...element.querySelectorAll(selector)].find(el => visible(el) && el.textContent.trim());
    const names = new Map();
    const seenTiles = new Set();
    let unknown = false;
    for (const tile of tiles) {
        if (tile.hasAttribute('data-self-name') || [...tile.querySelectorAll('[data-self-name]')]
                .some(el => el.closest('[data-participant-id]') === tile && visible(el))) continue;
        const id = tile.dataset.participantId || tile;
        const indicators = [...tile.querySelectorAll(active + ', ' + silent)]
            .filter(el => el.closest(tileSelector) === tile);
        if (tile.matches(active + ', ' + silent)) indicators.push(tile);
        const speaking = indicators.some(el => el.matches(active) && visible(el));
        const quiet = indicators.some(el => el.matches(silent) && visible(el));
        if (seenTiles.has(id) || speaking === quiet) unknown = true;
        seenTiles.add(id);
        if (speaking) {
            const label = named(tile, 'span.notranslate, .zWGUib');
            names.set(id, label?.textContent.trim() || tile.dataset.selfName?.trim() || null);
        }
    }

    const counts = new Set();
    let ambiguous = false;
    const rosterButton = '[role="button"][jsname="ocqpFe"][aria-labelledby]';
    const rosterLabel = /^(?:Show everyone|People|Participants|Показать всех|Участники)$/i;
    const excluded = '[role="dialog"], [role="alertdialog"], [role="listitem"]';
    for (const button of document.querySelectorAll(rosterButton + ', button[aria-label], [role="button"][aria-label]')) {
        if (!visible(button) || button.closest(excluded)) continue;
        const labelById = button.matches(rosterButton) && button.getAttribute('aria-labelledby')
            .trim().split(/\\s+/).map(id => document.getElementById(id)?.textContent.trim()).join(' ').trim();
        if (rosterLabel.test(labelById)) {
            for (const badge of button.querySelectorAll('div.fs3avc')) {
                if (!visible(badge) || badge.closest(excluded)) continue;
                const text = badge.innerText.trim();
                if (/^[0-9]+$/.test(text)) counts.add(Number(text));
                else ambiguous = true;
            }
            continue;
        }
        const label = button.getAttribute('aria-label');
        if (!/^(?:Show everyone|People|Participants|Показать всех|Участники)(?:$|[ (,:])/i.test(label)) continue;
        const numbers = [...button.querySelectorAll('span, div')]
            .filter(el => visible(el) && !el.closest(excluded) && !el.children.length)
            .map(el => el.textContent.trim()).filter(text => /^[0-9]+$/.test(text));
        if (!button.children.length && /^[0-9]+$/.test(button.textContent.trim())) {
            numbers.push(button.textContent.trim());
        }
        if (!numbers.length) ambiguous = true;
        for (const number of numbers) counts.add(Number(number));
    }
    const total = [...counts][0];
    const others = !ambiguous && counts.size === 1 && Number.isSafeInteger(total) && total > 0
        ? total - 1 : null;

    const speakers = tiles.length && !unknown
        ? [...names.values()].sort((a, b) => a === b ? 0 : a === null ? -1 : b === null ? 1 : a < b ? -1 : 1)
        : null;
    return {others, speakers, tiles: Boolean(tiles.length)};
}"""


CAPTION_SNAPSHOT = """() => {
    const visible = """ + VISIBLE + """;
    const captionRegion = """ + CC_REGION + """;
    const named = (element, selector) =>
        [...element.querySelectorAll(selector)].find(el => visible(el) && el.textContent.trim());
    let captions = null;
    const widget = [...document.querySelectorAll('[jsname="tgaKEf"], [jsname="DS9Ooe"]')].find(visible);
    const regions = [...document.querySelectorAll('[role="region"]')]
        .filter(el => captionRegion(el) && visible(el));
    if (widget || regions.length) {
        const ids = window.__meetkeeperCaptionIds ??= new WeakMap();
        captions = [...document.querySelectorAll('[jsname="YSxPC"], .nMcdL')].flatMap(block => {
            const legacy = block.matches('[jsname="YSxPC"]') && widget?.contains(block) && widget !== block;
            const modern = block.matches('.nMcdL') && regions.includes(block.parentElement.closest('[role="region"]'));
            if ((!legacy && !modern) || !visible(block)) return [];
            const field = selector => [...block.querySelectorAll(selector)].find(el =>
                el.closest('.nMcdL') === block && visible(el) && el.textContent.trim());
            const label = (modern && field('.NWpY1d')) || (legacy && named(block, '[jsname="r4nke"]'));
            const text = (modern && field('.ygicle')) || (legacy && named(block, '[jsname="bVV8Bd"]'));
            if (!ids.has(block)) ids.set(block, crypto.randomUUID());
            return [[ids.get(block), label?.textContent.trim() || null, text?.innerText || ""]];
        });
    }
    return captions;
}"""


MANUAL = manual_script(LEAVE)


def denied_in_room(page):
    return message(page, DENIED, within=f'{DIALOG}, [role="alert"], [role="status"], h1, h2')


def disconnected(page):
    return message(page, r"(?:You lost (?:your )?connection|Disconnected from the (?:meeting|call)|"
                   r"Соединение потеряно|Связь прервана|Соединение с видеовстречей потеряно)",
                   within=f'{DIALOG}, [role="alert"], [role="status"], h1, h2')


def room_snapshot(page):
    return page.evaluate(SNAPSHOT)


def room_visible(page, state):
    return bool(state["tiles"] and leave_button(page))


CC_ON = r"Включить субтитры|Turn on captions"
CC_OFF = r"Отключить субтитры|Выключить субтитры|Turn off captions"
CC_PANEL = r"Субтитры и перевод|Captions and translation"
CC_SETTINGS = r"Настройки субтитров|Caption settings|Captions settings"
CC_LIVE = r"Автоматические субтитры|Live captions"
CC_UNAVAILABLE = "Субтитры недоступны"
CC_SETUP = "Требуется настройка языка субтитров"
CC_SILENT = "Субтитры включены, реплики не получены"
CC_PARTIAL = "Сохранён неполный транскрипт"
CC_MAX_COMMANDS = 2
CC_CONFIRMATION_SECONDS = 2.0


def caption_action(page, labels, *, panel=False):
    suffix = "" if panel else r"(?:\s*\(c\))?"
    pattern = re.compile(rf"^(?:{labels}){suffix}$", re.I)
    role = page.get_by_role("button", name=pattern)
    selector = 'button:not([role]), [role="button"]'
    if not panel:
        role = role.or_(page.get_by_role("menuitem", name=pattern)).or_(
            page.get_by_role("menuitemcheckbox", name=pattern)
        )
        selector += ', [role="menuitem"], [role="menuitemcheckbox"]'
    controls = page.locator(selector)
    tooltip = page.locator(
        ", ".join(f':is([data-tooltip="{label}" i], [title="{label}" i])'
                  for name in labels.split("|") for label in ((name,) if panel else (name, f"{name} (c)")))
    )
    linked = page.locator('[role="tooltip"][id]').evaluate_all(
        """(elements, pattern) => {
            const exact = new RegExp(pattern, 'i');
            return elements.filter(el => el.id && exact.test(el.textContent.trim())
                && document.querySelectorAll('#' + CSS.escape(el.id)).length === 1)
                .map(el => CSS.escape(el.id));
        }""",
        pattern.pattern,
    )
    linked_text = re.compile(rf"^\s*(?:{labels}){suffix}\s*$", re.I)
    for ref in linked:
        hint = page.locator(f'[role="tooltip"]#{ref}').filter(has_text=linked_text)
        document = page.locator("html").filter(has=hint)
        tooltip = tooltip.or_(document.locator(f"[aria-describedby={ref}], [data-tooltip-id={ref}]"))
    return role.or_(controls.and_(tooltip)).and_(page.locator(f":not(:is({DIALOG}) *)"))


def caption_switch(page, captions):
    turn_on = caption_action(page, CC_ON)
    turn_off = caption_action(page, CC_OFF)
    # Видимость и состояние переключателя читаются вместе, чтобы скрытие тулбара
    # между запросами не выглядело как подтверждённое отключение.
    read_pressed = f"""els => els.filter({VISIBLE}).map(el =>
        el.getAttribute(el.getAttribute('role') === 'menuitemcheckbox' ? 'aria-checked' : 'aria-pressed'))"""
    on = turn_on.evaluate_all(read_pressed)
    off = turn_off.evaluate_all(read_pressed)
    enabled = bool(captions or "true" in on or any(value != "false" for value in off))
    if enabled:
        return True, None
    if off or len(on) != 1:
        return None, None
    ready = turn_on.and_(page.locator(
        ':not([aria-pressed="true"], [role="menuitemcheckbox"][aria-checked="true"], '
        '[aria-disabled="true"], :disabled)'
    ))
    candidates = visible(ready)
    return (False, candidates[0]) if len(candidates) == 1 else (None, None)


def click_caption(button):
    from playwright.sync_api import TimeoutError

    try:
        button.click(timeout=450)
    except TimeoutError:
        return False
    return True


def caption_panel_state(page, *, for_shortcut=False):
    panels = caption_action(page, CC_PANEL, panel=True)
    # Подсказка подтверждает ON, но для клавиши сохраняем проверку доступного имени.
    shortcut_named = for_shortcut and len(visible(
        page.get_by_role("button", name=re.compile(rf"^(?:{CC_PANEL})$", re.I))
    )) == 1
    return panels.evaluate_all(f"""(els, [forShortcut, shortcutNamed]) => {{
        const panels = els.filter({VISIBLE});
        if (panels.some(panel => panel.getAttribute('aria-pressed') === 'true')) return 'true';
        if (panels.length !== 1) return null;
        const panel = panels[0];
        const pressed = panel.getAttribute('aria-pressed');
        if (!forShortcut) return pressed;
        let focused = document.activeElement;
        while (focused?.shadowRoot?.activeElement) focused = focused.shadowRoot.activeElement;
        if (!shortcutNamed || panel.matches(':disabled') || panel.closest('[aria-disabled="true"]') ||
                [...document.querySelectorAll({DIALOG!r})].some({VISIBLE}) ||
                focused?.isContentEditable ||
                focused?.closest('input, textarea, select, iframe, [role="textbox"], [role="combobox"], [role="searchbox"]'))
            return null;
        return pressed;
    }}""", [for_shortcut, shortcut_named])


def russian_profile(page):
    # Meet может явно показать текущий язык в подписи кнопки выбора.
    labels = r"^(?:Caption(?:s)? language|Язык субтитров)\s*:\s*"
    controls = visible(page.get_by_role("button", name=re.compile(labels + r"\S", re.I)))
    russian = visible(page.get_by_role("button", name=re.compile(labels + r"(?:Russian|Русский)$", re.I)))
    return len(controls) == len(russian) == 1 if controls else None


def caption_shift(old, new):
    # Сдвиг подтверждает одно уникальное перекрытие из нескольких полных слов.
    if not old or not new or old[:2] == new[:2] or old[-1] == new[-1]:
        return []
    sizes = [size for size in range(2, min(len(old), len(new))) if old[-size:] == new[:size]]
    if len(sizes) == 1:
        size = sizes[0]
        overlap = new[:size]
        if (all(old[index:index + size] != overlap for index in range(len(old) - size))
                and all(new[index:index + size] != overlap for index in range(1, len(new) - size + 1))):
            return old[:-size]
    return []


def literal_markdown(text):
    return re.sub(r"([\\`*_{}\[\]<>|~&!])", r"\\\1", text)


@dataclass
class Caption:
    start: float
    name: str | None
    last_text_at: float
    connection: int | None = None
    prefix: list[str] = field(default_factory=list)
    window: list[str] = field(default_factory=list)


class Captions:
    def __init__(self, folder, journal):
        self.folder = folder
        self.journal = journal
        self.replies = []
        self.connections = []
        self.partial = False
        self.reset()

    def reset(self):
        self.activation_commands = 0
        self.confirmation_deadline = None
        self.activation_confirmed = False
        self.hover_attempted = False
        self.activation_stages = set()
        self.enabled = False
        self.needs_setup = False
        self.reported_setup = False
        self.wrong_language = False
        self.settings_pending = False
        self.mode_attempted = False
        self.close_attempted = False
        self.blocks = {}

    def connected(self, start):
        self.reset()
        self.connections.append(dict(start=start, end=None, gaps=[]))

    def gap(self, start):
        self.partial = True
        gaps = self.connections[-1]["gaps"]
        if not gaps or gaps[-1][1] is not None:
            gaps.append([start, None])

    def read(self, page, observed, *, active):
        captions = page.evaluate(CAPTION_SNAPSHOT)
        self.observe(page, captions, observed, active=active)
        gaps = self.connections[-1]["gaps"]
        if gaps and gaps[-1][1] is None:
            gaps[-1][1] = observed

    def close_connection(self, end):
        connection = self.connections[-1]
        if connection["end"] is None:
            self.unconfirmed("connection_ended")
            connection["end"] = end
            gaps = connection["gaps"]
            if gaps and gaps[-1][1] is None:
                gaps[-1][1] = end

    def observe(self, page, captions, observed, *, active):
        try:
            enabled, _ = caption_switch(page, captions)
            if not enabled and caption_panel_state(page) == "true":
                enabled = True
            if enabled is not None:
                self.enabled = enabled
            dialog = page.get_by_role("dialog", name=re.compile(rf"^(?:{CC_SETTINGS})$", re.I))
            dialogs = visible(dialog)
            russian = russian_profile(page)
            if dialogs and not self.close_attempted:
                self.settings_pending = True
            if russian is not None:
                self.wrong_language = not russian
            self.needs_setup = bool(dialogs) or self.settings_pending or self.wrong_language
        finally:
            # При обрыве связи сохраняем полученный снимок по последнему известному режиму.
            self.capture(captions, observed)
            if self.enabled or captions:
                self.confirm_activation()
        if (self.confirmation_deadline is not None
                and time.monotonic() >= self.confirmation_deadline):
            self.unconfirmed("confirmation_timeout")
        if not active:
            return
        configuration_failed = self.settings_pending
        if len(dialogs) == 1 and len(visible(page.locator(DIALOG))) == 1:
            configuration_failed = not self.configure(dialogs[0])
        elif (not self.needs_setup and not self.activation_confirmed
              and self.confirmation_deadline is None and self.activation_commands < CC_MAX_COMMANDS):
            self.activate(page, captions)
        if (self.wrong_language or configuration_failed) and not self.reported_setup:
            self.journal.event("captions_setup", status=CC_SETUP)
            self.reported_setup = True

    def activate(self, page, captions):
        enabled, toggle = caption_switch(page, captions)
        if enabled or caption_panel_state(page) == "true":
            self.enabled = True
            self.confirm_activation()
            return
        if visible(page.locator(DIALOG)):
            return
        if toggle is not None:
            panel = caption_action(page, CC_PANEL, panel=True)
            if not toggle.and_(panel).count():
                if caption_panel_state(page) == "true":
                    self.enabled = True
                    self.confirm_activation()
                elif not visible(page.locator(DIALOG)):
                    self.activation_command(page, toggle)
            return
        if visible(caption_action(page, CC_ON).or_(caption_action(page, CC_OFF))):
            return
        if self.activation_commands and not self.hover_attempted:
            self.hover_panel(page)
            if self.hover_attempted:
                return
        panel_state = caption_panel_state(page, for_shortcut=True)
        if panel_state == "true":
            self.enabled = True
            self.confirm_activation()
        elif panel_state == "false":
            self.activation_command(page, None)
        elif not self.hover_attempted:
            self.hover_panel(page)

    def activation_command(self, page, toggle):
        self.activation_commands += 1
        self.hover_attempted = False
        attempt = self.activation_commands
        self.activation_event("action_found", attempt=attempt)
        try:
            if toggle is None:
                self.activation_event("shortcut_attempted", attempt=attempt)
                page.keyboard.press("c")
            else:
                self.activation_event("click_attempted", attempt=attempt)
                if click_caption(toggle):
                    self.activation_event("clicked", attempt=attempt)
        finally:
            self.confirmation_deadline = time.monotonic() + CC_CONFIRMATION_SECONDS

    def confirm_activation(self):
        self.activation_confirmed = True
        self.confirmation_deadline = None
        self.activation_event("enabled")

    def unconfirmed(self, reason):
        if self.confirmation_deadline is not None:
            self.confirmation_deadline = None
            self.activation_event("unconfirmed", attempt=self.activation_commands, reason=reason)

    def activation_event(self, stage, **details):
        if details or stage not in self.activation_stages:
            self.activation_stages.add(stage)
            self.journal.event("captions_activation", stage=stage, **details)

    def hover_panel(self, page):
        from playwright.sync_api import TimeoutError

        candidates = visible(caption_action(page, CC_PANEL, panel=True))
        if len(candidates) != 1:
            return
        if visible(caption_action(page, CC_ON).or_(caption_action(page, CC_OFF))):
            return
        try:
            if not candidates[0].is_enabled(timeout=450):
                return
            self.hover_attempted = True
            self.activation_event("panel_found")
            candidates[0].hover(timeout=450)
        except TimeoutError:
            return
        self.activation_event("hovered")

    def configure(self, dialog):
        mode = re.compile(rf"^(?:{CC_LIVE})$", re.I)
        radios = visible(dialog.get_by_role("radio", name=mode))
        if len(radios) != 1:
            return False
        selected = visible(dialog.get_by_role("radio", name=mode, checked=True))
        if not selected:
            if self.mode_attempted:
                # Meet может применить выбранный режим к следующему снимку.
                return True
            self.mode_attempted = True
            return click_caption(radios[0])
        close = buttons(dialog, r"Закрыть|Close")
        if len(close) != 1:
            return False
        if not self.close_attempted:
            self.close_attempted = True
            if click_caption(close[0]):
                self.settings_pending = False
        return not self.settings_pending

    def capture(self, captions, observed):
        if self.needs_setup or not captions:
            return
        self.enabled = True
        for block, raw_name, raw_text in captions:
            name = " ".join((raw_name or "").split()) or None
            words = raw_text.split()
            reply = self.blocks.get(block)
            if reply is not None and reply.name and (
                name is not None and name != reply.name
                or name is None and words and words != reply.window
            ):
                # Узел может получить новый текст раньше подписи следующего говорящего.
                del self.blocks[block]
                reply = None
            if reply is None and words:
                reply = Caption(
                    observed, name, observed, len(self.connections) - 1 if self.connections else None,
                    window=words,
                )
                self.blocks[block] = reply
                self.replies.append(reply)
            if reply is not None:
                reply.name = name or reply.name
                if words and words != reply.window:
                    original = reply.prefix + reply.window
                    reply.prefix.extend(caption_shift(reply.window, words))
                    reply.window = words
                    if reply.prefix + reply.window != original:
                        reply.last_text_at = observed

    def finish(self, *, partial):
        if not self.enabled and "action_found" not in self.activation_stages:
            self.activation_event("action_missing")
        path = self.folder / "transcript.md"
        count = len(self.replies)
        if count:
            status = CC_PARTIAL if partial or self.partial or self.needs_setup else "Транскрипт сохранён"
            if self.needs_setup:
                status += f". {CC_SETUP}"
            text = markdown([
                Reply(reply.start, literal_markdown(reply.name) if reply.name else None,
                      [literal_markdown(word) for word in reply.prefix + reply.window])
                for reply in self.replies
            ])
        else:
            status = CC_SETUP if self.needs_setup else CC_SILENT if self.enabled else CC_UNAVAILABLE
            text = status + "\n"
        sidecar = self.folder / "captions.json"
        sources = (self.folder / "audio.wav", self.folder / "events.jsonl")
        try:
            check_output(path, (*sources, sidecar))
            check_output(sidecar, (*sources, path))
            save_markdown(sidecar, json.dumps({
                "platform": "google_meet",
                "connections": self.connections,
                "replies": [
                    dict(start=reply.start, last_text_at=reply.last_text_at, name=reply.name,
                         connection=reply.connection, text=" ".join(reply.prefix + reply.window))
                    for reply in self.replies
                ],
            }, ensure_ascii=False) + "\n", (*sources, path))
            save_markdown(path, text, (*sources, sidecar))
        except (OSError, ValueError):
            self.journal.event("transcript_error", phase="save", code="captions_save_failed")
            raise
        else:
            self.journal.event("transcript", phase="save", status=status, replies=count,
                               partial=bool(partial or self.partial or self.needs_setup))


def admit(page, url, rec, journal, args, limit):
    page.goto(url, wait_until="domcontentloaded", timeout=timeout(limit, 40))
    deadline = min(limit, time.monotonic() + 40)
    requested = waiting = False
    device_deadline = None
    switched = set()
    while True:
        rec.check()
        if reason := blocker(page):
            return reason
        joins = buttons(page, JOIN)
        lobby = message(page, WAITING)
        if lobby and not waiting:
            journal.event("waiting_admission")
            waiting = True
        if not lobby and not requested and len(joins) == 1:
            if device_deadline is None:
                device_deadline = time.monotonic() + 2.5
            if unconfirmed := devices(page, switched, deadline):
                if time.monotonic() >= device_deadline:
                    raise RuntimeError(f"Не удалось подтвердить, что {unconfirmed} выключили.")
            else:
                if reason := blocker(page):
                    return reason
                if not message(page, WAITING):
                    journal.event("prepared")
                    journal.phase = "admission"
                    joins[0].and_(page.locator(f":not(:is({DIALOG}) *)")).click(timeout=timeout(deadline, 1.5))
                    journal.event("join_requested")
                    requested = True
                    deadline = min(limit, time.monotonic() + args.admission_timeout)
        elif (requested and not lobby and not joins and not message(page, PREVIEW)
              and leave_button(page) and page.evaluate(SNAPSHOT, True)):
            return None if time.monotonic() < deadline else "admission_timeout"
        if time.monotonic() >= deadline:
            if requested or waiting:
                return "admission_timeout"
            raise RuntimeError("Экран подготовки Google Meet не найден. Проверьте профиль и доступ к встрече.")
        page.wait_for_timeout(timeout(deadline, 0.1))


def main(argv=None):
    # Запись должна использовать то же хранилище Chrome, что и ручной --setup.
    return cli.main(argv, platform="Google Meet", parse_link=link, profile_name=PROFILE,
                    module="meetkeeper.google_meet", adapter=sys.modules[__name__],
                    collector_type=Captions,
                    setup_profile=setup,
                    extra_ignored_browser_args=("--password-store=basic", "--use-mock-keychain"),
                    description="Запись звука и транскрипта · Google Meet")


if __name__ == "__main__":
    sys.exit(main())
