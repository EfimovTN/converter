# media_service.py — FastAPI: приём файлов, определение типа, WebP / WebM (версия 2.0)

Сервис с веб-интерфейсом и API:

| Файл | Что это |
|---|---|
| `media_service.py` | весь код: модели, определение типа, конвертация, API, веб-маршрут, самопроверка |
| `media_config.py` | конфиг: порт, лимиты, качество WebP/WebM по умолчанию, число потоков |
| `web/index.html` | веб-интерфейс: выбрать или перетащить файл, скачать результат |
| `requirements.txt` / `requirements-dev.txt` | зависимости для запуска / для `--selftest` (добавляет `httpx`) |
| `Dockerfile`, `docker-compose.yml` | сборка образа для хостинга или запуска на сервере |
| `Procfile`, `render.yaml` | готовые конфиги для Railway/Heroku-подобных хостингов и Render |

Фото конвертируются в **WebP** (Pillow), видео — в **WebM** (ffmpeg). Заявленному MIME никто не верит:
тип проверяется по фактическому содержимому. Если файл — не фото и не видео, API отвечает `415` и говорит об этом.

В версии 2.0 добавлены веб-страница на `GET /` и многопоточная обработка (несколько файлов одновременно).

---

## 1. Установка

Нужен **Python 3.10 или новее** (код совместим с 3.10: без `enum.StrEnum` и прочих новинок 3.11).

```powershell
pip install -r requirements.txt          # для запуска сервиса
pip install -r requirements-dev.txt      # + httpx для --selftest
```

`httpx` нужен только для `--selftest`, `imageio-ffmpeg` — чтобы не ставить ffmpeg руками.

### Про ffmpeg

**Pillow не умеет видео** — это библиотека только для растровых картинок. Видео конвертирует внешний `ffmpeg`:

* либо системный ffmpeg в `PATH` (Windows: `winget install Gyan.FFmpeg`);
* либо бинарник из пакета `imageio-ffmpeg` — он уже в команде установки выше.

Проверка: `GET /api/health` → `"video_supported": true`.

---

## 2. Запуск

```powershell
python media_service.py                    # http://127.0.0.1:8000
python media_service.py --selftest         # проверка без запуска сервера
uvicorn media_service:app --reload         # альтернатива
```

| Адрес | Что там |
|---|---|
| `GET /` | веб-интерфейс: заголовок, выбор/перетаскивание файла, скачивание результата |
| `POST /api/photo` | фото → WebP |
| `POST /api/video` | видео → WebM |
| `GET /api/health` | проверка, что сервер жив |
| `GET /openapi.json` | машинночитаемая схема API |
| `GET /docs` | интерактивная документация Swagger UI |

### Веб-интерфейс

Откройте в браузере `http://127.0.0.1:8000/`:

* сверху заголовок «Конвертер фото и видео в WebP и WebM»;
* ниже — зона, куда можно **перетащить файлы** или **нажать и выбрать** их на компьютере (можно сразу несколько);
* в блоке «Настройки качества и размера» необязательно задаются ширина, высота, качество фото и CRF видео;
  кнопка **«Вернуть как в исходнике»** очищает все поля — размеры снова берутся из исходного файла;
* по каждому файлу показываются превью, размеры, экономия в процентах, предупреждения и кнопка **«Скачать»**
  (файл отдаётся с исходным именем и расширением `.webp` / `.webm`);
* если файл не фото и не видео — карточка становится с сообщением об ошибке;
* браузер отправляет до `min(4, число ядер)` файлов параллельно, сервер обрабатывает их в потоках.

Страница самодостаточна (CSS и JS внутри `web/index.html`, без внешних библиотек и интернета).
Если `/docs` не нужна, в `media_service.py` замените `docs_url="/docs"` на `docs_url=None`
(схема `/openapi.json` при этом останется, чтобы убрать и её — задайте `openapi_url=None`).

---

## 3. API

| Метод | Путь | Описание |
|---|---|---|
| `POST` | `/api/photo` | **только фото** → WebP; качество и размер в форме |
| `POST` | `/api/video` | **только видео** → WebM; качество, размер и звук в форме |
| `POST` | `/api/media` | один файл, тип определяется сам (фото → WebP, видео → WebM); параметры качества/размера необязательны |
| `POST` | `/api/media/batch` | несколько файлов, обрабатываются параллельно, параметры по умолчанию |
| `GET` | `/api/files/{name}` | скачать результат (`.webp` / `.webm`) |
| `GET` | `/api/health` | состояние, наличие ffmpeg, число потоков, текущие настройки по умолчанию |

Файл передаётся в поле `file` (в batch — `files`, можно повторять).

