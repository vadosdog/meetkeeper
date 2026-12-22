# MeetKeeper

MeetKeeper входит в Google Meet и Яндекс Телемост как отдельный участник, записывает звук, локально распознаёт речь и может отправить Markdown в личный чат Telegram. Перед записью согласуйте её с участниками. Для пробного запуска используйте свои тестовые встречи.

## Подготовка Ubuntu

Нужны Ubuntu 24.04 на x86‑64, Python 3.12 и открытая пользовательская графическая сессия. Установите Google Chrome из официального пакета `.deb`. Выполняйте следующие команды в Bash из корня распакованного архива. Установка пакетов и получение весов требуют сети. Бот запускается от обычного пользователя.

[Установка Google Chrome](https://support.google.com/chrome/answer/95346)

```bash
sudo apt update
sudo apt install python3.12-venv ffmpeg pulseaudio-utils pipewire-pulse wireplumber git curl
systemctl --user status pipewire-pulse wireplumber --no-pager
google-chrome --version
ffmpeg -version
pactl info
pactl get-default-sink

python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
```

В выводе `pactl info` должен быть PulseAudio поверх PipeWire. Команда `pactl get-default-sink` должна вернуть имя выхода. При необходимости после установки перезайдите в графический сеанс.

## Профили Chrome и первая запись

```bash
.venv/bin/python -m meetkeeper --setup
.venv/bin/python -m meetkeeper.google_meet --setup
```

В каждом открывшемся Chrome войдите под собственным аккаунтом для бота и проверьте отображаемое имя. Для Телемоста после входа нажмите Enter в терминале, и MeetKeeper закроет окно. Для Meet сначала закройте окно Chrome, затем нажмите Enter в терминале. Профили сохраняются в `chrome` и `chrome-google-meet` под `${XDG_DATA_HOME:-$HOME/.local/share}/meetkeeper`. Каждый профиль одновременно использует один процесс. При истечении входа повторите соответствующую подготовку. Для Meet выберите русский язык обычных субтитров в профиле бота, если сохранён другой язык. [Справка Google Meet](https://support.google.com/meet/answer/15077804?hl=ru)

В командах ниже замените `НОМЕР_ВСТРЕЧИ` и `КОД_ВСТРЕЧИ` своими значениями или вставьте свою ссылку целиком. Запускайте одну команду за раз.

```bash
systemd-inhibit --what=sleep --mode=block --who=MeetKeeper --why='Запись встречи' \
  .venv/bin/python -m meetkeeper --output "$HOME/MeetKeeper" \
  'https://telemost.yandex.ru/j/НОМЕР_ВСТРЕЧИ'

systemd-inhibit --what=sleep --mode=block --who=MeetKeeper --why='Запись встречи' \
  .venv/bin/python -m meetkeeper.google_meet --output "$HOME/MeetKeeper" \
  'https://meet.google.com/КОД_ВСТРЕЧИ'
```

Поддерживаются ссылки Телемоста с доменом `telemost.360.yandex.ru`. Бот проверяет выключение камеры и микрофона перед входом. Если нужно одобрение, организатор впускает бота. При `admission_needs_manual` в Meet проверьте диалог согласия и права аккаунта. При подтверждённом разрыве бот может открыть встречу снова. Останавливайте запись клавишами Ctrl+C или кнопкой выхода из встречи. Держите Ubuntu включённой и доступной площадкам во время записи.

Команда выводит путь к отдельному каталогу записи. `events.jsonl` содержит события допуска, подключения и доступные отметки об именах. `audio.wav` содержит моно PCM 48 кГц, 16 бит, около 346 МБ/ч. При потере подтверждения аудиомаршрута сохраняется закрытый `audio-unverified.wav` для локального разбора. Он исключён из распознавания. Meet дополнительно сохраняет `captions.json` и `transcript.md` из субтитров. В субтитрах бывают пропуски. Таймкод отражает первое появление реплики на экране.

## Локальное распознавание GigaAM

Создайте отдельное окружение с CPU PyTorch и GigaAM-v4 RNN-T на зафиксированной ревизии. Загружаются два токенизатора, веса распознавания и VAD. [Официальный репозиторий GigaAM](https://github.com/salute-developers/GigaAM) · [Установка CPU PyTorch](https://pytorch.org/get-started/previous-versions/)

```bash
(
  set -e
  python3.12 -m venv .venv-asr
  .venv-asr/bin/python -m pip install --index-url https://download.pytorch.org/whl/cpu \
    torch==2.8.0 torchaudio==2.8.0
  .venv-asr/bin/python -m pip install \
    'gigaam @ git+https://github.com/salute-developers/GigaAM.git@323ca6982c2238f9a7dd728e769dce09e1bcb908'
  mkdir -p .venv-asr/models
  for file in v4_rnnt.ckpt v4_rnnt_raw_tokenizer.model v4_rnnt_e2e_tokenizer.model vad.ckpt; do
    curl -fL "https://cdn.chatwm.opensmodel.sberdevices.ru/GigaAM/$file" \
      -o ".venv-asr/models/$file.part"
    mv ".venv-asr/models/$file.part" ".venv-asr/models/$file"
  done
  .venv-asr/bin/python -m pip check
)
```

Подставьте путь к каталогу, где лежат `audio.wav` и `events.jsonl`. После загрузки весов распознавание выполняется локально.

```bash
.venv-asr/bin/python -m meetkeeper.transcribe \
  "$HOME/MeetKeeper/КАТАЛОГ_ЗАПИСИ" --models "$PWD/.venv-asr/models"
```

Для Телемоста итог называется `transcript.md`. Для Meet GigaAM сохраняет `transcript-gigaam.md` рядом с отдельным Markdown субтитров. Площадка определяется по метаданным записи. Для Meet при их отсутствии можно явно передать `--platform google_meet`. VAD может пропускать короткую или тихую речь.

## Голосовые группы Community‑1

Войдите под своим аккаунтом Hugging Face и примите условия доступа к официальной модели. Создайте токен с правом чтения модели. Введите его по приглашению `hf auth login`. Установка ниже использует официальную ревизию весов и зафиксированный конфиг совместимой ревизии зеркала. Worker проверяет пять файлов по SHA‑256 до загрузки. [Модель Community‑1](https://huggingface.co/pyannote/speaker-diarization-community-1) · [Команды Hugging Face CLI](https://huggingface.co/docs/huggingface_hub/guides/cli)

```bash
(
  set -e
  umask 077
  root="${XDG_DATA_HOME:-$HOME/.local/share}/meetkeeper/community1"
  python3.12 -m venv "$root/runtime"
  "$root/runtime/bin/python" -m pip install --index-url https://download.pytorch.org/whl/cpu \
    torch==2.8.0+cpu torchaudio==2.8.0+cpu torchcodec==0.7.0
  "$root/runtime/bin/python" -m pip install 'pyannote.audio==4.0.0' 'huggingface-hub==0.36.0'
  "$root/runtime/bin/python" -m pip check
  export HF_HOME="$root/download-auth"
  "$root/runtime/bin/hf" auth login
  "$root/runtime/bin/hf" download pyannote/speaker-diarization-community-1 \
    embedding/pytorch_model.bin segmentation/pytorch_model.bin \
    plda/plda.npz plda/xvec_transform.npz \
    --revision 3533c8cf8e369892e6b79ff1bf80f7b0286a54ee --local-dir "$root/models"
  "$root/runtime/bin/hf" download pyannote-community/speaker-diarization-community-1 \
    config.yaml --revision 8a527374977391da736e0daaef26855d949d9685 --local-dir "$root/models"
  "$root/runtime/bin/hf" auth logout

  .venv/bin/python - "$root/models" <<'PY'
import hashlib
import sys
from pathlib import Path
from meetkeeper.community1_worker import WEIGHTS

models = Path(sys.argv[1])
for name, expected in WEIGHTS.items():
    with (models / name).open("rb") as stream:
        actual = hashlib.file_digest(stream, "sha256").hexdigest()
    if actual != expected:
        raise SystemExit(f"Контрольная сумма не совпала: {name}")
print("Все пять файлов Community-1 проверены.")
PY
)
```

`runtime/bin/python` и `models/` должны лежать рядом. При другом корне укажите `--community1-dir КАТАЛОГ` в ручном вызове `meetkeeper.transcribe`. Telegram использует корень по умолчанию из XDG. С уверенной голосовой группой реплика получает подпись «Спикер N», а с подтверждённым именем может получить «Спикер N (Имя)». Остаются также прямые имена и подпись «Неизвестный автор». При недоступности Community‑1 сохраняются текст и доступные прямые имена с отметкой «Голосовые группы недоступны».

## Управление из Telegram

Создайте отдельного бота командой `/newbot` у BotFather. Откройте личный чат своего бота, нажмите Start и отправьте ему сообщение. Для получения числового ID используйте скрипт ниже. Он запрашивает только ваш Bot API, печатает только ID выбранного чата и создаёт закрытый файл конфигурации с правами `0600`. Используйте новый файл вне распакованной папки. При запросе токена ввод скрыт. Если запущен другой получатель обновлений или настроен webhook, сначала освободите получение обновлений для этого бота. [Руководство Telegram по BotFather](https://core.telegram.org/bots/tutorial) · [Метод getUpdates](https://core.telegram.org/bots/api#getupdates)

```bash
export TG_NOTIFY_ENV="$HOME/.config/meetkeeper-bot.env"
.venv/bin/python - <<'PY'
import getpass
import json
import os
import re
from pathlib import Path
from urllib.request import urlopen

path = Path(os.environ["TG_NOTIFY_ENV"])
if path.exists() or path.is_symlink():
    raise SystemExit("Выберите путь к новому файлу конфигурации.")
token = getpass.getpass("Токен нового бота: ")
if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token):
    raise SystemExit("Проверьте формат токена.")
try:
    with urlopen(f"https://api.telegram.org/bot{token}/getUpdates", timeout=15) as response:
        payload = json.load(response)
except Exception:
    raise SystemExit("Bot API недоступен. Проверьте токен, сеть и получение обновлений.") from None
chat_ids = {
    message["chat"]["id"]
    for update in payload.get("result", [])
    if (message := update.get("message")) and message["chat"]["type"] == "private"
}
if len(chat_ids) != 1:
    raise SystemExit("Ожидается ровно один личный чат. Отправьте сообщение новому боту.")
chat_id = chat_ids.pop()
path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
with os.fdopen(fd, "w", encoding="utf-8") as config:
    config.write(f"TG_BOT_TOKEN={token}\nTG_CHAT_ID={chat_id}\n")
print(f"Числовой ID личного чата: {chat_id}")
PY
```

После подготовки профилей Chrome и GigaAM запустите слушатель из своего графического сеанса.

```bash
export TG_NOTIFY_ENV="$HOME/.config/meetkeeper-bot.env"
.venv/bin/python -m meetkeeper.telegram --output "$HOME/MeetKeeper" \
  --asr-python "$PWD/.venv-asr/bin/python" --models "$PWD/.venv-asr/models"
```

После сообщения `meetkeeper.telegram ready` отправьте `/status`, затем сообщение с одной своей ссылкой. Слушатель обрабатывает свежие сообщения из настроенного личного чата. На бота нужен один слушатель. Он ведёт одну встречу за раз, включая распознавание. `/status` показывает состояние, `/stop` завершает запись, `/retry` повторяет доставку сохранённых документов. Ctrl+C завершает слушатель.

Текст сохраняется под `$HOME/MeetKeeper/telegram`. В чат отправляется документ `transcript.md` с итогом GigaAM. При сбое ASR слушатель сообщает об ошибке и сохраняет запись для разбора. Если Telegram принял документ, но ответ потерялся, повтор доставки может дать вторую копию. При неподтверждённом маршруте WAV сохраняется под именем `audio-unverified.wav`, а итог из него не формируется.

## Локальные тесты и пробная встреча

```bash
.venv/bin/python -m unittest discover -s tests
```

Тесты используют моки и локальные фикстуры. Для браузерных и аудиотестов нужен Chrome на отдельном дисплее Xvfb и изолированный PipeWire-Pulse с виртуальным выходом по умолчанию. Укажите адрес его сокета в `PULSE_SERVER` и включите аудиотесты через `MEETKEEPER_TEST_AUDIO=1`. Для проверки живого допуска проведите по короткой тестовой встрече в Meet и Телемосте. Впустите бота, произнесите реплику, завершите запись и сопоставьте WAV, итоговый Markdown и документ из Telegram. Точность распознавания и имён зависит от звука, перебиваний и доступных событий площадки. После обновления интерфейса площадки проверьте допуск и выключение камеры и микрофона заново.