В `POST /api/media` можно дополнительно передать любые из полей `quality`, `lossless`, `method`, `crf`,
`cpu_used`, `audio_bitrate`, `width`, `height` — неподходящие для типа файла (например, `crf` для фото)
игнорируются. Именно так работает веб-интерфейс: он всегда отправляет файлы на `/api/media`.

### Параметры качества `POST /api/photo`

Передаются как обычные поля multipart-формы (не query-строка):

| Поле | Тип | По умолчанию | Смысл |
|---|---|---|---|
| `quality` | 1..100 | 82 | качество WebP; меньше — меньше файл |
| `lossless` | true/false | false | сжатие без потерь (`quality` не действует) |
| `method` | 0..6 | 6 | усилие сжатия Pillow: больше — меньше размер, медленнее |
| `width` | 16..16384 | нет | ширина результата, px |
| `height` | 16..16384 | нет | высота результата, px |

`width` / `height` — рамка, в которую вписывается картинка с сохранением пропорций: если задано только одно
значение, второе считается автоматически; если оба — результат вписывается в рамку (одна сторона может быть
меньше). Маленький исходник увеличивается до заданного размера.

### Параметры кодирования `POST /api/video`

| Поле | Тип | По умолчанию | Смысл |
|---|---|---|---|
| `crf` | 0..63 | 32 | качество VP9/VP8: меньше — лучше картинка и больше файл |
| `cpu_used` | 0..8 | 2 | скорость кодирования: больше — быстрее и хуже |
| `audio_bitrate` | `\d{2,4}k` | 96k | битрейт Opus, например `128k` |
| `width` | 16..16384 | нет | ширина кадра результата, px |
| `height` | 16..16384 | нет | высота кадра результата, px |

`width` / `height` работают так же: рамка с сохранением пропорций; стороны всегда приводятся к чётным
(требование VP8/VP9), поэтому для «неудобных» пропорций результат может отличаться на 1–2 пикселя.

Неверные значения дают `422` от FastAPI/Pydantic, применённые значения возвращаются в поле `options`.

### Примеры

```powershell
# фото: качество 90, результат 1280x720
curl.exe -X POST http://127.0.0.1:8000/api/photo `
  -F "file=@C:\pics\photo.jpg" -F "quality=90" -F "width=1280" -F "height=720"

# видео: crf 28, кадр 1280x720, звук 128k
curl.exe -X POST http://127.0.0.1:8000/api/video `
  -F "file=@C:\video\clip.mp4" -F "crf=28" -F "width=1280" -F "height=720" -F "audio_bitrate=128k"

# автоопределение типа
curl.exe -X POST http://127.0.0.1:8000/api/media -F "file=@photo.jpg"

# пакетно
curl.exe -X POST http://127.0.0.1:8000/api/media/batch -F "files=@a.png" -F "files=@notes.txt"
```

```python
import requests

with open("photo.jpg", "rb") as fh:
    r = requests.post(
        "http://127.0.0.1:8000/api/photo",
        files={"file": ("photo.jpg", fh, "image/jpeg")},
        data={"quality": 90, "width": 1280, "height": 720},
    )
print(r.status_code, r.json())
```

### Успех (фото)

```json
{
  "status": "ok",
  "message": "Изображение JPEG преобразовано в WebP.",
  "filename": "photo.jpg",
  "declared_mime": "image/jpeg",
  "detected_mime": "image/jpeg",
  "declared_matches": true,
  "kind": "image",
  "target_format": "webp",
  "converted": true,
  "size_in": 184320,
  "size_out": 74210,
  "width": 1280,
  "height": 720,
  "frames": 1,
  "url": "/api/files/6f1c0f0e5a2b4c0f9d0e8b7a6c5d4e3f.webp",
  "options": {"quality": 90, "lossless": false, "method": 6, "width": 1280, "height": 720},
  "warnings": []
}
```

### Успех (видео)

```json
{
  "status": "ok",
  "message": "Видео преобразовано в WebM (VP9/VP8 + Opus).",
  "kind": "video",
  "detected_mime": "video/mp4",
  "declared_matches": true,
  "target_format": "webm",
  "converted": true,
  "size_in": 5242880,
  "size_out": 1835008,
  "width": 1280,
  "height": 720,
  "url": "/api/files/1a2b3c4d5e6f7a8b9c0d1e2f3a4b5c6d.webm",
  "options": {"crf": 32, "cpu_used": 2, "audio_bitrate": "96k", "width": 1280, "height": 720},
  "warnings": []
}
```

### Не фото и не видео → `415`

```json
{
  "status": "rejected",
  "message": "Файл не является ни изображением, ни видео — конвертировать нечего.",
  "filename": "notes.txt",
  "declared_mime": "text/plain",
  "detected_mime": null,
  "declared_matches": false,
  "kind": "other",
  "size_in": 11,
  "url": null,
  "warnings": []
}
```

Отправка не на тот маршрут тоже `415`, но с подсказкой:

* видео на `/api/photo` → «Это видео, а не изображение. Отправьте файл на POST /api/video.»
* фото на `/api/video` → «Это изображение, а не видео. Отправьте файл на POST /api/photo.»

---

## 4. Как определяется тип

Заявленному MIME никто не верит — проверка в два уровня.

**1. Заявленный MIME (Pydantic).** `UploadMeta` нормализует тип (`Image/JPEG; charset=x` → `image/jpeg`),
проверяет формат `type/subtype`, вырезает путь из имени файла, запрещает лишние поля.

**2. Фактическое содержимое:**

* сигнатуры: JPEG, PNG, GIF, BMP, TIFF, ICO, JPEG2000, WEBP, AVI, ISO BMFF (`ftyp`: mp4, mov, m4v, 3gp,
  avif, heic), старый QuickTime без `ftyp` (`moov`/`mdat`/`wide`), **MPEG-TS и M2TS** (пакеты 188/192 байта
  с `0x47`), Matroska/WebM, Ogg/Theora, FLV, MPEG-PS/ES, ASF/WMV;
* для картинок — `PIL.Image.open()` + `verify()`;
* если сигнатур не хватило — **вопрос ffmpeg**: `ffmpeg -i файл` показывает контейнер и наличие видеопотока.
  Это и есть ответ на старую проблему «прислал mp4, а сервис говорит, что это не видео»: контейнер вроде
  `.ts`, `.mts`, старый `.mov` или MP4 с нестандартным брендом раньше не распознавался, теперь распознаётся.

Проверка ffmpeg запускается только для неопознанных файлов (не для каждого) и не считает видео картинки:
кодеки `mjpeg`, `png`, `webp`, `gif` и т. п. отбрасываются.

**`declared_matches`** показывает, совпал ли заявленный класс с фактическим:

* `true` — совпал (в т. ч. `video/mp4` против фактического `video/mp2t`: оба видео, предупреждений нет);
* `false` — не совпал, в `warnings` будет пояснение;
* `null` — клиент прислал `application/octet-stream` или вообще без типа; это не «несовпадение»,
  а «тип определён по содержимому».

---

## 5. Что происходит при конвертации

**Фото → WebP (Pillow):**

* EXIF-поворот применяется (`ImageOps.exif_transpose`);
* палитра, прозрачность, CMYK, 16 бит приводятся к `RGB` / `RGBA`;
* анимированный GIF остаётся анимированным WebP с теми же задержками и циклом;
* `width` / `height` масштабируют пропорционально (`LANCZOS`), в т. ч. каждый кадр анимации;
* `quality`, `lossless`, `method` передаются прямо в Pillow.

**Видео → WebM (ffmpeg):**

* VP9 (`libvpx-vp9`), при отсутствии кодека — автоматический откат на VP8;
* `width` / `height` — фильтр `scale` с сохранением пропорций; стороны приводятся к чётным;
* аудио — Opus, битрейт из `audio_bitrate`;
* чётные стороны кадра и `yuv420p` — требование VP8/VP9;
* если файл уже WebM — перекодирования нет (`converted: false`), об этом будет warning.

---

## 6. Многопоточность

* В сервисе есть пул потоков `ThreadPoolExecutor` размером `MAX_WORKERS` (по умолчанию `min(4, число ядер)`,
  минимум 2). В нём выполняются тяжёлые синхронные операции: определение типа (Pillow/ffmpeg), конвертация
  WebP и WebM — event loop при этом не блокируется.
* `POST /api/media/batch` обрабатывает файлы параллельно (`asyncio.gather`), одновременно не больше
  `MAX_WORKERS` файлов (ограничение семафором, чтобы не перегрузить память и CPU).
* Веб-интерфейс отправляет файлы параллельно: до `min(4, navigator.hardwareConcurrency)` запросов
  одновременно, каждый файл показывает свой статус.
* Внутри ffmpeg число потоков делится между параллельными задачами:
  `threads = max(1, min(ядра // MAX_WORKERS, 8))`, чтобы несколько кодирований не боролись за все ядра.
* `MAX_WORKERS` настраивается в `media_config.py` или переменной `MEDIA_MAX_WORKERS`
  (например, `1` — строго по одному файлу).

---

## 7. Конфиг `media_config.py`

Все значения лежат в одном файле, каждое можно переопределить переменной окружения (она важнее файла):

| Константа | Переменная | По умолчанию |
|---|---|---|
| `HOST` / `PORT` | `MEDIA_HOST` / `MEDIA_PORT` | `127.0.0.1` / `8000` |
| `MAX_UPLOAD_BYTES` | `MEDIA_MAX_BYTES` | 200 МБ |
| `OUTPUT_DIR` | `MEDIA_OUTPUT_DIR` | `./converted` рядом со скриптом |
| `WEBP_QUALITY` | `MEDIA_WEBP_QUALITY` | 82 |
| `WEBP_METHOD` | `MEDIA_WEBP_METHOD` | 6 |
| `WEBP_LOSSLESS` | `MEDIA_WEBP_LOSSLESS` | false |
| `WEBP_WIDTH` / `WEBP_HEIGHT` | `MEDIA_WEBP_WIDTH` / `MEDIA_WEBP_HEIGHT` | нет |
| `WEBM_CRF` | `MEDIA_WEBM_CRF` | 32 |
| `WEBM_CPU_USED` | `MEDIA_WEBM_CPU_USED` | 2 |
| `WEBM_AUDIO_BITRATE` | `MEDIA_WEBM_AUDIO` | `96k` |
| `WEBM_WIDTH` / `WEBM_HEIGHT` | `MEDIA_WEBM_WIDTH` / `MEDIA_WEBM_HEIGHT` | нет |
| `WEBM_TIMEOUT` | `MEDIA_WEBM_TIMEOUT` | 600 с |
| `FFMPEG_PROBE_TIMEOUT` | `MEDIA_PROBE_TIMEOUT` | 20 с |
| `MAX_ANIM_FRAMES` | `MEDIA_MAX_ANIM_FRAMES` | 300 кадров |
| `DEBUG` | `MEDIA_DEBUG` | false |
| `MAX_WORKERS` | `MEDIA_MAX_WORKERS` | `min(4, число ядер)`, минимум 2 |

`DEBUG=1` печатает в stdout этапы обработки (чтение, определение типа, шаги конвертации) — для отладки,
в обычной работе вывод остаётся чистым.

```powershell
$env:MEDIA_PORT="9000"; $env:MEDIA_WEBP_QUALITY="90"; python media_service.py
```

Значения из конфига — это **значения по умолчанию** для `/api/photo` и `/api/video`; конкретный запрос
может передать свои параметры формы.

---

## 8. Самопроверка

```powershell
python media_service.py --selftest
```

Проверяется в памяти (43 проверки):

* `/api/health`: версия 2.0.0, `max_workers`;
* `GET /` → `200`, на странице есть WebP/WebM, зона выбора и перетаскивания, кнопка сброса настроек; `GET /docs` → `200`;
* `/api/media` с автоопределением и параметрами `width`/`quality`;
* `/api/photo`: PNG → WebP, размеры, сигнатура, `quality` по умолчанию;
* `quality=30` против `quality=95` — файл действительно меньше;
* `width=100` и `height=50` — результат 50x50 (вписан в рамку), `width=100` — 100x100, `height=64` — 64x64;
* анимированный GIF → несколько кадров;
* `text/plain` и подмена MIME → `415`;
* `/api/video`: mp4 → WebM, `warnings` пустые, `declared_matches: true`, `crf` в ответе;
* MP4 с испорченным брендом → ffmpeg всё равно находит видео;
* видео на `/api/photo` и фото на `/api/video` → `415` с правильной подсказкой;
* batch из 4 файлов (3 фото + текст) → параллельно, корректные счётчики и 3 независимых результата.

```
       ffmpeg: ...\imageio_ffmpeg\binaries\ffmpeg-win-x86_64-v9.0.2.exe
[ok]   /api/photo PNG -> 200
...
Все проверки пройдены.
```

---

## 9. Ограничения

* Файл читается в память целиком с лимитом `MEDIA_MAX_BYTES`; при параллельной обработке это
  до `MAX_WORKERS` файлов в памяти одновременно.
* Одно изображение — не больше 50 Мпикс (защита от «бомб» декомпрессии); больше — `400`.
* Анимация конвертируется не больше `MAX_ANIM_FRAMES` кадров (по умолчанию 300), остальные отбрасываются
  с предупреждением в `warnings`.
* Pillow и ffmpeg синхронные и грузят CPU, поэтому вызовы уходят в пул потоков `MAX_WORKERS`; при большой
  нагрузке уменьшите `MAX_WORKERS` или ограничьте число одновременных запросов на прокси.
* HEIC/AVIF определяются, но открываются только с `pillow-heif`, иначе `400` «Не удалось прочитать изображение».
* Аудио, PDF, архивы, документы → `415`.
* Результаты лежат в `converted/` и сами не удаляются; отдаются только имена `^[0-9a-f]{32}\.(webp|webm)$`.
* Если ffmpeg нет и контейнер не в таблице сигнатур, видео определится как «не медиа» — поставьте ffmpeg.
* `/api/media/batch` обрабатывает файлы параллельно, но не принимает параметры качества и размера:
  только значения из конфига (для своих параметров используйте `/api/media` с отдельными запросами).
* `width`/`height` увеличивают маленький исходник до заданной рамки; для видео стороны всегда чётные,
  поэтому результат может отличаться от запрошенного на 1–2 px.

---

## 10. Частые проблемы

| Симптом | Решение |
|---|---|
| `error while attempting to bind on address ('127.0.0.1', 8000)` | порт занят старым запущенным сервером — закройте его или задайте `MEDIA_PORT=8011` |
| После обновления на `/` старый ответ или `404` | перезапустите `media_service.py` (старый процесс продолжает работать со старым кодом) |
| `Form data requires "python-multipart"` | `pip install python-multipart` |
| `ffmpeg не найден: Pillow не умеет конвертировать видео` | поставить ffmpeg в `PATH` или `pip install imageio-ffmpeg` |
| `422` на `/api/photo` | `quality` 1..100, `method` 0..6, `width`/`height` 16..16384 |
| `422` на `/api/video` | `crf` 0..63, `cpu_used` 0..8, `width`/`height` 16..16384, `audio_bitrate` вида `96k` |
| `StarletteDeprecationWarning` про `httpx` при `--selftest` | безобидное предупреждение новой версии Starlette, на работу не влияет |
| «Не удалось прочитать изображение» | битый файл или HEIC без `pillow-heif` |
| `413 Request Entity Too Large` | поднять `MEDIA_MAX_BYTES` и лимит на прокси/nginx |
| Видео конвертируется долго | поднять `crf` (быстрее, хуже) или `cpu_used` |

---

## 11. Хостинг

### Docker (локально или на своём сервере)

```bash
docker build -t media-converter .
docker run --rm -p 8000:8000 media-converter
# или с сохранением результатов на диске:
docker compose up --build
```

В образе уже всё нужное: Python 3.10, зависимости, ffmpeg из `imageio-ffmpeg`, веб-интерфейс.
`MEDIA_HOST=0.0.0.0` и `MEDIA_OUTPUT_DIR=/data/converted` заданы в `Dockerfile`, данные
вынесены в том `/data`.

### Render / Railway / похожие PaaS

1. Залейте репозиторий на GitHub (ветка `converter-2.0` или `main`).
2. **Render:** New → Web Service → подключить репозиторий → Runtime: Docker →
   Health Check Path: `/api/health`. Или New → Blueprint — он подхватит `render.yaml`.
3. **Railway:** New Project → Deploy from GitHub repo — Dockerfile определится сам;
   если деплоить как Python-сервис, используется `Procfile`.
4. Готово: сервис слушает порт из переменной `PORT`, которую выдаёт хостинг
   (`media_config.py` понимает и `PORT`, и `MEDIA_PORT`), веб-интерфейс — на `/`.

Переменные окружения, полезные на хостинге:

| Переменная | Зачем |
|---|---|
| `PORT` | порт, который выдаёт хостинг (поддерживается автоматически) |
| `MEDIA_HOST` | `0.0.0.0`, если платформа не задаёт его сама |
| `MEDIA_MAX_BYTES` | ограничить размер файла под лимиты бесплатного тарифа (например, `52428800` = 50 МБ) |
| `MEDIA_MAX_WORKERS` | число одновременных конвертаций (на слабом тарифе — `1`–`2`) |
| `MEDIA_OUTPUT_DIR` | папка для результатов (на PaaS диск эфемерный — файлы живут до перезапуска) |
| `MEDIA_DEBUG` | `1` — подробный лог в stdout |

Особенности бесплатных тарифов: контейнер может «засыпать» без запросов (первый запрос после
сна дольше), а диск эфемерный — скачивайте результат сразу после конвертации. Для долгого
хранения подключите постоянный том к `/data` и задайте `MEDIA_OUTPUT_DIR=/data/converted`.

### Свой VPS без Docker

```bash
pip install -r requirements.txt
uvicorn media_service:app --host 0.0.0.0 --port 8000
```

Спереди обычно ставят nginx с `client_max_body_size`, равным `MEDIA_MAX_BYTES`.
