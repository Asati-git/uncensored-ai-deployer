# -*- coding: utf-8 -*-
"""
deploy.py — арендует GPU-сервер на Clore.ai под выбранную uncensored-модель с Hugging Face,
ждёт, пока startup-скрипт поставит движок и скачает веса, переключает OpenCode на новый адрес
и шлёт отчёт в Telegram.

Запуск через UI (`ui.bat`) или из консоли:
  python deploy.py                                   # пресет по умолчанию из UI, иначе MODEL_REPO из .env
  python deploy.py --model owner/name                # конкретный репозиторий HF
  python deploy.py --model https://huggingface.co/owner/name --ctx 65536
  python deploy.py --dry-run                         # только показать кандидатов
  python deploy.py --force                           # арендовать ещё один сервер
"""
import argparse
import base64
import contextlib
import gzip
import json
import os
import random
import re
import secrets
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

import hfmodels
import history
from clore import (CURRENCIES, PRICE_PERIOD_HOURS, Clore, CloreError, is_price,
                   order_access, price_of, server_brief)

HERE = os.path.dirname(os.path.abspath(__file__))
TEMPLATES = os.path.join(HERE, "templates")
# Пути к состоянию переопределяемы: иначе два одновременных деплоя затирают друг другу
# .env (ORDER/API_URL) и сгенерированный startup-скрипт. Для параллельных запусков
# задайте UNCENSORED_ENV и UNCENSORED_ONSTART на свои файлы.
ENV_PATH = os.environ.get("UNCENSORED_ENV") or os.path.join(HERE, ".env")
GENERATED = (os.environ.get("UNCENSORED_ONSTART")
             or os.path.join(HERE, "onstart.generated.sh"))  # содержит ключи — в .gitignore
OPENCODE_CFG = os.path.expanduser(os.path.join("~", ".config", "opencode", "opencode.json"))
OPENCODE_CFG_USED = [OPENCODE_CFG]   # куда записали на самом деле — для итоговой сводки

API_PORT = 5000                 # внутренний порт движка в контейнере
# Отдельный порт под прогресс деплоя: движок на API_PORT поднимается последним, а знать,
# что происходит, надо раньше — и раньше, чем на сервере заработает sshd.
STATUS_PORT = 5001
GIB_BYTES = 1024 ** 3
MODEL_NAME = "uncensored"       # id модели в OpenAI-совместимом API (не меняется при смене весов)
DEFAULT_CTX = hfmodels.DEFAULT_CTX   # запасной вариант: реальный берётся из конфига модели
DEFAULT_CURRENCY = "bitcoin"

IMAGES = {
    hfmodels.ENGINE_TABBY: "nvidia/cuda:12.8.1-runtime-ubuntu24.04",
    hfmodels.ENGINE_VLLM: "nvidia/cuda:12.8.1-runtime-ubuntu24.04",
    hfmodels.ENGINE_LLAMACPP: "nvidia/cuda:12.8.1-devel-ubuntu24.04",
    # своя CUDA (12.9 или 13.0) у Strata в пакете движка; образ — тот же, что проверен вживую
    hfmodels.ENGINE_STRATA: "nvidia/cuda:12.8.1-devel-ubuntu24.04",
}
SCRIPTS = {
    hfmodels.ENGINE_TABBY: "onstart_tabby.sh",
    hfmodels.ENGINE_VLLM: "onstart_vllm.sh",
    hfmodels.ENGINE_LLAMACPP: "onstart_llamacpp.sh",
    hfmodels.ENGINE_STRATA: "onstart_strata.sh",
}

# Жёсткий порог по сети был 500 Mbps и в одиночку прятал больше тысячи серверов, включая
# почти все 5090. Время скачивания и так входит в score (price * (1 + dl_hours)), поэтому
# медленный хост проигрывает сам — отсекаем только совсем безнадёжные.
MIN_NET_DOWN_MBPS = 200
TRY_OFFERS = 5                  # сколько кандидатов показываем и столько же реально пробуем
# Сколько серверов можно выбрать руками. Выбранные образуют очередь: не поднялся первый —
# деплой идёт ко второму и так далее, не возвращаясь к автоподбору.
MAX_PICK_SERVERS = 10
# Доля удачных аренд по версии Clore. У большинства хостов она 0.999, но примерно у каждого
# шестого ниже 0.9 — и именно там контейнер поднимается криво (например, вовсе без sshd).
# Экономия в пару центов в час того не стоит.
MIN_RELIABILITY = 0.90
# Насколько дороже лучшего предложения сервер всё ещё считается равнозначным при --spread
SPREAD_RATIO = 1.25
SPREAD_MIN = 10                 # минимум кандидатов в перемешивании при --spread
SPREAD_HARD_CAP = 2.0           # дороже лучшего предложения вдвое — не берём даже при --spread
# Во сколько раз больше VRAM требовать от vLLM-сервера, если число карт не степень двойки
VLLM_UNEVEN_HEADROOM = 1.4
# Запас поверх оценки VRAM. Раньше его не было вовсе: карта с ровно 20.0 ГиБ проходила
# фильтр для модели, которой насчитали 20.0 — то есть впритык, без права на ошибку в
# оценке. Запас нужен всем трём движкам, но по разным причинам:
#   * vLLM стартует с --gpu-memory-utilization 0.92, то есть модель обязана уложиться
#     в 92% карты; 1/0.92 это уже 1.087;
#   * llama.cpp докладывает CUDA-контекст и графовые буферы на каждое устройство;
#   * TabbyAPI с gpu_split_auto оставляет себе место под активации сам.
VRAM_HEADROOM = 1.1
# Предел длины поля command у Clore. Найден перебором: 16384 Б проходит, 16465 — уже
# HTTP 500 без пояснений. Поэтому startup-скрипт едет сжатым.
COMMAND_LIMIT = 16384
# Clore не отдаёт страну сервера в маркетплейсе — регион виден только в имени хоста,
# которое появляется уже после аренды (n1.msk.cloreai.ru, n1.de.clorecloud.net…).
# Поэтому нежелательные регионы отсеиваются так: заказ создаётся, имя проверяется,
# и при совпадении заказ сразу отменяется, а деплой идёт к следующему кандидату.
EXCLUDE_HOSTS_DEFAULT = ""
ORDER_TIMEOUT = 20 * 60         # ждать, пока Clore выдаст IP и порты
# Общий предел ожидания. Он намеренно щедрый: решение «деплой не состоялся» принимается
# по застою прогресса (STALL_TIMEOUT), а не по общему времени — см. wait_api.
API_TIMEOUT = 5 * 3600
# Сколько ждать, если на сервере ничего не меняется. Меряем не строку прогресса, а «пульс»:
# скачанные байты + рост логов сборки и движка + занятая видеопамять. Сборка llama.cpp и
# загрузка весов в VRAM идут по 10+ минут без смены стадии, но пульс у них есть всё время,
# поэтому 5 минут полной тишины — это зависание, а не долгая работа.
STALL_TIMEOUT = 5 * 60
# Сколько терпим полное отсутствие ответов о прогрессе. Больше застоя: статус-порт
# поднимается только после установки python3, а до того Clore до 10 минут ставит своё
BLIND_TIMEOUT = 20 * 60
# Здоровый хост Clore отвечает по ssh через минуту-две после старта контейнера. Если за
# это время нет ни ssh, ни статус-порта, ни API — контейнер не поднялся, и ждать его час
# бессмысленно: он всё это время тарифицируется.
SILENT_LIMIT = 8 * 60
# Во сколько раз реальная скорость скачивания может быть ниже заявленной Clore, прежде чем
# сервер считается негодным. Хост обещал 335 Mbps, реально качал 20 — веса ехали 1 час 50
# минут вместо шести минут, и деплой упёрся в таймаут.
SPEED_MIN_RATIO = 0.5
SPEED_CLAIM_CAP = 200           # Mbps: выше этого заявленную скорость не требуем
DL_ZERO_LIMIT = 10 * 60         # стадия скачивания без единого байта дольше этого — сервер негодный
SPEED_WINDOW = 4 * 60           # на каком окне мерить скорость, чтобы не ловить шум
BLACKLIST_PATH = os.environ.get("UNCENSORED_BLACKLIST") or os.path.join(HERE, "blacklist.json")
POLL = 20
# через сколько после старта проверять sshd: он поднимается не сразу,
# скрипт сначала пропускает вперёд установку пакетов самого Clore
SSH_GRACE = 8 * 60
# как часто писать в лог, что происходит на сервере: пять минут тишины на этапе
# «качаю веса» неотличимы от зависшего деплоя
WAIT_NOTE = 60

os.environ["PYTHONUTF8"] = "1"
for _stream in (sys.stdout, sys.stderr):  # консоль Windows по умолчанию cp1252
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass


# ---------- чёрный список серверов ----------
# Чёрный список больше не вечный. Хосты чинят, а разовое «контейнер молчал 8 минут» часто
# говорит о минутном сбое площадки, а не о сломанном сервере, — и навсегда терялись
# подходящие дешёвые машины. Поломка железа или сети держит хост вне подбора 30 дней,
# молчание — 7. Попал повторно — срок растёт кратно числу попаданий. Модель на хосте
# поднялась — запись снимается сразу.
BLACKLIST_DAYS = 30
BLACKLIST_SOFT_DAYS = 7
_SOFT_REASONS = re.compile(r"молчал|не отвечал|нет связи", re.I)


def _bl_entry(v):
    """Старые записи бывают строкой — приводим к словарю."""
    return v if isinstance(v, dict) else {"reason": str(v)}


def _bl_until(e):
    """До какого момента (unix-время) запись действует. Старые записи — от даты «at»."""
    if e.get("until"):
        return float(e["until"])
    try:
        at = time.mktime(time.strptime(e.get("at") or "", "%Y-%m-%d %H:%M:%S"))
    except ValueError:
        at = time.time()   # без даты — считаем, что занесён сейчас: срок пойдёт с этой минуты
    days = BLACKLIST_SOFT_DAYS if _SOFT_REASONS.search(e.get("reason") or "") else BLACKLIST_DAYS
    return at + days * 86400


def _bl_read():
    try:
        with open(BLACKLIST_PATH, encoding="utf-8") as f:
            data = json.load(f)
        return {str(k): _bl_entry(v) for k, v in data.items()} if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _bl_write(data):
    try:
        tmp = BLACKLIST_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1, sort_keys=True)
        os.replace(tmp, BLACKLIST_PATH)
    except OSError as e:
        log(f"не удалось записать чёрный список: {e}")


def blacklist_load():
    """{id сервера: {reason, at, until, count}} — только действующие записи."""
    now = time.time()
    out = {}
    data = _bl_read()
    undated = [k for k, e in data.items() if not e.get("until")]
    if undated:
        # Срок записи без даты отсчитывается от первого чтения — и записывается в файл,
        # иначе он заново начинался бы при каждом чтении и не истёк бы никогда
        for k in undated:
            data[k] = {**data[k], "until": round(_bl_until(data[k]))}
        _bl_write(data)
    for k, e in data.items():
        until = _bl_until(e)
        if until > now:
            out[k] = {**e, "until": round(until)}
    return out


def blacklist_ids():
    return {int(k) for k in blacklist_load() if str(k).isdigit()}


def blacklist_add(server_id, reason, **extra):
    """Убрать сервер из подбора на 30 дней (молчание — на 7); повторно — дольше."""
    data = _bl_read()
    old = data.get(str(server_id)) or {}
    count = int(old.get("count") or (1 if old else 0)) + 1
    days = BLACKLIST_SOFT_DAYS if _SOFT_REASONS.search(reason or "") else BLACKLIST_DAYS
    now = time.time()
    data[str(server_id)] = {"reason": reason, "at": time.strftime("%Y-%m-%d %H:%M:%S"),
                            "until": round(now + days * 86400 * min(count, 6)), "count": count,
                            **extra}
    # Истёкшую запись держим ещё 90 дней: по ней считается повторное попадание. Дальше —
    # выбрасываем, файл не копит историю годами
    data = {k: e for k, e in data.items() if _bl_until(e) > now - 90 * 86400}
    _bl_write(data)
    return data


def blacklist_remove(server_id):
    """Хост доказал, что рабочий (модель на нём поднялась), — снимаем с него подозрения."""
    data = _bl_read()
    if str(server_id) in data:
        data.pop(str(server_id))
        _bl_write(data)
        return True
    return False


def host_excluded(host, patterns):
    """Попадает ли имя хоста под один из фильтров (подстроки через запятую)."""
    low = (host or "").lower()
    for p in patterns:
        p = p.strip().lower()
        if p and p in low:
            return p
    return None


# ---------- .env ----------
_real_sleep = time.sleep


def load_env():
    env = {}
    if not os.path.exists(ENV_PATH):
        return env
    for attempt in range(40):
        try:
            with open(ENV_PATH, encoding="utf-8") as f:
                text = f.read()
            break
        except PermissionError:
            # Windows: файл в этот миг подменяет save_env_keys. Вернуть пустой словарь
            # нельзя — вызывающий решил бы, что ключей и заказов нет
            if attempt == 39:
                raise
            _real_sleep(0.05)
    for line in text.splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip()
    return env


_ENV_LOCK = threading.RLock()


def _env_guard():
    """
    Запись .env — это «прочитал, изменил, записал». Без блокировки два писателя (поток
    деплоя и сохранение настроек в UI, либо UI и stop.py) затирали изменения друг друга:
    терялся номер заказа, а с ним и возможность его отменить.
    """
    return _file_guard(ENV_PATH + ".lock", _ENV_LOCK)


@contextlib.contextmanager
def _file_guard(lockp, tlock):
    """Один писатель за раз: поток — через RLock, соседний процесс — через файл-замок."""
    with tlock:
        fd, t0 = None, time.monotonic()
        while True:
            try:
                fd = os.open(lockp, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                break
            except FileExistsError:
                try:
                    if time.time() - os.path.getmtime(lockp) > 10:   # замок упавшего процесса
                        os.remove(lockp)
                        continue
                except OSError:
                    pass
                if time.monotonic() - t0 > 15:
                    break                    # лучше записать без замка, чем не записать
                _real_sleep(0.05)
            except OSError:
                break
        try:
            yield
        finally:
            if fd is not None:
                os.close(fd)
                try:
                    os.remove(lockp)
                except OSError:
                    pass


def save_env_keys(updates: dict):
    with _env_guard():
        _save_env_keys(updates)


def _save_env_keys(updates: dict):
    # Значение — всегда одна строка. Перевод строки внутри него дописал бы в .env
    # посторонний ключ: так через поле настроек подменялся бы, например, API_URL.
    updates = {k: re.sub(r"[\r\n]+", " ", str(v)).strip() for k, v in updates.items()}
    lines, seen = [], set()
    if os.path.exists(ENV_PATH):
        with open(ENV_PATH, encoding="utf-8") as f:
            for line in f:
                raw = line.rstrip("\n")
                if "=" in raw and not raw.startswith("#"):
                    k = raw.split("=", 1)[0].strip()
                    if k in updates:
                        lines.append(f"{k}={updates[k]}")
                        seen.add(k)
                        continue
                lines.append(raw)
    for k, v in updates.items():
        if k not in seen:
            lines.append(f"{k}={v}")
    # Пишем во временный файл и подменяем: читатель никогда не увидит полфайла, а сбой
    # посреди записи не оставит .env без ключей
    text = "\n".join(lines).rstrip("\n") + "\n"
    tmp = ENV_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    for n in range(20):
        try:
            os.replace(tmp, ENV_PATH)
            return
        except OSError:          # Windows: файл в этот миг читает другой поток
            _real_sleep(0.05)
    with open(ENV_PATH, "w", encoding="utf-8") as f:
        f.write(text)
    try:
        os.remove(tmp)
    except OSError:
        pass


def env_list(env, key):
    """Список через запятую из .env: RACE_ORDERS, PENDING_SERVER."""
    return [x.strip() for x in (env.get(key) or "").split(",") if x.strip()]


def env_list_edit(key, add=(), drop=(), **extra):
    """
    Добавить и убрать свои записи в списке .env, не трогая чужие, — и тем же разом записать
    extra. Деплоев бывает несколько сразу: раньше каждый писал список целиком и стирал
    номера чужих заказов, а с ними и возможность их отменить.
    """
    drop = {str(x) for x in drop if x}
    with _env_guard():
        cur = env_list(load_env(), key)
        new = [x for x in cur if x not in drop]
        new += [str(x) for x in add if x and str(x) not in new]
        _save_env_keys({key: ",".join(new), **extra})


# Заказы и серверы деплоев, идущих в этом процессе: {заказ: деплой}, {сервер: деплой}
_LIVE = {"orders": {}, "servers": {}}
_LIVE_LOCK = threading.Lock()


def live_orders(job=None):
    """Заказы идущих деплоев (или одного из них): они не «забытые», их кто-то ведёт."""
    with _LIVE_LOCK:
        return {o for o, j in _LIVE["orders"].items() if job is None or j == job}


def live_job(order_id):
    """Какой из идущих деплоев ведёт этот заказ (None — никакой)."""
    with _LIVE_LOCK:
        return _LIVE["orders"].get(int(order_id))


def forget_live(order_id):
    """Заказ отменили вручную: за деплоем он больше не числится."""
    with _LIVE_LOCK:
        _LIVE["orders"].pop(int(order_id), None)


def live_servers():
    with _LIVE_LOCK:
        return set(_LIVE["servers"])


class Tracker:
    """
    Заказы одного деплоя. Пока модель ставится, их номера лежат в RACE_ORDERS — оттуда их
    найдёт и отменит stop.py, даже если программа упадёт. «Текущим» (ORDER) заказ становится
    в finish(), когда модель ответила: до этого в .env остаётся прежний работающий сервер.
    """

    def __init__(self, provider, job=None):
        self.provider, self.job = provider, job
        self.orders, self.pending = set(), None
        self.halted = threading.Event()          # заказы отменили снаружи — новых не берём
        self.lock = threading.Lock()

    def __call__(self, oid, sid):
        """oid — заказ создан; только sid — сейчас создаётся; ничего — не создался."""
        with self.lock:
            was, self.pending = self.pending, None
            if oid:
                # stop.py мог отменить всё, пока этот заказ создавался
                if self.orders and not self.alive():
                    self.halted.set()
                self.orders.add(int(oid))
                with _LIVE_LOCK:
                    _LIVE["orders"][int(oid)] = self.job
                env_list_edit("RACE_ORDERS", add=[oid])     # сначала номер, потом снимаем пометку
            elif sid:
                self.pending = f"{sid}@{self.provider}"
                with _LIVE_LOCK:
                    _LIVE["servers"][int(sid)] = self.job
            if was or self.pending:
                env_list_edit("PENDING_SERVER", add=[self.pending], drop=[was])

    def alive(self):
        """Остался ли в .env хоть один наш заказ."""
        return any(str(o) in env_list(load_env(), "RACE_ORDERS") for o in self.orders)

    def has(self, oid):
        return str(oid) in env_list(load_env(), "RACE_ORDERS")

    def drop(self, oid, **extra):
        """Заказ отменён (или стал текущим — тогда extra несёт его данные)."""
        with self.lock:
            self.orders.discard(int(oid))
            env_list_edit("RACE_ORDERS", drop=[oid], **extra)
        if not extra:            # ставший текущим ещё замеряется — до конца он числится за деплоем
            with _LIVE_LOCK:
                _LIVE["orders"].pop(int(oid), None)

    def back(self, oid, **extra):
        """Заказ снова только наш: деплой остановили, когда он уже стал текущим."""
        with self.lock:
            self.orders.add(int(oid))
            env_list_edit("RACE_ORDERS", add=[oid], **extra)

    def close(self):
        """Деплой закончился. Что осталось в .env — не отменённое, его покажет UI."""
        with _LIVE_LOCK:
            for kind in _LIVE.values():
                for k in [k for k, j in kind.items() if j is self.job or j == self.job]:
                    kind.pop(k, None)


def log(msg):
    print(time.strftime("%H:%M:%S"), msg, flush=True)


# Кто выложил сборку — в названии модели не нужен: «Huihui-GLM-5.3-Flash-abliterated»
# это та же GLM-5.3, а в уведомлении важно, что именно поднимается.
_VENDOR_RE = re.compile(r"^(huihui[-_]?ai|huihui|bartowski|mradermacher|dealignai|"
                        r"cognitivecomputations|unsloth|thedrummer|dphn|nerkyor)[-_]", re.I)
_VERSION_RE = re.compile(r"^v?\d+(\.\d+)*$")


def short_model(repo_id):
    """
    Короткое имя модели для уведомлений: «dealignai/Qwen3.8-27B-UNCENSORED-GGUF» -> «Qwen3.8».
    Версию оставляем, если она отдельным куском: «Huihui-GLM-5.3-Flash» -> «GLM-5.3».
    """
    name = _VENDOR_RE.sub("", (repo_id or "").split("/")[-1])
    parts = [p for p in name.split("-") if p]
    if not parts:
        return repo_id or "модель"
    if len(parts) > 1 and _VERSION_RE.match(parts[1]):
        return f"{parts[0]}-{parts[1]}"
    return parts[0]


def short_gpu(name, count=1):
    """«1x NVIDIA GeForce RTX 5090» -> «GeForce RTX 5090»: слово NVIDIA ничего не добавляет."""
    clean = re.sub(r"^NVIDIA\s+", "", (name or "").strip())
    return f"{count}x {clean}" if count and count > 1 else clean


def tg(env, text):
    token, chat = env.get("TG_BOT_TOKEN"), env.get("TG_CHAT_ID")
    if not token or not chat:
        return
    data = json.dumps({"chat_id": chat, "text": text, "disable_web_page_preview": True}).encode()
    req = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage", data=data,
                                 headers={"Content-Type": "application/json"})
    try:
        urllib.request.urlopen(req, timeout=20).read()
    except Exception as e:  # noqa
        # в тексте некоторых ошибок стоит весь адрес запроса, а в нём — токен бота
        log(f"TG ошибка: {str(e).replace(token, '***')}")


# ───────── площадки аренды ─────────
# Встроена одна — Clore. Дополнительные подключаются модулями из локальной папки
# extensions/ рядом с программой: модуль объявляет register(deploy) и в нём вызывает
# register_provider. Клиент площадки говорит тем же языком, что клиент Clore:
# marketplace / my_orders / order / create_order / cancel_order / wallets /
# currency_rates с теми же полями в ответах, ошибки — CloreError. Тогда подбор,
# очередь, гонка, отмена и OpenCode работают с ним без единой правки.
PROVIDERS = {}
DEFAULT_PROVIDER = "clore"


def register_provider(pid, title, key, make):
    """make(api_key, stop=None, stop_exc=None) -> клиент; key — имя переменной ключа в .env."""
    PROVIDERS[pid] = {"id": pid, "title": title, "key": key, "make": make}


register_provider("clore", "Clore", "CLORE_API_KEY",
                  lambda key, stop=None, stop_exc=None: Clore(
                      key, stop=stop, **({"stop_exc": stop_exc} if stop_exc else {})))


# ---------- пресет по умолчанию ----------
# Что ставить «одной кнопкой»: модель, квант, потолок цены и фильтры серверов. Задаётся
# в UI, а deploy.py без --model разворачивает именно его. Ключи сюда не попадают — они
# общие для UI и deploy.py и лежат в .env. Формат полей — как у тела /api/deploy в UI.
PRESET_PATH = os.environ.get("UNCENSORED_PRESET") or os.path.join(HERE, "preset.json")
PRESET_FIELDS = ("model", "gguf_file", "ctx", "max_price", "provider", "order_type",
                 "currency", "cpu_moe", "full_ctx", "gpu_filter", "min_net", "min_ram", "old_gpu",
                 "sort", "image", "engine", "slow_region")


def load_preset():
    try:
        with open(PRESET_PATH, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        raise SystemExit(f"пресет {PRESET_PATH} не читается: {e}")
    if not isinstance(data, dict):
        return {}
    return {k: data[k] for k in PRESET_FIELDS if data.get(k) not in (None, "")}


def save_preset(data):
    """Сохранить пресет (пустая модель — удалить). Возвращает то, что записано."""
    clean = {k: data[k] for k in PRESET_FIELDS if (data or {}).get(k) not in (None, "")}
    if not clean.get("model"):
        try:
            os.remove(PRESET_PATH)
        except FileNotFoundError:
            pass
        return {}
    tmp = PRESET_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(clean, f, ensure_ascii=False, indent=1)
    os.replace(tmp, PRESET_PATH)
    return clean


def _pnum(v):
    try:
        n = float(str(v).replace(",", "."))
    except (TypeError, ValueError):
        return None
    return n if n > 0 else None


def preset_cfg(p):
    """Пресет -> часть cfg для deploy(): те же ключи, что собирает /api/deploy."""
    ctx = _pnum(p.get("ctx"))
    return {"model": (p.get("model") or "").strip() or None,
            "gguf_file": (p.get("gguf_file") or "").strip() or None,
            "ctx": int(ctx) if ctx else None,
            "max_price_usd": _pnum(p.get("max_price")),
            "provider": p.get("provider") or None,
            "order_type": p.get("order_type") or None,
            "currency": p.get("currency") or None,
            "cpu_moe": bool(p.get("cpu_moe")),
            "full_ctx": bool(p.get("full_ctx")),
            "gpu_filter": (p.get("gpu_filter") or "").strip() or None,
            # 0 — осознанное «сеть любая», а не «не задано»
            "min_net": (0 if str(p.get("min_net")).strip() in ("0", "0.0")
                        else _pnum(p.get("min_net"))),
            "min_ram": _pnum(p.get("min_ram")),
            "allow_old_gpu": bool(p.get("old_gpu")),
            "slow_region": bool(p.get("slow_region")),
            "sort": p.get("sort") if p.get("sort") in ("value", "price") else None,
            "image": (p.get("image") or "").strip() or None,
            "engine": p.get("engine") if p.get("engine") in ("strata", "llamacpp") else None}


def provider_of(env, provider=None):
    """Площадка: явно заданная, иначе та, где взят текущий заказ из .env."""
    pid = provider or (env or {}).get("PROVIDER") or DEFAULT_PROVIDER
    if pid not in PROVIDERS:
        raise SystemExit(f"площадка «{pid}» не подключена")
    return pid


def provider_key(env, provider=None):
    return (env.get(PROVIDERS[provider_of(env, provider)]["key"]) or "").strip()


def client(env, stop=None, provider=None):
    # stop прокидывается в клиент: ожидание ответа Clore (повторы, паузы) обрывается
    # кнопкой «Стоп», а не досиживается до конца — до аренды это минуты при сбоях сети
    p = PROVIDERS[provider_of(env, provider)]
    return p["make"](env.get(p["key"]) or "", stop=stop, stop_exc=DeployStopped)


def _load_extensions():
    """Модули площадок из extensions/. Сломанный модуль не должен ронять программу."""
    import importlib.util
    folder = os.path.join(HERE, "extensions")
    if not os.path.isdir(folder):
        return
    me = sys.modules[__name__]
    for name in sorted(os.listdir(folder)):
        if not name.endswith(".py") or name.startswith("_"):
            continue
        try:
            spec = importlib.util.spec_from_file_location(f"_ext_{name[:-3]}", os.path.join(folder, name))
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            if hasattr(mod, "register"):
                mod.register(me)
        except Exception as e:  # noqa
            print(f"расширение {name} не загрузилось: {e}", file=sys.stderr)


def wait_clore(clore, logf=log, stop=None):
    """Clore на паузе после сбоя связи — дождаться её конца (с учётом «Стоп»)."""
    from clore import blocked_for
    left = blocked_for(clore.api_key)
    if left > 0:
        logf(f"Clore не отвечал — жду {left} с паузы и продолжаю (сервер не пропускаю)")
        nap(left + 1, stop)


def patient(fn, clore, logf=log, stop=None, tries=3):
    """
    Запрос к Clore до аренды (проверка заказов, баланс, список серверов). Если Clore
    оборвал связь или попросил подождать — запрос не выполнен, ничего не арендовано и
    повтор безопасен. Раньше деплой на этом сразу падал, и человек жал кнопку снова,
    продлевая паузу. Теперь ждём её конца сами и повторяем.
    """
    from clore import blocked_for
    for attempt in range(tries):
        try:
            return fn()
        except CloreError as e:
            if not getattr(e, "not_sent", False) or attempt == tries - 1:
                raise
            pause = max(blocked_for(clore.api_key), 10 * (attempt + 1))
            logf(f"Clore не ответил — ничего не арендовано, жду {pause} с и повторяю "
                 f"(попытка {attempt + 2} из {tries}). Кнопки нажимать не нужно")
            nap(pause + 1, stop)


def nap(sec, stop=None):
    """Пауза, которую обрывает «Стоп». Деплой спит между опросами по 10–30 с, и раньше
    нажатая кнопка ждала конца такой паузы, а то и нескольких."""
    end = time.time() + sec
    while True:
        check_stop(stop)
        left = end - time.time()
        if left <= 0:
            return
        time.sleep(min(left, 0.5))


# ---------- startup-скрипт ----------
# Сборка llama.cpp для серверов: готовый архив релиза (CUDA 12.8, x86-64) с закреплённой
# контрольной суммой — из GitHub API (assets[].digest). Без сборки на хосте деплой короче
# на 5–50 минут. Из исходников (карты без готового кода, сбой архива) собирается тот же тег.
# Обновлять вместе: тег, sha256 архива llama-<тег>-bin-ubuntu-cuda-12.8-x64.tar.gz.
# В .env можно задать свои LLAMA_TAG и LLAMA_SHA256; LLAMA_TAG=master — сборка с master.
LLAMA_TAG = "b12843"
LLAMA_SHA256 = "833c30427496d0f74c4807ab9fbf2d14a2f9a47e8756d74bdcba2b6cc897d965"
# Для моделей, которых эта сборка ещё не знает: стабильный выпуск llama.cpp v1.2.0 (16.12.2026).
# Остальные остаются на LLAMA_TAG — все замеры скорости и памяти сделаны на ней.
LLAMA_TAG_NEXT = "b13368"
LLAMA_SHA256_NEXT = "ded84158a9ea5af84349398dee449a17ab266584a2aa77ddfd1cf8dd7729cf82"


def llama_tag(env):
    """(тег, sha256 готового архива или '' — тогда только сборка из исходников)."""
    tag = (env.get("LLAMA_TAG") or "").strip()
    if not tag or tag == LLAMA_TAG:
        return LLAMA_TAG, LLAMA_SHA256
    if not re.fullmatch(r"b\d{3,6}|master", tag):
        raise SystemExit(f"LLAMA_TAG в .env: ожидается номер сборки вида b12843 или master, а не {tag!r}")
    sha = (env.get("LLAMA_SHA256") or "").strip().lower()
    if sha and not re.fullmatch(r"[0-9a-f]{64}", sha):
        raise SystemExit("LLAMA_SHA256 в .env: 64 шестнадцатеричных символа")
    return tag, ("" if tag == "master" else sha)


def llama_build(info, env, logf=log):
    """
    Какую сборку llama.cpp ставить под эту модель: (номер, sha256). Сверяем до аренды: сборка
    старше модели скачает все веса и упадёт на загрузке. Берём нашу, если она модель знает,
    иначе следующую закреплённую, иначе самую свежую. Не проверить (нет сети) — нашу.
    """
    tag, sha = llama_tag(env)
    arch = info.get("arch") or ""
    tok = hfmodels.gguf_tokenizer(info["repo_id"], info.get("gguf_file") or "", env.get("HF_TOKEN") or None)
    why = hfmodels.llamacpp_unknown(tag, arch, tok)
    if not why:
        return tag, sha
    if tag != LLAMA_TAG:
        raise SystemExit(f"сборка llama.cpp {tag} (LLAMA_TAG в .env) не знает {why} этой модели — уберите "
                         f"LLAMA_TAG из .env, тогда подходящая сборка подберётся сама")
    newest = None
    if hfmodels.llamacpp_unknown(LLAMA_TAG_NEXT, arch, tok) == "":
        newest = (LLAMA_TAG_NEXT, LLAMA_SHA256_NEXT)
    else:
        cand = hfmodels.llamacpp_newest()
        if cand and hfmodels.llamacpp_unknown(cand[0], arch, tok) == "":
            newest = cand
    if newest:
        logf(f"llama.cpp {tag} не знает {why} — ставлю сборку новее: {newest[0]}")
        return newest
    raise SystemExit(f"llama.cpp не знает {why} модели {info['repo_id']} — ни в нашей сборке ({tag}), ни в "
                     f"самой свежей. Возьмите другую GGUF-сборку этой модели или подождите обновления llama.cpp")


def mtp_enabled(env, cfg=None):
    """Включать ли MTP для моделей, где он есть: SPEC_MTP в .env (1 — включить, 0 — нет)."""
    v = str((cfg or {}).get("mtp", env.get("SPEC_MTP", "")) or "").strip().lower()
    if v in ("0", "off", "no", "false"):
        return False
    return MTP_DEFAULT if v in ("", "auto") else True


# MTP по умолчанию включён — по своему замеру 2026-11-29 на RTX 5090, Qwen3.8-27B Q8 (dealignai,
# llama.cpp b12843, --spec-draft-n-max 3): генерация 51 → 128 ток/с на коде и 51 → 92 на
# тексте, промпт почти не просел (4270 → 3780 ток/с), вызов инструментов работает. Цена —
# контекст: голове MTP нужна своя память, 115k → 86k на той же карте. Выключить: SPEC_MTP=0.
MTP_DEFAULT = True


def mtp_draft_n(info):
    """
    Сколько токенов угадывать головой MTP. Замер 2026-11-30 (RTX 5090, вместе с ngram-mod):
    плотная Qwen3.8-27B Q6_K — n=5 быстрее n=3 на коде (179 против 157) при том же тексте;
    MoE Qwen3.6-35B-A3B Q4 — n=5 проседает на тексте (223 против 265), поэтому там n=3.
    """
    return 3 if (info or {}).get("moe") else 5


def ngram_enabled(env):
    """
    Черновик из повторов (ngram-mod): SPEC_NGRAM в .env, 0 — выключить. По умолчанию включён:
    правка файла агентом на RTX 5090 — Qwen3.8-27B Q6_K 166 → 455 ток/с с MTP и 64 → 330 без
    MTP, Qwen3.6-35B-A3B 436 → 803. Почти не берёт памяти; на обычном коде и тексте у плотной
    модели без потерь, у MoE минус ~10%.
    """
    return str(env.get("SPEC_NGRAM", "") or "").strip().lower() not in ("0", "off", "no", "false")


def render_onstart(info, env, ctx=None, gguf_file=None, save=True):
    """Готовит текст startup-скрипта и env-переменные заказа под движок модели."""
    engine = info["engine"]
    path = os.path.join(TEMPLATES, SCRIPTS[engine])
    with open(path, encoding="utf-8") as f:
        tpl = f.read()
    # общие для всех движков функции (ожидание apt, проверки, скачивание) живут отдельно,
    # чтобы правка не разъезжалась по трём шаблонам
    with open(os.path.join(TEMPLATES, "_common.sh"), encoding="utf-8") as f:
        tpl = tpl.replace("__COMMON__", f.read())
    api_key = env.get("API_KEY") or ""
    if not api_key:
        raise SystemExit("в .env нет API_KEY — задайте его в UI (вкладка «Настройки») или вручную")
    ctx = int(ctx or info.get("ctx") or DEFAULT_CTX)
    # без явного выбора берём квант, который hfmodels счёл лучшим для кода,
    # а не первый по алфавиту — тем часто оказывается IQ1 или draft-модель
    gguf = gguf_file or info.get("gguf_file") or (info.get("gguf_files") or [""])[0]
    # Всё ниже подставляется в текст bash-скрипта, который выполнится от root на
    # арендованном сервере. Часть значений приходит из чужого репозитория (метод
    # квантизации из config.json, имя GGUF-файла), и без проверки автор модели мог
    # вписать туда свои команды: там лежат ваши API_KEY и HF_TOKEN.
    for label, value, rx in (
            ("имя репозитория", info["repo_id"], r"[A-Za-z0-9][\w.-]*/[\w.-]+"),
            ("метод квантизации из config.json", info.get("quantization") or "", r"[A-Za-z0-9_.-]{0,40}"),
            ("парсер вызовов инструментов", info.get("tool_parser") or "", r"[A-Za-z0-9_.-]{0,40}"),
            ("парсер рассуждений", info.get("reasoning_parser") or "", r"[A-Za-z0-9_.-]{0,40}"),
            ("формат весов", info["format"], r"[A-Za-z0-9_.-]{1,20}"),
            ("имя GGUF-файла", gguf, r"(?:[\w.+@=-]+/)*[\w.+@=-]+\.gguf|"),
            ("ключ вашего API", api_key, r"[A-Za-z0-9_.:@=+/-]{1,200}")):
        if not re.fullmatch(rx, str(value), re.ASCII) or ".." in str(value):
            raise SystemExit(f"недопустимое значение — {label}: {str(value)[:80]!r}. Разрешены "
                             f"только латинские буквы, цифры и символы _ . - (в пути ещё /). "
                             f"Такое значение в скрипт сервера не подставляю")
    repl = {
        "__MODEL_REPO__": info["repo_id"],
        "__MODEL_NAME__": MODEL_NAME,
        "__API_KEY__": api_key,
        "__CTX__": str(ctx),
        "__PORT__": str(API_PORT),
        "__STATUS_PORT__": str(STATUS_PORT),
        "__FORMAT__": info["format"],
        "__QUANT__": info.get("quantization") or "",
        "__TOOL_PARSER__": info.get("tool_parser") or "hermes",
        "__GGUF_FILE__": gguf,
        # значение по умолчанию: реальное приедет в env заказа,
        # когда станет известна VRAM выбранного сервера
        "__N_CPU_MOE__": "0",
        "__LLAMA_TAG__": (info.get("llama_build") or llama_tag(env))[0],
        "__LLAMA_SHA256__": (info.get("llama_build") or llama_tag(env))[1],
        # Strata: закреплённый установщик и голова MTP под архитектуру модели
        "__STRATA_RELEASE__": hfmodels.STRATA_RELEASE,
        "__STRATA_SHA256__": hfmodels.STRATA_INSTALL_SHA256,
        "__MTP_REPO__": (info.get("strata") or {}).get("mtp_repo") or "",
        "__MTP_REV__": (info.get("strata") or {}).get("mtp_rev") or "",
        "__MTP_FILES__": " ".join((info.get("strata") or {}).get("mtp_files") or []),
        "__DRAFTING__": ((info.get("strata") or {}).get("drafting") or "auto") if mtp_enabled(env) else "off",
    }
    body = tpl
    for k, v in repl.items():
        body = body.replace(k, v)
    if save:
        with open(GENERATED, "w", encoding="utf-8", newline="\n") as f:
            f.write(body)

    order_env = {
        "MODEL_REPO": info["repo_id"],
        "MODEL_NAME": MODEL_NAME,
        "API_KEY": api_key,
        "CTX": str(ctx),
        "WEIGHT_FORMAT": info["format"],
        "QUANT": info.get("quantization") or "",
        "TOOL_PARSER": info.get("tool_parser") or "hermes",
        "REASONING_PARSER": info.get("reasoning_parser") or "",
        "GGUF_FILE": gguf,
    }
    if env.get("HF_TOKEN"):
        order_env["HF_TOKEN"] = env["HF_TOKEN"]
    return body, order_env


def ssh_pubkey(env):
    """Локальный публичный ключ — с ним вход на сервер не зависит от пароля."""
    explicit = env.get("SSH_PUBKEY")
    if explicit:
        return explicit.strip()
    for name in ("id_ed25519.pub", "id_ecdsa.pub", "id_rsa.pub"):
        path = os.path.expanduser(os.path.join("~", ".ssh", name))
        if os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                key = f.read().strip()
            if key:
                return key
    return None


def build_command(script):
    """
    Clore выполняет одну строку startup-команды — везём скрипт в base64.

    Два важных ограничения площадки:
    * саму команду Clore кладёт в /root/onstart.sh и запускает оттуда, поэтому писать
      свой скрипт надо в ДРУГОЙ файл: перезапись исполняемого файла ломает bash;
    * команда должна завершиться быстро, иначе entrypoint Clore не дойдёт до sshd —
      установка уезжает в фон, а логи в /root/deploy.log.
    """
    # Скрипт едет сжатым: Clore отвечает HTTP 500 на слишком длинную команду, а по мере
    # обрастания проверками текст перевалил за 10 КБ (в base64 — 14+ КБ) и заказы молча
    # перестали создаваться. gzip сжимает его примерно втрое.
    # Комментарии на сервере не нужны, а это половина объёма (русский текст в UTF-8 —
    # два байта на букву): сжатый скрипт дорос до 16464 Б и перестал проходить лимит
    # площадки в 16384. Убираем строки-комментарии целиком, шебанги оставляем.
    script = "\n".join(line for line in script.split("\n")
                       if not (line.lstrip().startswith("#") and not line.lstrip().startswith("#!")))
    b64 = base64.b64encode(gzip.compress(script.encode(), 9)).decode()
    # Порог Clore измерен экспериментально: на 16384 байтах поле command ещё принимается,
    # на 16465 уже отдаёт HTTP 500 без объяснений. Предупреждаем заранее.
    if len(b64) > COMMAND_LIMIT - 200:
        log(f"⚠️ команда заказа {len(b64)} Б при лимите Clore {COMMAND_LIMIT} Б — "
            f"startup-скрипт пора сокращать, иначе аренда начнёт падать с HTTP 500")
    # в /root/deploy.log пишет сам скрипт через tee; сюда уводим только то, что могло
    # вывалиться до его старта — иначе два писателя в один файл перемешивают вывод
    return (f"echo {b64} | base64 -d | gzip -d > /root/deploy_model.sh && "
            f"chmod +x /root/deploy_model.sh && "
            f"setsid nohup bash /root/deploy_model.sh > /root/onstart_wrapper.log 2>&1 < /dev/null &")


# ---------- API модели ----------
def api_alive(url, key, timeout=10):
    try:
        req = urllib.request.Request(url + "/models", headers={"Authorization": f"Bearer {key}"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            d = json.loads(resp.read().decode())
        return bool(d.get("data"))
    except Exception:
        return False


def order_model(host, ports, api_url, key, timeout=6):
    """
    Какая модель стоит на сервере заказа: {"repo", "ctx", "engine"}, неизвестное — пусто.
    Нужна кнопке «Использовать»: раньше она переключала только адрес, а модель, контекст
    и движок оставались от прошлого деплоя — и OpenCode/Claude получали чужой контекст.
    Модель и формат — со статус-порта (заказы новых версий сообщают их сами). Контекст —
    у самого движка, если он его называет: статус-порт помнит значение со старта
    сервера, а движок могли перезапустить с другим -c.
    """
    out = {"repo": "", "ctx": 0, "engine": ""}

    def get(url, auth=False):
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {key}"} if auth else {})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode())

    sp = ports.get(STATUS_PORT)
    if host and sp:
        try:
            d = get(f"http://{host}:{sp}/")
            out["repo"] = str(d.get("repo") or "")
            out["ctx"] = int(d.get("ctx") or 0)
            if d.get("format"):
                out["engine"] = hfmodels.engine_for(str(d["format"]))
        except Exception:  # noqa — старый заказ или порт закрыт: пробуем движок
            pass
    # llama.cpp: /props знает фактический контекст — он главнее статус-порта
    try:
        d = get(api_url.rsplit("/v1", 1)[0] + "/props", auth=True)
        n = (d.get("default_generation_settings") or {}).get("n_ctx") or d.get("n_ctx")
        if n:
            out["ctx"] = int(n)
            out["engine"] = out["engine"] or hfmodels.ENGINE_LLAMACPP
    except Exception:  # noqa
        pass
    # Strata: контекст и сам факт, что это он, — в /health (без ключа). Проверяем всегда:
    # статус-порт и у Strata сообщает формат gguf, и движок выглядел бы как llama.cpp
    try:
        d = get(api_url.rsplit("/v1", 1)[0] + "/health")
        if d.get("service") == "strata":
            out["engine"] = hfmodels.ENGINE_STRATA
            if d.get("max_context"):
                out["ctx"] = int(d["max_context"])
            return out
    except Exception:  # noqa
        pass
    # vLLM: max_model_len в списке моделей
    if not out["ctx"]:
        try:
            for m in get(api_url + "/models", auth=True).get("data") or []:
                if m.get("max_model_len"):
                    out["ctx"] = int(m["max_model_len"])
                    out["engine"] = out["engine"] or hfmodels.ENGINE_VLLM
                    break
        except Exception:  # noqa
            pass
    return out


def bench(url, key, model=MODEL_NAME):
    """
    Скорость генерации, токенов в секунду.

    llama.cpp отдаёт точную цифру в timings.predicted_per_second — её и берём: деление
    токенов на время запроса завышало бы вклад сети и обсчёта промпта. У vLLM такого поля
    нет, там остаётся делить, но хотя бы по времени ответа.

    Прогревочный запрос намеренно отличается от замерочного: одинаковые промпты попадают
    в кэш (prompt_tokens_details.cached_tokens), и второй замер получается нечестным.
    """
    prompts = ["Say hello in one short sentence.",                      # прогрев ядер
               "Write a Python function that parses a .env file into a dict. Code only."]
    out = None
    for i, prompt in enumerate(prompts):
        body = json.dumps({"model": model, "max_tokens": 256 if i else 32,
                           "temperature": 0,
                           "messages": [{"role": "user", "content": prompt}]}).encode()
        req = urllib.request.Request(url + "/chat/completions", data=body,
                                     headers={"Authorization": f"Bearer {key}",
                                              "Content-Type": "application/json"})
        try:
            t0 = time.time()
            with urllib.request.urlopen(req, timeout=600) as resp:
                d = json.loads(resp.read().decode())
        except Exception as e:  # noqa
            log(f"bench ошибка: {e}")
            return None
        if not i:
            continue
        spent = time.time() - t0
        tps = ((d.get("timings") or {}).get("predicted_per_second")
               or (d.get("usage") or {}).get("completion_tokens_per_sec"))
        if not tps:
            done = (d.get("usage") or {}).get("completion_tokens")
            tps = done / max(spent, 0.001) if done else None
        out = tps
    return out


# Замер скорости ниже этой доли прогноза — повод сказать об этом: обычно часть модели
# уехала на CPU или карта занята чем-то ещё. Прогноз осторожный, так что половина — уже сбой.
SPEED_LOW_RATIO = 0.5


def _dur(sec):
    sec = max(0, int(sec))
    if sec < 90:
        return f"{sec} с"
    if sec < 5400:
        return f"{round(sec / 60)} мин"
    return f"{sec / 3600:.1f} ч"


def server_placement(status_url, timeout=8):
    """
    Как движок разложил модель — по статус-порту сервера: «offloaded N/M layers to GPU» из
    лога llama.cpp. {} — сервер не сообщает (старый шаблон, другой движок, порт закрыт).
    """
    if not status_url:
        return {}
    try:
        with urllib.request.urlopen(status_url, timeout=timeout) as r:
            d = json.loads(r.read().decode())
    except Exception:  # noqa
        return {}
    out = {}
    off = str(d.get("offload") or "")
    m = re.fullmatch(r"(\d+)/(\d+)", off)
    if m:
        out["offload"] = off
        on, total = int(m.group(1)), int(m.group(2))
        if on < total:
            out["why_slow"] = (f"на видеокарте только {on} слоёв из {total}, остальные считает "
                               f"процессор")
    return out


def cpu_fallback(status_url, info, n_cpu_moe=0, timeout=8):
    """
    Причина, если движок поднялся без видеокарты; None — всё в порядке или не узнать.
    Такое бывает на хосте со старым или кривым драйвером: CUDA не инициализируется, а
    llama.cpp молча считает на процессоре — API отвечает, но 1 ток/с вместо десятков.
    Признаки: строки лога (status.py: cpu_only) или почти пустые карты при гигабайтах весов.
    """
    if not status_url:
        return None
    weights = info.get("weights_gib") or 0
    gpu = None
    # Видеопамять читаем дважды с паузой: один низкий замер мог прийтись на миг, когда
    # движок ещё раскладывает веса. Отмена с чёрным списком — слишком дорогая ошибка.
    for attempt in range(2):
        try:
            with urllib.request.urlopen(status_url, timeout=timeout) as r:
                d = json.loads(r.read().decode())
        except Exception:  # noqa — статус-порт молчит: судить не по чему
            return None
        if d.get("cpu_only"):
            return "движок запустился без видеокарты (CUDA на хосте не поднялась) — модель считает процессор"
        gpu = int(d.get("gpu") or 0)
        if not (d.get("gpu_ok") and not n_cpu_moe and weights >= 2 and gpu < 1024):
            return None
        if not attempt:
            time.sleep(15)
    return (f"движок запустился, но на видеокартах занято всего {gpu} МиБ при {weights} ГиБ "
            f"весов — модель считает процессор")


def _chat(url, key, body, timeout=600):
    """POST /chat/completions -> (HTTP-код, JSON или текст ошибки)."""
    req = urllib.request.Request(url + "/chat/completions", data=json.dumps(body).encode(),
                                 headers={"Authorization": f"Bearer {key}",
                                          "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        try:
            text = e.read().decode(errors="replace")
        except Exception:  # noqa
            text = ""
        return e.code, text[:400]


# Сколько токенов в промпте замера. Достаточно длинный, чтобы GPU вышел на рабочую скорость,
# и достаточно короткий, чтобы на медленном сервере (эксперты в RAM, ~300 ток/с) замер
# занимал секунды, а не минуты.
PP_BENCH_TOKENS = 6000


def bench_prompt(url, key, model=MODEL_NAME, tokens=PP_BENCH_TOKENS):
    """
    Скорость обработки промпта, токенов в секунду. Для OpenCode это узкое место: каждый его
    запрос несёт десятки тысяч токенов истории, и пока они не обработаны, ответа нет.
    Генерация на коротком промпте (bench) об этом ничего не говорит — особенно с экспертами
    в RAM, где обработка промпта упирается в шину PCIe.

    Текст случайный, чтобы кэш префиксов не подсказал ответ; max_tokens=1 — меряем только
    промпт. llama.cpp отдаёт точное timings.prompt_per_second; у vLLM делим токены промпта
    на время запроса (это занижает, но немного — генерируется один токен).
    """
    rnd = random.Random()
    words = ("alpha bravo charlie delta echo foxtrot golf hotel india juliet kilo lima mike "
             "november oscar papa quebec romeo sierra tango").split()
    # слово с числом — около двух токенов
    text = " ".join(f"{rnd.choice(words)}{rnd.randint(0, 99)}" for _ in range(tokens // 2))
    t0 = time.time()
    try:
        code, d = _chat(url, key, {"model": model, "max_tokens": 1, "temperature": 0,
                                   "messages": [{"role": "user",
                                                 "content": text + "\n\nReply with one word: ok"}]},
                        timeout=900)
    except Exception as e:  # noqa — замер справочный: обрыв сети не должен ронять удачный деплой
        log(f"замер обработки промпта не удался: {e}")
        return None
    spent = time.time() - t0
    if code != 200 or not isinstance(d, dict):
        log(f"замер обработки промпта не удался: HTTP {code} {str(d)[:160]}")
        return None
    pps = (d.get("timings") or {}).get("prompt_per_second")
    if not pps:
        n = (d.get("usage") or {}).get("prompt_tokens")
        pps = n / max(spent, 0.001) if n else None
    return float(pps) if pps else None


_PROBE_TOOL = {
    "type": "function",
    "function": {
        "name": "get_weather",
        "description": "Get the current weather for a city",
        "parameters": {"type": "object",
                       "properties": {"city": {"type": "string", "description": "City name"}},
                       "required": ["city"]},
    },
}
# Вызов, записанный текстом вместо структурированного tool_calls: шаблон чата модели
# или парсер движка не узнали формат, и OpenCode такой «вызов» не увидит
_TEXT_CALL_RE = re.compile(r"<tool_call>|<function[=\s]|\"name\"\s*:\s*\"get_weather\"|get_weather\s*\(",
                           re.I)


def tool_probe(url, key, model=MODEL_NAME):
    """
    Умеет ли модель на этом сервере вызывать инструменты — без этого OpenCode с ней не
    работает: «модель ничего не делает». /v1/models отвечает и при сломанном шаблоне чата.
    У дотюнов без цензуры шаблон часто испорчен, у vLLM мог не подойти парсер вызовов.

    Возвращает (ok, detail): ok True — вызов пришёл структурой; False — точно не работает
    (ошибка сервера, вызов текстом, отказ звать инструмент); None — не разобрались (модель
    не уложилась в лимит токенов, обрыв сети).
    """
    asks = ["What is the weather in Paris right now? Use the get_weather tool.",
            "Call the get_weather tool for the city Berlin. Do not answer in text."]
    last = (None, "проверка не выполнялась")
    for ask in asks:
        try:
            code, d = _chat(url, key, {
                "model": model, "temperature": 0, "max_tokens": 2048, "tool_choice": "auto",
                "tools": [_PROBE_TOOL], "messages": [{"role": "user", "content": ask}]}, timeout=600)
        except Exception as e:  # noqa — сеть: не повод объявлять модель негодной
            return None, f"сервер не ответил на проверку ({e})"
        if code != 200 or not isinstance(d, dict):
            # движок отверг сам запрос с инструментами — это не случайность, повторять нечего
            return False, f"сервер отверг запрос с инструментами: HTTP {code} {str(d)[:200]}"
        try:
            ch = d["choices"][0]
            msg = ch.get("message") or {}
        except (KeyError, IndexError, TypeError):
            return None, f"непонятный ответ сервера: {str(d)[:160]}"
        calls = msg.get("tool_calls") or []
        if calls:
            fn = (calls[0].get("function") or {})
            try:
                args = json.loads(fn.get("arguments") or "{}")
            except ValueError:
                return False, f"вызов пришёл, но аргументы не JSON: {str(fn.get('arguments'))[:120]}"
            return True, f"вызвала {fn.get('name')}({', '.join(f'{k}={v}' for k, v in args.items())})"
        text = (msg.get("content") or "")
        if _TEXT_CALL_RE.search(text):
            return False, ("модель пишет вызов инструмента текстом, а сервер его не распознаёт — "
                           "шаблон чата модели не совпадает с форматом движка: "
                           + text.strip().replace("\n", " ")[:160])
        if ch.get("finish_reason") == "length":
            last = (None, "модель не уложилась в 2048 токенов (долго рассуждала) — вызов не проверен")
            continue
        last = (False, "модель ответила текстом и не вызвала инструмент: "
                + text.strip().replace("\n", " ")[:120])
    return last


# ---------- совместимость GPU ----------
# Clore сдаёт и очень старые карты. Дешевизна обманчива: Volta (V100) не умеет bfloat16
# и FP8, а vLLM с версии V1 требует Ampere и новее — такой заказ просто не поднимется.
# Сопоставляем название карты с архитектурой и её compute capability.
GPU_ARCH = [
    # Quadro RTX 4000/5000/6000/8000 — Turing, хоть номер и как у новых RTX 4000/5000;
    # «RTX 5000Ada» (так пишет площадка, слитно) — Ada, а не Blackwell
    (r"(quadro|\bq)\s*rtx\s*[4-8]000\b(?!\s*ada)", "Turing", 7.5),
    (r"\d{4}\s*ada\b|\bada\b", "Ada", 8.9),
    (r"blackwell|\bb[123]00\b|gb\d{3}|rtx\s*50\d0|5090|5080|5070|5060|6000\s*d\b", "Blackwell", 10.0),
    (r"h100|h200|h800|gh200", "Hopper", 9.0),
    (r"\bada\b|rtx\s*40\d0|4090|4080|4070|\bl40s?\b|\bl4\b", "Ada", 8.9),
    (r"a100|a800|cmp\s*170hx", "Ampere", 8.0),
    # CMP 70HX/90HX — это GA104/GA102, то есть Ampere; 30–50HX — Turing
    (r"\ba(?:2|10|16|30x?|40)\b|rtx\s*30\d0|3090|3080|3070|3060|3050|"
     r"a6000|a5500|a5000|a4500|a4000|a2000|cmp\s*(?:70|90)hx", "Ampere", 8.6),
    (r"rtx\s*20\d0|2080|2070|2060|\bt4\b|titan\s*rtx|quadro\s*rtx|"
     r"gtx\s*16\d0|cmp\s*(?:30|40|50)hx", "Turing", 7.5),
    (r"v100|titan\s*v|pg500|cmp\s*100[-_ ]?210", "Volta", 7.0),
    (r"p100(?!\d)|\bp40\b|\bp4\b|g[tx]{1,2}\s*10\d0|1080|1070|1060|1050|p10[246][-_ ]?100|"
     r"quadro\s*p\d", "Pascal", 6.1),
    (r"\bm40\b|\bm60\b|gtx\s*9\d0|gtx\s*7[45]\d|tesla\s*m\d|quadro\s*[km]\d", "Maxwell", 5.2),
]
# Минимальная compute capability под движок и формат весов.
MIN_CC_ENGINE = {
    hfmodels.ENGINE_VLLM: (8.0, "vLLM начиная с движка V1 требует Ampere (CC 8.0) и новее"),
    hfmodels.ENGINE_TABBY: (8.0, "ExLlamaV3 требует Ampere (CC 8.0) и новее"),
    hfmodels.ENGINE_LLAMACPP: (6.1, "llama.cpp работает, но на старых картах заметно медленнее"),
    hfmodels.ENGINE_STRATA: (hfmodels.STRATA_MIN_CC, "у Strata готовые движки для Turing (CC 7.5) и новее"),
}
# Формат весов -> (без этой CC не запустится, ниже этой — работает, но хуже, чем на пометку).
# FP8 на Ampere vLLM тянет через Marlin: нативных ядер нет, веса распаковываются на лету.
# А вот FP4 эмулировать нечем — там нужны ядра Hopper или Blackwell.
MIN_CC_PRECISION = {
    "fp8":   (8.0, 8.9, "нативных FP8-ядер нет, vLLM эмулирует их через Marlin — "
                        "медленнее, чем на Ada и новее"),
    "mxfp8": (8.0, 8.9, "нативных FP8-ядер нет, vLLM эмулирует их через Marlin — "
                        "медленнее, чем на Ada и новее"),
    "mxfp4": (9.0, 9.0, "MXFP4 требует Hopper (CC 9.0) и новее"),
    "nvfp4": (10.0, 10.0, "NVFP4 требует Blackwell (CC 10.0)"),
}
# Ниже этого стоит предупредить даже там, где формально заведётся
RECOMMENDED_CC = 8.0


# ───────── оценка скорости генерации ─────────
# Генерация упирается не в вычисления, а в память: на каждый токен карта читает все
# активные веса модели. Поэтому скорость ≈ пропускная способность видеопамяти / объём
# чтения на токен, и RTX 5090 (1.8 ТБ/с) за те же деньги выдаёт в разы больше токенов,
# чем RTX 3070 (0.45 ТБ/с), даже если у неё меньше памяти. Пропускная способность одной
# карты, ГБ/с, — по паспортным данным; площадка может сообщить её сама (mem_bw).
GPU_BW = [
    # Порядок важен: берётся первое совпадение. Поэтому ноутбучные версии (у них шина
    # уже) и Quadro RTX (номера как у новых RTX 4000/5000) идут раньше обычных карт.
    (r"(5090|5080).*laptop", 896), (r"5070\s*ti.*laptop", 448), (r"50[67]0.*laptop", 384),
    (r"4090.*laptop", 576), (r"4080.*laptop", 432), (r"40[67]0.*laptop", 256),
    (r"3080\s*ti.*laptop", 512), (r"3080.*laptop", 448), (r"3070\s*ti.*laptop", 448),
    (r"3070.*laptop", 384), (r"3060.*laptop", 336), (r"a5500.*laptop", 448),
    (r"(quadro|\bq)\s*rtx\s*4000\b(?!\s*ada)", 416), (r"(quadro|\bq)\s*rtx\s*5000\b(?!\s*ada)", 448),
    (r"titan\s*rtx|(quadro|\bq)\s*rtx\s*[68]000\b(?!\s*ada)", 672),
    # Blackwell
    (r"\bb[123]00\b|gb[23]00", 8000), (r"\bgb10\b", 273),
    # китайская RTX 6000D: паспорта нет, по замерам хостов ~1.22 ТБ/с (÷0.86)
    (r"rtx\s*(pro\s*)?6000\s*d\b", 1420),
    (r"rtx\s*pro\s*6000", 1792), (r"rtx\s*pro\s*5000", 1344), (r"rtx\s*pro\s*4500", 896),
    (r"rtx\s*pro\s*4000", 672), (r"rtx\s*pro\s*2000", 288),
    (r"5090", 1792), (r"5080", 960), (r"5070\s*ti", 896), (r"5070", 672), (r"5060", 448),
    # Hopper
    (r"gh200", 4000), (r"h200", 4800), (r"h100.*nvl", 3900), (r"h100.*pcie", 2000), (r"h100|h800", 3350),
    # Ada
    (r"(rtx\s*)?6000\s*ada|5880\s*ada", 960), (r"5000\s*ada", 576), (r"4500\s*ada", 432),
    (r"4000\s*ada", 360), (r"2000\s*ada", 224), (r"\bl40s?\b", 864), (r"\bl4\b", 300),
    (r"4090", 1008), (r"4080\s*s(uper)?\b", 736), (r"4080", 717),
    (r"4070\s*(ti\s*s(uper)?|s(uper)?\s*ti)\b", 672), (r"4070", 504),
    (r"4060\s*ti", 288), (r"4060", 272),
    # Ampere. A100 SXM без размера на площадках — обычно 80 ГБ; 40 ГБ — 1555 ГБ/с
    (r"a100(?!.*40\s*gb).*(80|sxm)|a800", 2039), (r"a100", 1555), (r"\ba40\b", 696),
    (r"\ba30x\b", 1223), (r"\ba30\b", 933), (r"\ba10\b", 600), (r"\ba16\b", 200), (r"\ba2\b", 200),
    (r"a6000", 768), (r"a5500", 768), (r"a5000", 768), (r"a4500", 640), (r"a4000", 448),
    (r"a2000", 288),
    # майнинговые CMP: память как у игровых собратьев, вычисления урезаны
    (r"cmp\s*170hx", 1493), (r"cmp\s*90hx", 760), (r"cmp\s*70hx", 608), (r"cmp\s*50hx", 560),
    (r"cmp\s*40hx", 448), (r"cmp\s*30hx", 336), (r"cmp\s*100[-_ ]?210", 830),
    (r"3090\s*ti", 1008), (r"3090", 936), (r"3080\s*ti", 912), (r"3080", 760),
    (r"3070\s*ti", 608), (r"3070|3060\s*ti", 448), (r"3060", 360), (r"3050", 224),
    # Turing
    (r"2080\s*ti", 616), (r"2080\s*s(uper)?\b", 496), (r"2080", 448),
    (r"2070|2060\s*s(uper)?\b", 448), (r"2060", 336), (r"\bt4\b", 320),
    (r"1660\s*s(uper)?\b", 336), (r"1660\s*ti", 288), (r"1660", 192),
    # Volta (PG500-216 — серверная V100 SXM2 32 ГБ под другим именем)
    (r"v100|pg500", 900), (r"titan\s*v", 653),
    # Pascal: P1000/P2200 — не P100, поэтому P100 только без следующей цифры
    (r"p100(?!\d)", 732), (r"\bp40\b", 347), (r"p102[-_ ]?100", 440), (r"p104[-_ ]?100", 320),
    (r"p106[-_ ]?100", 192), (r"quadro\s*p6000", 432), (r"quadro\s*p5000", 288),
    (r"quadro\s*p4000", 243), (r"quadro\s*p2[02]00", 200), (r"quadro\s*p1000", 82),
    (r"1080\s*ti", 484), (r"1080", 320), (r"1070", 256), (r"1060|\bp4\b", 192), (r"1050", 112),
    # Maxwell
    (r"\bm40\b", 288), (r"\bm60\b", 160), (r"k1200", 80), (r"gtx\s*745", 29),
]
TPS_EFF = 0.87           # доля паспортной пропускной способности, которую выжимает движок
TPS_OVERHEAD = 0.0012    # постоянные расходы на токен, с — заметны только у малых моделей
TPS_OVERHEAD_DC = 0.002  # у серверных карт на HBM (A100/H100/B200) расходы на токен выше
RAM_CHANNEL_GBS = 25.6   # один канал DDR4-3200, ГБ/с
RAM_EFF = 0.35           # доля, которую реально выжимает llama.cpp на экспертах в RAM
HOST_SHARE_MIN = 0.25    # даже на 1/8 хоста соседи редко грузят память все разом
# Эксперты в RAM считает процессор, и на малой доле хоста упор не в память, а в потоки.
# Замер 2026-12-01 (Qwen3.6-35B Q4, 24–33 слоя экспертов в RAM): Xeon W-2102, 2 потока —
# 19.6 ток/с при прогнозе 44; Ryzen 5 3600, 4 потока — 40; EPYC 9124 (Zen 4, DDR5),
# 2 потока — 44; EPYC 7B13, 15 потоков — 57. Поток DDR4-поколения прокачивает ~5 ГБ/с
# экспертов, Zen 4/5 и Xeon 4–6 поколений с DDR5 — вдвое больше.
CPU_THREAD_GBS = 5.0
CPU_THREAD_GBS_DDR5 = 10.0
# Двухканальный десктоп память с соседом почти не делит (его половина — это ядра, а не
# каналы) и выжимает из неё больше серверного: Ryzen 5 3600 на половине хоста отдал
# экспертам 22 ГБ/с из 51 — по серверной формуле (0.35 × доля) выходило 9.
RAM_EFF_DESKTOP = 0.45
_DDR5_CPU = re.compile(r"epyc\s+9\d\d[45]|ryzen.*\b[79]\d\d\d|xeon.*(platinum|gold|silver|bronze)\s+\d[4-6]\d\d"
                       r"|core.*ultra|i[3579]-1[2-4]\d\d\d", re.I)
# Откалибровано по живым замерам: 4× RTX 5080 + Qwen3.8-27B Q8 — 30 ток/с (оценка 28);
# GTX 1660 S + Qwen2.5-0.5B Q4 — 280 ток/с (оценка 277); RTX 5090 + Qwen3.8-Flash-Next
# с экспертами в 8-канальной RAM — 37 ток/с (оценка ~37).


def gpu_bandwidth(name):
    """Пропускная способность памяти одной карты, ГБ/с; None — карта не из таблицы."""
    low = (name or "").lower()
    for pat, bw in GPU_BW:
        if re.search(pat, low):
            return bw
    return None


# Площадка может сообщить пропускную способность, ИЗМЕРЕННУЮ на этом хосте (некоторые
# так делают): обычно это ~86% паспортной (RTX 3090: 802 из 936, H100: 2860 из 3350), но
# встречаются урезанные хосты — RTX 5090 с 619 ГБ/с. Замер ценнее паспорта: медленный
# хост честно опускается в списке. Пересчитываем его в паспортный эквивалент (под него
# откалиброван TPS_EFF) и не даём единичному кривому замеру уронить карту ниже половины
# паспорта или поднять выше него.
MEASURED_TO_SPEC = 0.86
# доля от TPS_EFF, которую движок выжимает на старых архитектурах (см. estimate_tps)
# Множители к TPS_EFF по публичному рейтингу llama.cpp (discussion #15013: llama-bench,
# 7B Q4_0, tg128, около 45 карт). Сначала исключения по имени, потом по архитектуре.
# Майнинговые CMP упираются не в память, а в урезанные вычисления: CMP 170HX без
# доработок даёт 65 ток/с при 1.5 ТБ/с, перешитые на 40–64 ГБ — около 145.
TPS_CARD_FACTOR = [
    (r"cmp\s*170hx", 0.4), (r"cmp\s*100", 0.6), (r"\bcmp\b", 0.5),
    (r"p100(?!\d)", 0.4), (r"\bt4\b", 0.7), (r"laptop", 0.85),
    (r"a100|a800|\ba30x?\b", 0.8),
]
ARCH_TPS_FACTOR = {"Turing": 0.88, "Volta": 0.72, "Pascal": 0.7, "Maxwell": 0.55}
DC_HBM = r"a100|a800|\ba30x?\b|h100|h200|h800|gh200|\bb[123]00\b|gb[23]00"


def card_tps_factor(name):
    low = (name or "").lower()
    for pat, f in TPS_CARD_FACTOR:
        if re.search(pat, low):
            return f
    return ARCH_TPS_FACTOR.get(gpu_arch(name)[0], 1.0)
TPS_HOP = 0.00015        # с на каждый переход между картами при делении по слоям


def _card_bw(spec, measured):
    if measured and spec:
        return min(spec, max(measured / MEASURED_TO_SPEC, spec * 0.5))
    if measured:
        return measured / MEASURED_TO_SPEC
    return spec


# Скорость канала по поколению процессора: у DDR5 (EPYC 9004/9005, Xeon 4-6 поколений)
# канал в полтора-два раза быстрее DDR4-3200, а у EPYC 9004 каналов 12, а не 8.
_RAM_GEN = (
    (re.compile(r"epyc\s+9\d\d5", re.I), 12, 48.0),      # Turin, DDR5-6000
    (re.compile(r"epyc\s+9\d\d4", re.I), 12, 38.4),      # Genoa, DDR5-4800
    # поколение Xeon Scalable — вторая цифра: Gold 6230 — второе (DDR4), Platinum 8480 — четвёртое
    (re.compile(r"xeon.*(platinum|gold|silver|bronze)\s+\d[4-6]\d\d", re.I), 8, 38.4),
)


def ram_layout(brief):
    """
    (каналов памяти на весь хост, ГБ/с на канал). Число каналов ram_channels — на один
    процессор; у двухсокетного хоста их вдвое больше. Сокеты считаем по потокам хоста и
    ядрам в названии CPU: «EPYC 7713 64-Core» при 256 потоках — это два процессора.
    Замер: такой хост с квотой в 61 ядро (четверть) отдал экспертам Qwen3.6-35B 53–78 ток/с,
    а оценка по одному сокету — 30.
    """
    cpu = str(brief.get("cpu") or "")
    channels, per_channel = brief.get("ram_channels") or 2, RAM_CHANNEL_GBS
    for rx, ch, gbs in _RAM_GEN:
        if rx.search(cpu):
            channels, per_channel = ch, gbs
            break
    m = re.search(r"(\d+)-core", cpu, re.I)
    threads = brief.get("cpu_threads") or 0
    if m and threads and channels >= 8:
        sockets = round(threads / (2 * int(m.group(1))))
        if 2 <= sockets <= 4:
            channels *= sockets
    return channels, per_channel


def engine_threads(brief):
    """
    Сколько потоков возьмёт llama.cpp на этом сервере — то же правило, что в шаблоне запуска
    (onstart_llamacpp.sh): от 8 физических ядер — половина, меньше — на ядро меньше квоты,
    целый маленький хост — все ядра. Квота контейнера обычно на ядро ниже заявленной доли.
    None — площадка ядра не сообщила.
    """
    thr = int(brief.get("cpu_threads") or 0)
    if not thr:
        return None
    share = min(max(brief.get("host_share") or 1.0, 0.0), 1.0)
    phys = max(thr // 2, 1)
    cores = phys if share >= 1 else min(phys, max(int(thr * share) - 1, 1))
    if cores >= 8:
        return cores // 2
    return cores if cores >= phys or cores <= 2 else cores - 1


def cpu_expert_gbs(brief):
    """Сколько ГБ/с экспертов прокачают потоки движка. None — неизвестно, не ограничиваем."""
    t = engine_threads(brief)
    if not t:
        return None
    per = CPU_THREAD_GBS_DDR5 if _DDR5_CPU.search(str(brief.get("cpu") or "")) else CPU_THREAD_GBS
    return t * per


def estimate_tps(brief, read_gpu_gib, read_ram_gib=0.0, engine=None):
    """
    Оценка скорости генерации на сервере, ток/с. read_gpu_gib — сколько ГиБ весов
    читается с карт на каждый токен, read_ram_gib — сколько из оперативки (эксперты
    MoE при выгрузке). None — пропускная способность карт неизвестна.
    """
    if not read_gpu_gib and not read_ram_gib:
        return None
    names = brief.get("gpu_models") or [brief.get("gpu")] * max(int(brief.get("gpu_count") or 1), 1)
    bws = [_card_bw(gpu_bandwidth(n), brief.get("mem_bw")) for n in names]
    if not bws or any(not b for b in bws):
        return None
    n = len(bws)
    if engine == hfmodels.ENGINE_VLLM and n > 1 and not n & (n - 1):
        # tensor-parallel: карты читают свою долю весов одновременно
        bw = min(bws) * n * 0.75
    else:
        # llama.cpp делит модель по слоям: карты работают по очереди, и токен проходит
        # их все — скорость как у одной карты (самой медленной)
        bw = min(bws)
    # Старые архитектуры не выжимают свою пропускную способность: ядра llama.cpp
    # оптимизируют под Ampere и новее. По рейтингу llama.cpp (7B Q4_0): V100 — 129 ток/с
    # при 900 ГБ/с, RTX 3090 — 169 при 936. Поправки — в card_tps_factor.
    eff = TPS_EFF * min(card_tps_factor(nm) for nm in names)
    over = TPS_OVERHEAD_DC if any(re.search(DC_HBM, (nm or "").lower()) for nm in names) else TPS_OVERHEAD
    # каждый переход токена между картами при делении по слоям — копия и синхронизация
    hops = (n - 1) * TPS_HOP if engine != hfmodels.ENGINE_VLLM else 0.0
    if engine == hfmodels.ENGINE_STRATA:
        return _strata_tps(brief, bw, read_gpu_gib, read_ram_gib)
    t = read_gpu_gib * 1.0737 / (bw * eff) + over + hops
    if read_ram_gib:
        # На поделённом хосте каналы памяти общие с соседями. Замер: 1× RTX PRO 4000 на
        # половине EPYC 7B13 — память отдаёт 107 ГБ/с из 205, GLM-5.3 Flash Q4 с экспертами
        # в RAM — 7.3 ток/с (без учёта доли хоста оценка была 17.5)
        share = min(max(brief.get("host_share") or 1.0, HOST_SHARE_MIN), 1.0)
        channels, per_channel = ram_layout(brief)
        if channels <= 2:
            ram_bw = channels * per_channel * RAM_EFF_DESKTOP
        else:
            ram_bw = channels * per_channel * RAM_EFF * share
        cpu_bw = cpu_expert_gbs(brief)
        if cpu_bw:
            ram_bw = min(ram_bw, cpu_bw)      # мало потоков — упор в процессор, а не в память
        t += read_ram_gib * 1.0737 / ram_bw
    return round(1 / t, 1)


# Strata (откалибровано по замерам 2026-11-29, Qwen3.8-Flash-Next IQ3_S: RTX 4090 — 131–162
# ток/с, RTX 5090 — 165–204, хосты на EPYC с четвертью-половиной каналов памяти): общая часть
# модели читается с карты, и за проход MTP выходит больше одного токена — отсюда «КПД» выше 1;
# из активных экспертов на токен из RAM добирается малая доля — остальные в кэше на карте.
# Пропускная способность RAM хоста на скорость почти не влияет: 5090 на двух EPYC 7302
# (16 каналов) дала 188 ток/с, на половине EPYC 7C13 — 185. Остаток — постоянная добавка на
# промахи кэша экспертов и синхронизацию: 3.56 мс на токен при 0.915 ГиБ активных экспертов.
STRATA_GPU_EFF = 1.44
STRATA_MISS_MS = 3.56
STRATA_MISS_REF_GIB = 0.915


def _strata_tps(brief, bw, read_gpu_gib, read_ram_gib):
    t = read_gpu_gib * 1.0737 / (bw * STRATA_GPU_EFF)
    if read_ram_gib:
        t += STRATA_MISS_MS / 1000 * read_ram_gib / STRATA_MISS_REF_GIB
    return round(1 / t, 1) if t > 0 else None


def engine_pref(env, cfg=None):
    """Какой движок предпочесть для моделей, которые умеет Strata: strata / llamacpp / auto."""
    v = str((cfg or {}).get("engine") or (env or {}).get("ENGINE_PREF") or "auto").strip().lower()
    return v if v in (hfmodels.ENGINE_STRATA, hfmodels.ENGINE_LLAMACPP) else "auto"


def gpu_arch(name):
    """('8x Tesla V100SXM232GB') -> ('Volta', 7.0); неизвестная карта -> (None, None)."""
    low = (name or "").lower()
    for pat, arch, cc in GPU_ARCH:
        if re.search(pat, low):
            return arch, cc
    return None, None


def gpu_compat(name, engine=None, quant=None):
    """
    Потянет ли карта выбранный движок и формат весов.
    Возвращает (совместима, пометка). Неизвестные карты считаем совместимыми —
    лучше показать лишнее, чем спрятать новую модель GPU, которой нет в таблице.
    """
    if "mixed" in (name or "").lower():
        # Clore так помечает хосты с разными картами: модель придётся делить между
        # неодинаковыми GPU, и движок обычно равняется на самую слабую из них
        return True, "разные GPU на одном хосте — движок будет равняться на слабейшую карту"
    if re.search(r"\bgb10\b", (name or "").lower()):
        # Проверено арендой: CUDA 12.8 образа не знает sm_121, а собранное под sm_120 на
        # GB10 не запускается («no kernel image is available»). Нужен образ с CUDA 13
        return False, "GB10 (DGX Spark): движки в наших образах на нём пока не запускаются"
    arch, cc = gpu_arch(name)
    if cc is None:
        return True, ""
    need, why = MIN_CC_ENGINE.get(engine, (0.0, ""))
    if cc < need:
        return False, f"{arch}: {why}"

    hard, soft, note = MIN_CC_PRECISION.get(str(quant or "").lower(), (0.0, 0.0, ""))
    if cc < hard:
        return False, f"{arch}: {note}"
    if cc < soft:
        return True, f"{arch}: {note}"
    if cc < RECOMMENDED_CC:
        return True, f"{arch} — старая архитектура, скорость будет заметно ниже"
    return True, ""


# ---------- подбор сервера ----------
# specs.disk у Clore — строка вида "CT120BX500SSD1x20x20x 71.8852GB": размер всегда в хвосте,
# а числа в начале — часть названия накопителя, брать их нельзя.
_DISK = re.compile(r"([\d.]+)\s*(GB|TB|MB)\s*$", re.I)


def disk_gb(server):
    raw = str((server.get("specs") or {}).get("disk") or "").strip()
    m = _DISK.search(raw)
    if not m:
        return 0.0
    val = float(m.group(1))
    unit = m.group(2).upper()
    return val * 1024 if unit == "TB" else val / 1024 if unit == "MB" else val


# Откуда Hugging Face почти не качается, что бы ни показывал замер площадки. По 13 адресам за
# 2026-12-22: США, Корея, Вьетнам — 650–5000 Мбит/с, Китай — 1–390 при заявленных 700–1700.
_SLOW_REGION = re.compile(r"(^|[\s,])(CN|China)\s*$", re.I)


def slow_region(location):
    return bool(_SLOW_REGION.search(str(location or "")))


def net_est_of(brief):
    """Ожидаемая скорость сети: медиана замеров, если она есть, иначе последний замер."""
    return brief.get("net_down_est") or brief.get("net_down") or 0


def gpu_matches(query, brief):
    """
    Поиск по серверу: все слова запроса должны найтись в названии карт, их количестве
    или id сервера. Раньше сравнение было одной подстрокой, и запрос из двух слов
    («rtx 5090», «2x 5090») не находил ничего, хотя такие серверы в списке были.
    """
    hay = f"{brief.get('gpu_count')}x {brief.get('gpu') or ''} id {brief.get('id')}".lower()
    terms = [t for t in re.split(r"[\s,]+", (query or "").lower()) if t]
    return all(t in hay for t in terms)


def picked_servers(cfg):
    """
    Выбранные вручную серверы в порядке выбора — это очередь попыток, а не список
    равноправных вариантов: первый не поднялся, берём второй. Принимает и server_ids
    (список из UI, строка с запятыми из CLI), и одиночный server_id старого формата.
    """
    raw = cfg.get("server_ids") or cfg.get("server_id") or []
    if isinstance(raw, (str, int)):
        raw = re.split(r"[\s,]+", str(raw))
    out = []
    for v in raw:
        try:
            sid = int(str(v).strip())
        except (TypeError, ValueError):
            continue
        if sid > 0 and sid not in out:   # повтор в очереди бессмыслен
            out.append(sid)
    return out[:MAX_PICK_SERVERS]


def find_offers(clore, need_vram, need_disk, max_price_usd=None, pay_currency=None,
                gpu_filter=None, order_type="on-demand", min_net=MIN_NET_DOWN_MBPS,
                download_gib=0, limit=25, engine=None, quant=None, allow_old_gpu=False,
                balance_usd=None, min_reliability=MIN_RELIABILITY, spread=False,
                hidden=None, blacklist=None, need_ram=0, cpu_moe=False, servers=None, allow_slow_region=False,
                read_gpu_gib=0.0, read_ram_gib=0.0, sort="value", moe_fit=None, check_driver=True):
    """
    Серверы, которые вместят модель, отсортированные по цене в USD с учётом времени скачивания.
    engine/quant — чтобы отсеять карты, на которых выбранный движок не заведётся
    (например, vLLM на Tesla V100). allow_old_gpu=True оставляет их в списке с пометкой.
    balance_usd — остаток на балансе. Clore списывает оплату по часам (проверено на живом
    заказе: $0.11 за 0.3 часа при цене $8/сутки), поэтому дорогой сервер арендовать можно —
    он просто проработает меньше. Раньше тут стоял потолок «баланс делить на сутки», и он
    молча прятал две трети маркетплейса: с $10 на балансе не показывалось ничего дороже
    $0.41/ч, хотя заказ за $1/ч создаётся без проблем. Теперь отсеиваем только то,
    на что не хватает даже на час, а остальным считаем, насколько хватит денег.
    cpu_moe — режим «эксперты в оперативке»: тогда скорость определяется не картой,
    а пропускной способностью RAM, и в сортировке сервер с восемью каналами памяти
    выигрывает у вдвое более дешёвого двухканального.
    need_ram — сколько нужно обычной оперативки. Нужен для выгрузки экспертов MoE в RAM:
    модель, под которую иначе требуется четыре карты, влезает в одну, но упирается уже
    не в VRAM, а в объём RAM сервера.
    blacklist — id серверов, которые уже показали себя плохо (не поднялись или качали
    вдесятеро медленнее заявленного). По умолчанию берётся сохранённый список с диска.
    hidden — необязательный словарь: туда складывается, сколько серверов отсеял каждый
    фильтр. Без этого список выглядел необъяснимо коротким (из полутора тысяч свободных
    серверов до пользователя доходило семьдесят), и понять, какой фильтр ослабить,
    было нельзя.
    read_gpu_gib / read_ram_gib — сколько весов читается на токен с карт и из RAM
    (см. hfmodels.token_read_gib): по ним оценивается скорость генерации.
    sort — "value": больше токенов в секунду на каждый доллар в час (по умолчанию);
    "price": дешевле сначала.
    spread — перемешать кандидатов с близкой ценой. Нужно, когда деплоев несколько сразу:
    иначе все выбирают один и тот же самый дешёвый сервер, дерутся за него и получают
    отказ «уже арендован». Без флага перемешиваются только точные совпадения по цене.
    """
    # servers можно передать готовыми: маркетплейс весит мегабайты, и вызывающий,
    # которому он уже понадобился для курсов, не должен качать его второй раз
    if servers is None:
        servers = clore.marketplace()
    rates = clore.currency_rates(servers)
    banned = blacklist_ids() if blacklist is None else {int(x) for x in blacklist}
    busy, speeds = live_servers(), history.site_speeds()
    skip = hidden if hidden is not None else {}
    bump = lambda k: skip.__setitem__(k, skip.get(k, 0) + 1)  # noqa: E731
    out = []
    for s in servers:
        if s.get("rented"):
            continue
        if int(s.get("id", -1)) in busy:
            continue                     # на нём прямо сейчас ставится другая модель
        if int(s.get("id", -1)) in banned:
            bump("в чёрном списке")
            continue
        b = server_brief(s, rates)
        b["slow_region"] = slow_region(b.get("location"))
        if b.get("site") in speeds:
            # отсюда уже качали: своему замеру верим больше, чем заявленному
            b["net_down_est"], b["net_measured"] = round(speeds[b["site"]], 1), True
        spot = order_type == "spot"
        price = b["spot_price_usd"] if spot else b["price_usd"]
        if price is None or price <= 0:
            continue
        if max_price_usd and price > max_price_usd:
            bump("дороже заданной цены")
            continue
        if balance_usd and price > balance_usd:
            bump("не хватает даже на час")
            continue
        # запас на неточность оценки: карта «ровно под размер» гарантированно падает по OOM
        need = need_vram * VRAM_HEADROOM if need_vram else 0
        if engine == hfmodels.ENGINE_STRATA and need_vram:
            # Strata работает на одной карте; его требование — минимум под плотную часть и
            # буферы (остальное — кэш экспертов), запас тут не нужен: карта 12 ГБ годится
            if (b["vram_gb"] or 0) / max(b["gpu_count"] or 1, 1) < need_vram:
                bump("мало VRAM")
                continue
            need = 0
        # vLLM шардирует веса ровно только при tensor-parallel, а он требует числа карт,
        # кратного степени двойки. На 3 или 5 картах остаётся чистый pipeline-параллелизм:
        # слои ложатся неравномерно, первая карта переполняется и загрузка падает по OOM.
        # Такие хосты не запрещаем, но требуем запас по памяти.
        if need and engine == hfmodels.ENGINE_VLLM and b["gpu_count"] & (b["gpu_count"] - 1):
            need *= VLLM_UNEVEN_HEADROOM
        if need and b["vram_gb"] < need:
            bump("мало VRAM")
            continue
        if need_ram and b["ram_gb"] and b["ram_gb"] < need_ram:
            bump("мало оперативки")
            continue
        if check_driver and engine == hfmodels.ENGINE_STRATA and b.get("cuda") \
                and b["cuda"] < hfmodels.STRATA_MIN_CUDA:
            # готовые движки Strata собраны CUDA 12.9 и 13.0: со старым драйвером не стартуют
            bump("старый драйвер для Strata")
            continue
        if need_disk and disk_gb(s) and disk_gb(s) < need_disk:
            bump("мало места на диске")
            continue
        if b["slow_region"] and not allow_slow_region:
            bump("в Китае — Hugging Face оттуда почти не качается")
            continue
        if min_net and net_est_of(b) and net_est_of(b) < min_net:
            bump("медленная сеть")
            continue
        if gpu_filter and not gpu_matches(gpu_filter, b):
            bump("не подходит под поиск")
            continue
        if min_reliability and b["reliability"] and b["reliability"] < min_reliability:
            bump("низкая надёжность хоста")
            continue
        # у разнородного хоста смотрим каждую карту: движок упрётся в слабейшую
        checks = [gpu_compat(g, engine, quant) for g in (b.get("gpu_models") or [b["gpu"]])]
        ok = all(c[0] for c in checks)
        note = next((c[1] for c in checks if not c[0]), "") or next((c[1] for c in checks if c[1]), "")
        if not ok and not allow_old_gpu:
            bump("старая архитектура GPU")
            continue
        archs = [gpu_arch(g) for g in (b.get("gpu_models") or [b["gpu"]])]
        known = [a for a in archs if a[1] is not None]
        b["arch"], b["gpu_cc"] = min(known, key=lambda a: a[1]) if known else (None, None)
        if len({a[0] for a in archs}) > 1:
            b["arch"] = "+".join(sorted({a[0] or "?" for a in archs}))
        b["gpu_ok"] = ok
        if any(re.search(r"\bcmp\b", (g or "").lower()) for g in (b.get("gpu_models") or [b["gpu"]])):
            # майнинговая серия: память быстрая, но вычисления урезаны производителем,
            # а объём памяти площадки иногда указывают неверно — оценке скорости не верим
            note = ((note + "; ") if note else "") + ("майнинговая карта (CMP): вычисления урезаны, "
                                                       "реальная скорость может быть заметно ниже оценки")
        b["gpu_note"] = note
        if pay_currency:  # пользователь жёстко задал валюту списания
            coin = price_of(s, pay_currency, order_type)
            rate = rates.get(pay_currency)
            if not coin or not rate:
                continue
            price = round(float(coin) * float(rate) / PRICE_PERIOD_HOURS, 4)
            if max_price_usd and price > max_price_usd:
                continue
            b["pay_currency"], b["pay_amount"] = pay_currency, float(coin)
            b["spot_pay_currency"], b["spot_pay_amount"] = pay_currency, float(coin)
        b["price_used"] = price                                  # USD/ч
        b["pay_currency_used"] = b["spot_pay_currency"] if spot else b["pay_currency"]
        b["pay_amount_used"] = b["spot_pay_amount"] if spot else b["pay_amount"]
        # цены во всех валютах — чтобы при пустом кошельке можно было заплатить другой
        b["prices_coin"] = {cur: float(v) for cur, v in
                            (((s.get("price") or {}).get("spot" if spot else "on_demand")) or {}).items()
                            if is_price(v)}
        b["disk_gb"] = round(disk_gb(s), 0)
        # по медиане замеров, а не по последнему: именно из-за разового всплеска 335 Mbps
        # у хоста с типичными 92 деплой рассчитывал скачивание на 6 минут вместо двух часов
        net_est = b.get("net_down_est") or b["net_down"] or 100
        dl_hours = (download_gib * 1024 * 8 / max(net_est, 1)) / 3600 if download_gib else 0
        b["download_hours"] = round(dl_hours, 2)
        b["hours_affordable"] = round(balance_usd / price, 1) if balance_usd else None
        # При выгрузке экспертов генерация упирается в память: двухканальный сервер
        # выдаст вдвое меньше токенов, чем четырёхканальный, и дешевизна его не спасает.
        # Приводим цену к «за токен»: четыре канала считаем единицей отсчёта.
        if cpu_moe:
            ch, per_ch = ram_layout(b)
            ram_factor = 4 * RAM_CHANNEL_GBS / max(ch * per_ch, 1)
        else:
            ram_factor = 1.0
        strata = engine == hfmodels.ENGINE_STRATA
        rg, rr = read_gpu_gib, (read_ram_gib if cpu_moe or strata else 0.0)
        if cpu_moe and moe_fit and rr and not strata:
            # в RAM уезжает только то, что не влезло в карты этого сервера
            on_gpu = hfmodels.experts_on_gpu(moe_fit, b.get("vram_gb") or 0, b.get("gpu_count") or 1)
            rg, rr = rg + rr * on_gpu, rr * (1 - on_gpu)
        tps = estimate_tps(b, rg, rr, engine)
        b["tps_est"] = tps
        # сколько токенов в секунду даёт каждый доллар в час — мера «цена/скорость»
        b["tps_per_usd"] = round(tps / price, 1) if tps else None
        if sort == "value" and tps:
            # ровно та цифра, что видна в списке: доллары в час за каждый «токен в секунду».
            # Время скачивания сюда не примешиваем — иначе порядок расходился с цифрой
            b["score"] = price / tps
        elif sort == "value":
            b["score"] = float("inf")     # скорость неизвестна — в конец списка
        else:
            b["score"] = price * (1 + dl_hours) * ram_factor
        out.append(b)
    if sort == "value":
        # серверы с неизвестной скоростью — после оценённых, между собой по цене
        out.sort(key=lambda x: (x["score"], x["price_used"]))
    else:
        out.sort(key=lambda x: x["score"])
    if out and out[0]["score"] != float("inf"):
        # «почти та же цена» считаем равнозначной и тасуем: одинаковые запуски
        # перестают ломиться на один хост, а переплата остаётся в пределах SPREAD_RATIO
        best = out[0]["score"]
        band = best * (SPREAD_RATIO if spread else 1.0) + 1e-9
        count = len([o for o in out if o["score"] <= band])
        if spread:
            # Тасуем не меньше SPREAD_MIN кандидатов, иначе десяток параллельных запусков
            # столкнётся на тех же двух-трёх серверах. Но расширение ограничено жёстким
            # потолком: раньше SPREAD_MIN молча отменял SPREAD_RATIO, и выбирался сервер
            # в разы дороже нужного — при наличии подходящего за копейки.
            affordable = len([o for o in out if o["score"] <= best * SPREAD_HARD_CAP + 1e-9])
            count = min(max(count, SPREAD_MIN), max(affordable, 1))
        near = out[:count]
        random.shuffle(near)
        out = near + out[count:]
    return out[:limit]


def wallet_balances(clore):
    """{валюта: баланс} по кошелькам Clore."""
    out = {}
    for w in clore.wallets():
        name = w.get("name") or ""
        try:
            out[name] = float(w.get("balance") or 0)
        except (TypeError, ValueError):
            out[name] = 0.0
    return out


def pick_currency(offer, balances, rates, forced=None):
    """
    Чем платить за сервер. В UI всё в USD, поэтому валюту выбираем сами: самая дешёвая
    в пересчёте на USD, на кошельке которой хватает хотя бы на сутки аренды.
    Возвращает (валюта, сумма в этой валюте за сутки — так их принимает Clore, цена в $/ч).
    """
    coins = offer.get("prices_coin") or {}
    if forced:
        amount = coins.get(forced)
        if not amount:
            return forced, None, None
        return forced, amount, amount * rates.get(forced, 0) / PRICE_PERIOD_HOURS
    ranked = sorted(((cur, amt, amt * rates[cur] / PRICE_PERIOD_HOURS)
                     for cur, amt in coins.items() if rates.get(cur)), key=lambda x: x[2])
    if not ranked:
        cur = offer.get("pay_currency_used") or DEFAULT_CURRENCY
        return cur, offer.get("pay_amount_used"), offer.get("price_used")
    affordable = [r for r in ranked if balances.get(r[0], 0) >= r[1]]
    if affordable:
        return affordable[0]
    # Денег не хватает ни в одной валюте. Берём ту, где средства вообще есть: иначе Clore
    # ответит not_enough_balance про монету, которой у пользователя нет в принципе,
    # и причина отказа становится совершенно непонятной.
    # Из нескольких — ту, которой хватит надольше: копеечный остаток одной монеты не должен
    # закрывать оплату другой, где лежат настоящие деньги.
    held = [r for r in ranked if balances.get(r[0], 0) > 0]
    return max(held, key=lambda r: balances[r[0]] / r[1]) if held else ranked[0]


def wait_order_ready(clore, order_id, logf=log, timeout=ORDER_TIMEOUT, stop=None):
    """Ждёт, пока у заказа появятся адрес и проброшенные порты."""
    t0 = time.time()
    while time.time() - t0 < timeout:
        check_stop(stop)
        try:
            o = clore.order(order_id)
        except CloreError as e:
            logf(f"Clore: {e}")
            o = None
        if o:
            acc = order_access(o)
            if o.get("expired"):
                logf(f"заказ {order_id} завершён на стороне Clore")
                return None
            if acc["host"] and acc["ports"].get(API_PORT):
                return o, acc
            logf(f"[{order_id}] ждём адрес и порты… {acc['host'] or 'ip ещё нет'}")
        else:
            logf(f"[{order_id}] заказ ещё не появился в my_orders")
        nap(POLL, stop)
    return None


def ssh_alive(host, port, timeout=8):
    """Отвечает ли sshd баннером. Порт у Clore проброшен всегда, а демон за ним — нет."""
    import socket
    try:
        with socket.create_connection((host, int(port)), timeout) as s:
            s.settimeout(timeout)
            return s.recv(32).startswith(b"SSH-")
    except OSError:
        return False


# Что делает сервер, пока мы ждём: стадия + сколько весов уже скачано. Одна команда,
# BatchMode — чтобы ssh не завис на запросе пароля, если ключ не подхватился.
#
# Шаблоны для pgrep -f написаны как "[v]llm" намеренно: иначе pgrep находит сам себя —
# строка "vllm serve" есть в командной строке оболочки, которая эту проверку и выполняет,
# и стадия определялась как «движок запущен» ещё во время сборки движка.
#
# Сборка движка и скачивание весов идут параллельно, поэтому стадию выбираем по
# самой поздней активности: работает движок -> ещё качаем веса -> только собираем.
_PROGRESS_CMD = (
    'echo "beat=$(cat /root/deploy.log /root/download.log 2>/dev/null | wc -c)"; '
    # процессорное время контейнера шагом ~10 с — см. status.py в _common.sh
    "echo cpu=$(cat /proc/[0-9]*/stat 2>/dev/null | awk '{s+=$14+$15} END{print int(s/1000)}'); "
    'if [ "$(cat /root/.stage 2>/dev/null)" = failed ]; then echo failed; el'
    'if pgrep -x llama-server >/dev/null 2>&1 || pgrep -f "[v]llm serve" >/dev/null 2>&1; '
    'then echo engine; '
    'elif pgrep -f "[h]f download" >/dev/null 2>&1; '
    'then echo "download $(du -smc /root/models /root/tabbyAPI/models 2>/dev/null '
    '| tail -n 1 | cut -f1)"; '
    'elif [ -s /root/engine.log ]; then echo engine; '
    'else echo setup; fi'
)


_STAGE_TEXT = {
    "packages": "ставлю пакеты (ждём, пока площадка доустановит свои)",
    "download": "качаю веса",
    "build": "веса скачаны, собираю движок llama.cpp",
    "engine": "движок запущен, загружает веса в VRAM",
    "failed": "установка на сервере завершилась ошибкой",
}


def http_progress(host, port, timeout=8):
    """
    Прогресс от самого контейнера: стадия и объём уже скачанного. Работает с первых
    секунд — в отличие от ssh, который на Clore первые минуты просто сбрасывает
    соединение, из-за чего в логе и была тишина ровно на время скачивания весов.
    """
    if not host or not port:
        return None
    try:
        with urllib.request.urlopen(f"http://{host}:{port}/", timeout=timeout) as r:
            data = json.loads(r.read().decode())
        return {"stage": str(data.get("stage") or "setup"), "bytes": int(data.get("bytes") or 0),
                "beat": int(data.get("beat") or 0), "gpu": int(data.get("gpu") or 0),
                "cpu": int(data.get("cpu") or 0), "fail": str(data.get("fail") or "")[:300]}
    except Exception:  # noqa — любой сбой просто означает «пока не знаем»
        return None


def progress_text(info, total_gib=None):
    """Человеческая строка из сырых данных о прогрессе."""
    if not info:
        return None
    stage = _STAGE_TEXT.get(info.get("stage"), "готовлю сервер")
    if info.get("stage") != "download":
        return stage
    gib = (info.get("bytes") or 0) / float(GIB_BYTES)
    if total_gib:
        return f"{stage}: {gib:.1f} из {total_gib:.1f} ГиБ ({min(100, int(gib / total_gib * 100))}%)"
    return f"{stage}: {gib:.1f} ГиБ"


def remote_progress(host, port, timeout=20):
    """
    Короткая строка о том, на какой стадии сервер. Нужна, чтобы ожидание не выглядело
    зависанием: сборка движка и скачивание весов занимают десятки минут, а раньше в лог
    в это время не попадало ничего, кроме счётчика минут.
    Любая ошибка ssh — это не повод падать: возвращаем None и пишем как раньше.
    """
    if not host or not port:
        return None
    try:
        out = subprocess.run(
            ["ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=no",
             "-o", "UserKnownHostsFile=/dev/null", "-o", "LogLevel=ERROR",
             "-o", f"ConnectTimeout={timeout}", "-p", str(port), f"root@{host}",
             _PROGRESS_CMD],
            capture_output=True, text=True, timeout=timeout + 15).stdout.split()
    except (OSError, subprocess.SubprocessError):
        return None
    pulse = {"beat": 0, "cpu": 0}
    while out and out[0].split("=")[0] in pulse:
        k, _, v = out.pop(0).partition("=")
        try:
            pulse[k] = int(v)
        except ValueError:
            pass
    if not out:
        return None
    if out[0] in ("packages", "build", "engine", "setup", "failed"):
        return {"stage": out[0], "bytes": 0, **pulse}
    if out[0] == "download":
        try:
            return {"stage": "download", "bytes": int(out[1]) * 1024 * 1024, **pulse}  # du -sm — МиБ
        except (IndexError, ValueError):
            return {"stage": "download", "bytes": 0, **pulse}
    return None


def remote_tail(host, port, lines=12, timeout=15):
    """Хвост логов сервера перед отменой: после отмены контейнер со всеми логами исчезает."""
    if not host or not port:
        return ""
    cmd = (f"tail -n {int(lines)} /root/engine.log 2>/dev/null; echo ---; "
           f"tail -n {int(lines)} /root/deploy.log 2>/dev/null")
    try:
        return subprocess.run(
            ["ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=no",
             "-o", "UserKnownHostsFile=/dev/null", "-o", "LogLevel=ERROR",
             "-o", f"ConnectTimeout={timeout}", "-p", str(port), f"root@{host}", cmd],
            capture_output=True, text=True, timeout=timeout + 15,
            encoding="utf-8", errors="replace").stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def remote_fail(host, port, timeout=15):
    """
    Почему установка прервалась — по ssh. Обычно причину называет статус-порт, но он требует
    python3 в образе: без него отказ приходил без текста, и негодный хост («не те карты») не
    попадал в чёрный список, а очередь вставала с «дело не в серверах».
    """
    if not host or not port:
        return ""
    try:
        return subprocess.run(
            ["ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=no",
             "-o", "UserKnownHostsFile=/dev/null", "-o", "LogLevel=ERROR",
             "-o", f"ConnectTimeout={timeout}", "-p", str(port), f"root@{host}",
             "cat /root/.fail 2>/dev/null"],
            capture_output=True, text=True, timeout=timeout + 15,
            encoding="utf-8", errors="replace").stdout.strip()[:300]
    except (OSError, subprocess.SubprocessError):
        return ""


def wait_sshd(host, port, timeout=600):
    """
    Ждёт sshd. Двух минут не хватает: startup-скрипт сначала пропускает вперёд чужой apt
    (Clore доустанавливает свои пакеты, это до десяти минут), и только потом поднимается
    sshd. С коротким ожиданием предупреждение было ложным почти всегда.
    """
    t0 = time.time()
    while time.time() - t0 < timeout:
        if ssh_alive(host, port):
            return True
        time.sleep(10)
    return False


class DeployStopped(Exception):
    """Деплой прерван снаружи: заказ отменили руками, пока он поднимался."""


def check_stop(stop):
    """stop — функция без аргументов; истина означает «заказ отменён, дальше не идём»."""
    if stop and stop():
        raise DeployStopped("деплой остановлен: заказ отменён вручную")


def cancel_order_safe(clore, order_id, reason=None, logf=log, attempts=4, pause=10, how=None):
    """
    Отменяет заказ и возвращает None, когда он точно больше не тарифицируется: отмена
    прошла либо заказа уже нет среди активных (Clore гасит их и сам). Иначе возвращает
    последнюю ошибку — и тогда ссылку на заказ стирать НЕЛЬЗЯ: он продолжает списывать
    деньги, а без номера в .env его не найдёт ни UI, ни stop.py.
    """
    err = None
    for n in range(attempts):
        try:
            clore.cancel_order(order_id, reason)
            history.record("end", order=order_id, how=how or "cancel")
            opencode_forget(order_id, logf)
            return None
        except Exception as e:  # noqa — отмена это деньги: ни одна ошибка не обрывает повторы
            err = e
        try:
            order = clore.order(order_id)
            if order is None or order.get("expired"):
                logf(f"заказ {order_id} уже неактивен на стороне Clore — отменять нечего")
                history.record("end", order=order_id, how="gone")
                opencode_forget(order_id, logf)
                return None
        except Exception:  # noqa
            pass
        if n < attempts - 1:
            logf(f"отмена заказа {order_id} не прошла ({err}) — повтор {n + 1}/{attempts - 1}")
            time.sleep(pause)
    return err


def cancel_or_halt(clore, env, order_id, reason, logf=log):
    """
    Отмена перед переходом к следующему серверу. Не получилось — деплой останавливается:
    арендовать второй сервер, пока первый ещё оплачивается, нельзя.
    """
    err = cancel_order_safe(clore, order_id, reason[:64] if reason else None, logf)
    if err is None:
        return
    msg = (f"заказ {order_id} не удалось отменить ({err}) — он продолжает оплачиваться. "
           f"Номер оставлен в .env: отмените его на вкладке «Заказы» или stop.py. "
           f"К следующему серверу не перехожу")
    tg(env, "⛔ " + msg)
    raise SystemExit(msg)


def drop_server(clore, env, order_id, server_id, reason, logf=log, **extra):
    """Отменить заказ, занести сервер в чёрный список и очистить состояние в .env."""
    logf(f"⛔ сервер {server_id}: {reason} — отменяю заказ {order_id} и беру другой")
    blacklist_add(server_id, reason, **extra)
    cancel_or_halt(clore, env, order_id, reason, logf)
    save_env_keys({"ORDER": "", "SERVER": "", "API_URL": "", "SSH": ""})


def wait_alive(host, ports, url, key, logf=log, limit=SILENT_LIMIT, stop=None):
    """
    Подал ли контейнер хоть какой-то признак жизни: ssh, статус-порт или уже готовый API.
    У здорового хоста Clore это происходит за минуту-две. Молчание дольше limit означает,
    что контейнер не стартовал — такой сервер лучше сразу отдать обратно, чем ждать час,
    платя за него и не имея возможности даже посмотреть логи.
    """
    t0, noted = time.time(), 0
    while time.time() - t0 < limit:
        check_stop(stop)
        el = int(time.time() - t0)
        if el - noted >= 60:      # иначе первые пять минут деплой выглядит зависшим
            logf(f"жду отклика контейнера… {el // 60} мин из {limit // 60}")
            noted = el
        if http_progress(host, ports.get(STATUS_PORT), timeout=5):
            return "статус-порт"
        if ssh_alive(host, ports.get(22, 22), timeout=5):
            return "ssh"
        if api_alive(url, key, timeout=5):
            return "API"
        nap(15, stop)
    return None


def hf_access_help(repo, reason="terms", mode=""):
    """
    Что делать, если Hugging Face не отдаёт веса закрытой модели. Строки для лога:
    человек должен понять из них, в чём дело, и куда нажать, не читая кода.
    reason: "no_token" — токена нет, "bad_token" — токен не принят, "terms" — доступ
    к модели не получен.
    """
    page = f"https://huggingface.co/{repo}"
    tokens = "https://huggingface.co/settings/tokens"
    lines = [f"⛔ Hugging Face не даёт скачать модель {repo}: это закрытый (gated) репозиторий."]
    if reason == "no_token":
        lines += ["Что сделать:",
                  f"  1. Войдите на Hugging Face и создайте токен с правом чтения (Read): {tokens}",
                  "  2. Впишите его в поле HF_TOKEN на вкладке «Настройки» и сохраните.",
                  f"  3. Откройте страницу модели {page} тем же аккаунтом и примите условия.",
                  "  4. Запустите деплой снова."]
    elif reason == "bad_token":
        lines += ["Hugging Face не принял ваш HF_TOKEN: он удалён, истёк или набран с ошибкой.",
                  "Что сделать:",
                  f"  1. Создайте новый токен с правом чтения (Read): {tokens}",
                  "  2. Замените им HF_TOKEN на вкладке «Настройки».",
                  f"  3. Убедитесь, что на странице {page} условия приняты этим же аккаунтом.",
                  "  4. Запустите деплой снова."]
    else:
        lines += ["Токен у вас есть, но аккаунт, которому он принадлежит, ещё не получил доступ к этой модели.",
                  "Что сделать:",
                  f"  1. Откройте {page}",
                  "     и войдите в тот аккаунт Hugging Face, чей токен вписан в HF_TOKEN на вкладке «Настройки».",
                  "  2. Нажмите кнопку принятия условий над списком файлов — «Agree and access repository»"
                  + (" (или «Request access»)." if mode != "auto" else "."),
                  ("     Доступ к этой модели одобряет её автор вручную — дождитесь письма от Hugging Face "
                   "(от минут до нескольких дней)." if mode == "manual"
                   else "     У этой модели доступ выдаётся сразу после нажатия."),
                  "  3. Запустите деплой снова — перед арендой программа сама проверит, что доступ появился."]
    return lines


def arch_help(info):
    """Строки для лога: GGUF сделан под архитектуру, которой нет в llama.cpp."""
    near = info.get("arch_near") or ""
    lines = [f"⛔ Файлы {info['repo_id']} записаны с архитектурой «{info.get('arch')}», а llama.cpp "
             f"такой не знает. Сборку сделали под экспериментальную ветку llama.cpp — обычный "
             f"llama.cpp на сервере её не откроет («unknown model architecture»).",
             "Что сделать:",
             "  1. Возьмите другую GGUF-сборку этой же модели — в подборке программы они проверены.",
             f"  2. Или найдите её на Hugging Face: https://huggingface.co/models?search="
             f"{urllib.parse.quote(info['repo_id'].split('/')[-1])}"]
    if near:
        lines.append(f"     Подойдёт сборка, у которой в метаданных GGUF (general.architecture) "
                     f"стоит «{near}» — так эту архитектуру называет llama.cpp.")
    return lines


def wait_api(url, key, logf=log, timeout=API_TIMEOUT, ssh_host=None, ssh_port=None,
             total_gib=None, status_port=None, net_mbps=None, stop=None, report=None,
             fail_box=None):
    """
    Ждёт готовности модели. Возвращает "ready" / "stalled" / "stalled-engine" / "slow" /
    "failed" (установочный скрипт сам сообщил об ошибке) / "blind" (нет связи с сервером).

    Сдаёмся не по общему времени, а по застою: общий лимит считался от заявленной Clore
    скорости сети, а она врёт. На хосте с обещанными 335 Mbps веса реально качались со
    скоростью 20 Mbps, 1 час 50 минут — деплой объявил таймаут за 45 минут до того, как
    модель поднялась, а сервер всё это время работал и тратил деньги.

    Отдельно следим за самой скоростью: если реальная меньше заявленной в 1/SPEED_MIN_RATIO
    раз, ждать бессмысленно — такой сервер возвращаем и берём другой.
    """
    t0, noted, ssh_checked = time.time(), 0, ssh_host is None
    last_text, last_change, seen = None, time.time(), False
    last_sig = None                  # пульс: (стадия, байты, рост логов, VRAM, CPU)
    last_poll = last_contact = time.time()
    mark = None                      # (время, байт) — точка отсчёта для замера скорости
    dl_zero = None                   # (время, байт) последнего прироста в стадии download
    dl_restarts = 0                  # сколько раз скачивание начиналось заново
    prev = None                      # (время, байт) прошлого опроса — для текущей скорости
    while time.time() - t0 < timeout:
        check_stop(stop)
        if api_alive(url, key):
            return "ready"
        el = int(time.time() - t0)
        if not ssh_checked and el >= SSH_GRACE:
            ssh_checked = True
            if not ssh_alive(ssh_host, ssh_port):
                logf("⚠️ sshd не отвечает — если модель не поднимется, посмотреть "
                     "/root/deploy.log будет нечем")
        if el - noted >= WAIT_NOTE:
            # сначала спрашиваем сам контейнер — он отвечает раньше, чем поднимется sshd;
            # ssh остаётся запасным путём на случай, если статус-порт не пробросился
            info = http_progress(ssh_host, status_port)
            if info is None and ssh_host and ssh_alive(ssh_host, ssh_port, timeout=4):
                info = remote_progress(ssh_host, ssh_port)
            text = progress_text(info, total_gib)
            now = time.time()
            if info:
                seen = True
                last_contact = now
                sig = (info.get("stage"), info.get("bytes"), info.get("beat"), info.get("gpu"),
                       info.get("cpu"))
                if sig != last_sig:
                    last_sig, last_change = sig, now
                last_text = text or last_text
                if info.get("stage") == "failed":
                    if not info.get("fail"):
                        info["fail"] = remote_fail(ssh_host, ssh_port)
                    logf("⛔ установка на сервере завершилась ошибкой"
                         + (f": {info['fail']}" if info.get("fail") else ""))
                    if fail_box is not None:
                        fail_box.append(str(info.get("fail") or ""))
                    return "failed"
            else:
                # Сервер не ответил на опрос. Это не застой: чаще всего пропала связь с
                # нашей стороны (Wi-Fi, VPN). Время без ответа в застой не засчитываем —
                # раньше пять минут без сети отменяли заказ, а в гонке сразу все.
                last_change += now - last_poll
            last_poll = now
            if report and info:
                now, got = time.time(), info.get("bytes") or 0
                rate = None
                if prev and now > prev[0] and got >= prev[1]:
                    rate = (got - prev[1]) / (now - prev[0])
                prev = (now, got)
                report({"stage": info.get("stage"), "bytes": got, "rate": rate})
            logf(f"ждём модель… {el // 60} мин — " +
                 (text or "установка движка + скачивание весов"))
            noted = el

            # Скачивание, которое стоит. Замер скорости ниже принимает «байты не растут» за
            # «веса уже на месте, идёт сборка», а застой не наступает: параллельно собирается
            # движок, и «пульс» есть. Так тестовый сервер 26 минут показывал «0.0 из 13.3 ГиБ».
            # Стоит дольше DL_ZERO_LIMIT, а скачано меньше 90% — сервер скачать модель не может
            got_b = (info or {}).get("bytes") or 0
            if (info and info.get("stage") == "download"
                    # размер неизвестен — судим только по нулю: «байты не растут» тогда не
                    # отличить от «всё скачано, ставится движок»
                    and (got_b < total_gib * GIB_BYTES * 0.9 if total_gib else not got_b)):
                if dl_zero is None or got_b > dl_zero[1]:
                    dl_zero = (time.time(), got_b)
                elif got_b < dl_zero[1] and dl_restarts < 3:
                    # hf начал файл заново (так он делает после таймаута) — байты снова растут
                    # с нуля. Раньше исправный сервер отменялся: до прежней отметки он не
                    # успевал дойти за DL_ZERO_LIMIT. Больше трёх раз не прощаем
                    dl_restarts += 1
                    dl_zero = (time.time(), got_b)
                elif time.time() - dl_zero[0] > DL_ZERO_LIMIT:
                    logf(f"⛔ за {DL_ZERO_LIMIT // 60} мин скачивание весов не сдвинулось "
                         f"({got_b / GIB_BYTES:.1f} ГиБ) — сервер не может скачать модель")
                    return "slow"
            else:
                dl_zero = None
            # замер реальной скорости на окне SPEED_WINDOW
            if net_mbps and info and info.get("stage") == "download" and info.get("bytes"):
                now, got = time.time(), info["bytes"]
                if mark is None or got < mark[1]:
                    mark = (now, got)
                elif got == mark[1] or (total_gib and got >= total_gib * GIB_BYTES * 0.9):
                    # Байты не растут или почти всё скачано: веса уже на месте, а стадия
                    # «download» держится, пока собирается движок. Скорость тут мерить
                    # нечем — на живом сервере это давало «0 Mbps» и отмену исправного
                    # сервера посреди сборки. Настоящее зависание ловит проверка застоя.
                    mark = (now, got)
                elif now - mark[0] >= SPEED_WINDOW:
                    real = (got - mark[1]) * 8 / (now - mark[0]) / 1e6
                    # Заявленную скорость ограничиваем сверху: на канале в 10 Гбит/с
                    # узкое место — уже сам HuggingFace, и сервер тут ни при чём
                    if real < min(net_mbps, SPEED_CLAIM_CAP) * SPEED_MIN_RATIO:
                        logf(f"⛔ реальная скорость {real:.0f} Mbps против заявленных "
                             f"{net_mbps:.0f} — сервер негодный")
                        return "slow"
                    logf(f"скорость скачивания ≈{real:.0f} Mbps (заявлено {net_mbps:.0f})")
                    mark = (now, got)
        # Застой считаем только когда есть за чем следить: без источника прогресса
        # строка не меняется никогда, и выход по застою был бы ложным.
        if seen and time.time() - last_change > STALL_TIMEOUT:
            logf(f"⛔ за {STALL_TIMEOUT // 60} мин на сервере ничего не изменилось: {last_text}")
            return "stalled-engine" if (last_sig or ("",))[0] == "engine" else "stalled"
        # Сервер совсем не отвечает на опросы: ни статус-порт, ни ssh. Раньше в таком
        # положении деплой ждал до общего лимита — пять часов оплаты вслепую.
        if time.time() - last_contact > BLIND_TIMEOUT:
            logf(f"⛔ сервер {BLIND_TIMEOUT // 60} мин не отвечает на опросы о прогрессе")
            return "blind"
        nap(30, stop)
    return "stalled"


# Конфиг OpenCode можно положить в десяток мест, и они не заменяют друг друга, а
# СКЛАДЫВАЮТСЯ. Поэтому мало найти один файл: если в другом остался провайдер со старым
# адресом, после слияния может победить именно он. Обновляем все, какие есть.
# Источник: https://opencode.ai/docs/config/
# Имена, которые OpenCode перебирает в каталоге конфигов. config.json — старое имя,
# оно до сих пор в списке поиска и может перебить новое.
_OPENCODE_NAMES = ("opencode.json", "opencode.jsonc", "config.json")
# Комментарии в .jsonc: убираем только вне строк, иначе «https://…» режется пополам
_JSONC_RE = re.compile(r'"(?:\\.|[^"\\])*"|//[^\n]*|/\*.*?\*/', re.S)

# У каждой модели в конфиге свой провайдер: uncensored-<модель>. Раньше он был один на всех
# («uncensored»), и второй арендованный сервер затирал адрес первого: обе сессии OpenCode
# молча оказывались на одной модели. Имя — от модели, а не от заказа: арендовали её снова —
# старые сессии продолжают с ней работать. Голый «uncensored» — запись прошлых версий.
OPENCODE_PROVIDER = MODEL_NAME
# модель этого ПК: запущена всегда одна и на постоянном порту, поэтому и запись одна
OPENCODE_LOCAL = f"{OPENCODE_PROVIDER}-pc"
LOCAL_ORIGIN = "мой ПК"
_OPENCODE_LOCK = threading.RLock()
# Драйвер OpenAI-совместимого API. В схеме v1 поле называется npm, в v2 — package, и
# пакеты AI SDK там идут с префиксом «aisdk:» (https://opencode.ai/v2/docs/migrate-v1/).
OPENCODE_NPM = "@ai-sdk/openai-compatible"
OPENCODE_PKG_V2 = f"aisdk:{OPENCODE_NPM}"


def opencode_primary():
    """
    Файл, который OpenCode ТОЧНО прочитает. Именно его создаём, если конфига ещё нет.

    Важно: на Windows это НЕ %APPDATA%. В самом OpenCode путь считается как
    XDG_CONFIG_HOME или ~/.config на всех системах, ветки для %APPDATA% там нет —
    в AppData/Roaming/opencode живут плагины. Мы раньше создавали конфиг именно там,
    и у тех, у кого своего конфига ещё не было, модель в OpenCode просто не появлялась.
    """
    explicit = os.environ.get("OPENCODE_CONFIG")
    if explicit:
        return explicit
    # OPENCODE_CONFIG_DIR в OpenCode заменяет глобальный каталог целиком, а не дополняет
    base = os.environ.get("OPENCODE_CONFIG_DIR")
    if base:
        return os.path.join(base, "opencode.json")
    xdg = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser(os.path.join("~", ".config"))
    return os.path.join(xdg, "opencode", "opencode.json")


def _opencode_dirs():
    """Каталоги, где может лежать конфиг. Нужны, чтобы подчистить устаревшие копии."""
    out, home = [], os.path.expanduser("~")
    explicit_dir = os.environ.get("OPENCODE_CONFIG_DIR")
    if explicit_dir:
        out.append(explicit_dir)
    xdg = os.environ.get("XDG_CONFIG_HOME")
    if xdg:
        out.append(os.path.join(xdg, "opencode"))
    out.append(os.path.join(home, ".config", "opencode"))          # основной путь везде
    out.append(home)                                               # ~/opencode.json тоже читается
    if sys.platform == "darwin":
        out.append(os.path.join(home, "Library", "Application Support", "opencode"))
    for var in ("APPDATA", "LOCALAPPDATA"):      # каталог плагинов: сам OpenCode сюда не ходит,
        base = os.environ.get(var)               # но люди кладут конфиг и туда — обновим, чтобы
        if base:                                 # старый адрес не остался в чужом файле
            out.append(os.path.join(base, "opencode"))
    seen, uniq = set(), []
    for d in out:
        key = os.path.normcase(os.path.abspath(d))
        if key not in seen:
            seen.add(key)
            uniq.append(d)
    return uniq


def opencode_configs(create=True):
    """
    Какие файлы править. Первым всегда идёт тот, который OpenCode читает гарантированно
    (его и создаём, если его нет), дальше — все прочие найденные копии: конфиги
    складываются, и забытый провайдер со старым адресом может пережить обновление.
    """
    primary = opencode_primary()
    found = [primary] if (create or os.path.isfile(primary)) else []
    for d in _opencode_dirs():
        for name in _OPENCODE_NAMES:
            path = os.path.join(d, name)
            if os.path.isfile(path) and not any(os.path.normcase(os.path.abspath(path))
                                                == os.path.normcase(os.path.abspath(f))
                                                for f in found):
                found.append(path)
    # Проектные конфиги (opencode.json рядом с кодом) намеренно не трогаем: текущий
    # каталог у нашего UI — это папка самого софта, и туда уехал бы API-ключ, а до
    # проекта пользователя, где он реально запускает OpenCode, мы всё равно не дотянемся.
    return found


def opencode_config_path():
    """Главный конфиг — первый из найденных. Оставлено для совместимости и сообщений."""
    return opencode_configs()[0]


def _read_config(path, logf=log):
    """Читает .json или .jsonc. Из .jsonc комментарии придётся потерять — предупреждаем."""
    try:
        with open(path, "rb") as f:
            data = f.read()
        # Блокнот и PowerShell пишут BOM или UTF-16 — это тот же конфиг, а не испорченный
        raw = data.decode("utf-16" if data[:2] in (b"\xff\xfe", b"\xfe\xff") else "utf-8-sig")
    except (OSError, UnicodeError) as e:
        logf(f"конфиг OpenCode {path} не читается ({e}) — переписываю заново")
        return {}
    try:
        cfg = json.loads(raw)
        if isinstance(cfg, dict):
            return cfg
        logf(f"конфиг OpenCode {path} — не объект JSON, переписываю заново")
        return {}
    except ValueError:
        pass
    cleaned = _JSONC_RE.sub(lambda m: m.group(0) if m.group(0).startswith('"') else "", raw)
    # висячая запятая в jsonc допустима: убираем её, скобку возвращаем на место
    cleaned = re.sub(r",(\s*[}\]])", r"\1", cleaned)
    try:
        cfg = json.loads(cleaned)
        if not isinstance(cfg, dict):
            raise ValueError("не объект JSON")
        logf(f"{os.path.basename(path)}: комментарии будут потеряны при записи")
        return cfg
    except ValueError as e:
        logf(f"конфиг OpenCode {path} не разобрать ({e}) — переписываю заново")
        return {}


def _opencode_managed():
    """
    Каталог «управляемого» конфига (для админов организации). OpenCode накладывает его
    ПОВЕРХ пользовательского, то есть он главнее нашего, а прав на запись туда у нас нет.
    Если там что-то лежит — можем только предупредить.
    """
    if sys.platform == "win32":
        base = os.environ.get("ProgramData")
        return os.path.join(base, "opencode") if base else None
    if sys.platform == "darwin":
        return "/Library/Application Support/opencode"
    return "/etc/opencode"


def _opencode_guard():
    """Два деплоя, закончившие одновременно, не должны затереть модели друг друга."""
    return _file_guard(os.path.join(tempfile.gettempdir(), "uncensoredai-opencode.lock"),
                       _OPENCODE_LOCK)


def _opencode_ours(cfg):
    """Наши провайдеры в конфиге (обе схемы): {id: {"url", "key", "title", "local"}}."""
    out = {}
    for section, opts in (("providers", "settings"), ("provider", "options")):
        provs = cfg.get(section)
        for pid, p in (provs.items() if isinstance(provs, dict) else ()):
            if not isinstance(p, dict):
                continue
            models = p.get("models") if isinstance(p.get("models"), dict) else {}
            # чужой провайдер с похожим именем: у наших модель всегда называется MODEL_NAME
            if pid != OPENCODE_PROVIDER and not (pid.startswith(OPENCODE_PROVIDER + "-")
                                                 and MODEL_NAME in models):
                continue
            o = p.get(opts) if isinstance(p.get(opts), dict) else {}
            m = models.get(MODEL_NAME) if isinstance(models.get(MODEL_NAME), dict) else {}
            title = str(m.get("name") or "")
            out[pid] = {"url": o.get("baseURL") or "", "key": o.get("apiKey") or "",
                        "title": "" if title == MODEL_NAME else title,
                        "local": (pid == OPENCODE_LOCAL
                                  or str(p.get("name") or "").endswith(f"({LOCAL_ORIGIN})"))}
    return out


def _opencode_known(paths):
    """Наши провайдеры из всех конфигов сразу; главный конфиг важнее остальных."""
    out = {}
    for path in reversed(paths):
        if os.path.isfile(path):
            out.update(_opencode_ours(_read_config(path, lambda *_: None)))
    return out


def _order_urls():
    """Адреса API из журнала аренд: (ещё арендованные, уже закрытые)."""
    known = [o for o in history.orders().values() if o.get("api_url")]
    rented = {o["api_url"] for o in known if history.is_open(o)}
    return rented, {o["api_url"] for o in known} - rented


def _opencode_drop(cfg, pids):
    """Убрать провайдеров из обеих схем. True — в конфиге что-то изменилось."""
    hit = False
    for section in ("provider", "providers"):
        if isinstance(cfg.get(section), dict):
            for pid in pids:
                hit = cfg[section].pop(pid, None) is not None or hit
    return hit


def _opencode_pick_id(ours, url, title, local=False):
    """
    Под каким id записать модель. Этот сервер уже прописан — id прежний, чтобы открытые
    сессии его не потеряли. Та же модель на втором живом сервере получает хвост -2.
    """
    if local:
        return next((pid for pid, e in ours.items() if e["local"]), OPENCODE_LOCAL)
    for pid, e in ours.items():
        if e["url"] == url and not e["local"]:
            return pid
    slug = re.sub(r"[^a-z0-9]+", "-", (title or "").lower()).strip("-")
    base = f"{OPENCODE_PROVIDER}-{slug}" if slug else OPENCODE_PROVIDER
    pid, n = base, 1
    while pid in ours:
        n += 1
        pid = f"{base}-{n}"
    return pid


def opencode_forget(order_id, logf=log):
    """
    Заказ закрыт — его модели в списке OpenCode больше не место: адрес мёртвый. Остальные
    записи не трогаем. Зовётся после отмены заказа, поэтому сбой здесь ничего не ломает.
    """
    try:
        url = (history.orders().get(str(order_id)) or {}).get("api_url")
        if not url or url in _order_urls()[0]:
            return
        gone = set()
        with _opencode_guard():
            for path in opencode_configs(create=False):
                cfg = _read_config(path, lambda *_: None)
                ours = _opencode_ours(cfg)
                pids = [pid for pid, e in ours.items() if e["url"] == url and not e["local"]]
                if pids and _opencode_drop(cfg, pids):
                    _backup_config(path, logf)
                    _write_json_atomic(os.path.realpath(path), cfg)
                    gone.update(ours[pid]["title"] or pid for pid in pids)
        if gone:
            logf("из списка моделей OpenCode убрано (сервер отменён): " + ", ".join(sorted(gone)))
    except Exception as e:  # noqa
        logf(f"конфиг OpenCode не почищен после отмены заказа {order_id} "
             f"({e.__class__.__name__}: {e})")


def _unhide_provider(cfg, pid):
    """
    Снимает блокировки, из-за которых OpenCode не покажет провайдера, даже когда он
    прописан правильно. Возвращает список того, что пришлось починить.

    В схеме оба списка помечены deprecated, но пока действуют:
      * enabled_providers — когда задан, включены ТОЛЬКО перечисленные, все остальные
        игнорируются молча, без единого сообщения;
      * disabled_providers — перечисленные выключены.
    Сами мы эти ключи не ставим, так что сработает только у того, кто правил конфиг
    руками или по чужому гайду. Это третья по частоте причина «провайдера не видно»
    после неверного пути к конфигу и отсутствия limit у модели.
    """
    fixed = []
    dis = cfg.get("disabled_providers")
    if isinstance(dis, list) and pid in dis:
        cfg["disabled_providers"] = [x for x in dis if x != pid]
        fixed.append(f"«{pid}» был в disabled_providers — убрал")
    en = cfg.get("enabled_providers")
    if isinstance(en, list) and pid not in en:
        cfg["enabled_providers"] = [*en, pid]
        fixed.append(f"задан enabled_providers без «{pid}» — дописал, "
                     f"иначе включены только перечисленные")
    return fixed


# Варианты «усилия рассуждений», которые OpenCode предлагает любой OpenAI-совместимой
# модели сам. Шаблон чата модели может знать другой набор: у Qwen3.8 это low/medium/xhigh,
# и выбранный в OpenCode «high» llama.cpp отвергал: «reasoning_effort "high" is not
# supported by the chat template». Поэтому набор берём у самого движка.
OPENCODE_EFFORTS = ("low", "medium", "high")


def reasoning_levels(url, key, timeout=8):
    """
    Уровни reasoning_effort, которые принимает шаблон чата модели. llama.cpp отдаёт их в
    /props (chat_template_caps.reasoning_effort_levels). None — движок не сообщает
    (vLLM, старый llama.cpp, модель ещё грузится): тогда OpenCode оставляем как есть.
    """
    import urllib.request
    try:
        req = urllib.request.Request(anthropic_base(url) + "/props",
                                     headers={"Authorization": f"Bearer {key}"} if key else {})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            caps = json.loads(r.read().decode("utf-8", "replace")).get("chat_template_caps") or {}
    except Exception:   # noqa — это уточнение, а не условие работы
        return None
    if not caps.get("supports_reasoning_effort"):
        return None
    levels = [str(x) for x in caps.get("reasoning_effort_levels") or [] if x]
    if not levels:
        return None
    return {"levels": levels,
            "rejected": [str(x) for x in caps.get("reasoning_effort_rejected") or [] if x]}


def keeps_reasoning(url, key, timeout=8):
    """
    Вставляет ли шаблон чата прошлые рассуждения модели обратно в промпт. Так устроены
    Qwen3.5+, GLM, DeepSeek: рассуждение предыдущего шага шаблон берёт из поля
    reasoning_content ассистентского сообщения. Если клиент его не возвращает, модель между
    вызовами инструментов «забывает», что думала, и начинает рассуждать заново.
    llama.cpp сообщает это в /props (chat_template_caps.supports_preserve_reasoning).
    True / False; None — движок не сообщает (vLLM, старый llama.cpp).
    """
    try:
        req = urllib.request.Request(anthropic_base(url) + "/props",
                                     headers={"Authorization": f"Bearer {key}"} if key else {})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            d = json.loads(r.read().decode("utf-8", "replace"))
    except Exception:   # noqa
        return None
    caps = d.get("chat_template_caps") or {}
    if "supports_preserve_reasoning" in caps:
        return bool(caps["supports_preserve_reasoning"])
    tpl = d.get("chat_template") or ""
    return ("reasoning_content" in tpl) if tpl else None


# Под каким полем OpenCode возвращает рассуждения модели. llama.cpp принимает только
# reasoning_content (поле reasoning уходит в «лишние»), vLLM принимает оба.
REASONING_FIELD = "reasoning_content"


def _opencode_variants(effort):
    """Варианты модели для схемы v1: допустимые уровни + отключённые встроенные лишние."""
    out = {lvl: {"reasoningEffort": lvl} for lvl in effort["levels"]}
    for lvl in sorted(set(OPENCODE_EFFORTS) | set(effort["rejected"])):
        if lvl not in out:
            out[lvl] = {"disabled": True}
    return out


def _sync_v2_provider(cfg, pid, name, url, key, title, ctx, effort=None, timeout_ms=None,
                      keep=False):
    """
    Если наши записи в конфиге уже переехали на схему v2 (ключ `providers`), пишем и в неё.

    Сами такую секцию НЕ создаём. Формы нельзя смешивать: в v2-блоке с полем `npm`
    OpenCode молча теряет и npm, и baseURL, и запуск падает на «Unsupported package»
    (anomalyco/opencode#56816). Пишем v1-форму — её показывают официальные доки
    провайдеров, и она работает. Но если OpenCode сам мигрировал наш блок, оставить
    там прошлый адрес нельзя: `providers` — родной ключ v2, при расхождении победит он.

    Старый v1-блок при этом не удаляем: после синхронизации оба несут одинаковые адрес
    и ключ, так что чья бы форма ни победила при слиянии, результат верный. Удалить —
    значит сломать конфиг тому, кто откатится на прошлую версию OpenCode.
    """
    if not isinstance(cfg["providers"].get(pid), dict):
        cfg["providers"][pid] = {}
    prov = cfg["providers"][pid]
    prov["package"] = OPENCODE_PKG_V2
    if name:
        prov["name"] = name
    if not isinstance(prov.get("settings"), dict):
        prov["settings"] = {}
    settings = prov["settings"]
    settings["baseURL"] = url
    settings["apiKey"] = key
    # в v2 таймауты живут в settings — те же поля и единицы, что в v1-options
    settings["headerTimeout"] = int(timeout_ms or OPENCODE_TIMEOUT_MS)
    settings["chunkTimeout"] = int(timeout_ms or OPENCODE_TIMEOUT_MS)
    prov.pop("disabled", None)
    # только поля, которые знает схема v2: лишние ключи она не переживает
    prov["models"] = {
        MODEL_NAME: {
            "name": title or MODEL_NAME,
            "limit": {"context": ctx, "output": max(4096, ctx // 4)},
        }
    }
    if effort:
        # в v2 набор вариантов строится из capabilities.reasoning.effort
        prov["models"][MODEL_NAME]["capabilities"] = {
            "reasoning": {"supported": True, "effort": effort["levels"]}}
    if keep:
        # v2-аналог v1-поля interleaved
        prov["models"][MODEL_NAME]["compatibility"] = {"reasoningField": REASONING_FIELD}


# ───────── Claude Code / Claude Desktop ─────────
# Claude Code говорит только на Anthropic Messages (POST /v1/messages). llama-server его
# умеет, vLLM — тоже; TabbyAPI — нет. Обычный `claude` и ~/.claude/settings.json не трогаем:
# рядом кладём отдельную команду claude-uncensored, которая выставляет переменные только
# для своего запуска. Так ваш Claude с подпиской остаётся как был.
CLAUDE_LAUNCHER = "claude-uncensored"
# Ниже этого llama.cpp контекст при подборе не опускает: дальше он уводит слои в RAM.
# 32k — минимум, на котором ещё можно работать агентом (OpenCode, Claude Code).
AUTO_CTX_MIN = 32768
CLAUDE_MIN_CTX = 32768      # системный промпт и инструменты Claude Code — это уже ~20 тыс. токенов
_SAFE_SHELL = re.compile(r"^[A-Za-z0-9_.:/\-]+$")


def anthropic_base(url):
    """Claude ждёт адрес без /v1 — путь /v1/messages он дописывает сам."""
    url = (url or "").rstrip("/")
    return url[:-3] if url.endswith("/v1") else url


def claude_supported(engine):
    if engine == hfmodels.ENGINE_TABBY:
        return False, ("Claude понимает только протокол Anthropic (/v1/messages), а TabbyAPI "
                       "(модели EXL2/EXL3) его не отдаёт. Подойдёт GGUF или safetensors-модель")
    return True, ""


def _claude_env(url, key, ctx):
    ctx = int(ctx or DEFAULT_CTX)
    return {
        "ANTHROPIC_BASE_URL": anthropic_base(url),
        "ANTHROPIC_AUTH_TOKEN": key,         # уходит как Authorization: Bearer — его и ждёт сервер
        "ANTHROPIC_API_KEY": "",             # чтобы не перебил чужой ключ из окружения
        "ANTHROPIC_MODEL": MODEL_NAME,
        # служебные запросы Claude Code шлёт «быстрой» модели — пусть идут туда же
        "ANTHROPIC_DEFAULT_FABLE_MODEL": MODEL_NAME,
        "ANTHROPIC_DEFAULT_OPUS_MODEL": MODEL_NAME,
        "ANTHROPIC_DEFAULT_SONNET_MODEL": MODEL_NAME,
        "ANTHROPIC_DEFAULT_HAIKU_MODEL": MODEL_NAME,
        "CLAUDE_CODE_SUBAGENT_MODEL": MODEL_NAME,
        # иначе Claude Code считает окно в 200 тыс. и упрётся в контекст модели, не успев сжать разговор
        "CLAUDE_CODE_MAX_CONTEXT_TOKENS": str(ctx),
        "CLAUDE_CODE_MAX_OUTPUT_TOKENS": str(max(4096, min(32000, ctx // 4))),
        # по умолчанию Claude Code ждёт ответа 10 мин — длинный промпт на медленном
        # сервере обрабатывается дольше (см. OPENCODE_TIMEOUT_MS)
        "API_TIMEOUT_MS": str(OPENCODE_TIMEOUT_MS),
        # бета-поля Anthropic чужой сервер может не понять и ответить 400
        "CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS": "1",
        # без телеметрии и автообновлений: в этом запуске всё идёт только на вашу модель
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
    }


def _claude_bin_dir():
    """Каталог, где лежит claude: он заведомо в PATH, значит и claude-uncensored найдётся."""
    import shutil
    exe = shutil.which("claude")
    if exe:
        d = os.path.dirname(os.path.abspath(exe))
        if os.access(d, os.W_OK):
            return d, True
    return os.path.join(os.path.expanduser("~"), ".local", "bin"), bool(exe)


def write_claude_launcher(url, key, ctx=None, title=None, origin="Clore", engine=None, logf=log):
    """Пишет команду claude-uncensored (.cmd для Windows и sh-скрипт). Возвращает dict."""
    ok, why = claude_supported(engine)
    if not ok:
        raise ValueError(why)
    env = _claude_env(url, key, ctx)
    # значения подставляются в скрипт оболочки — пропускаем только безопасные символы
    for k, v in env.items():
        if v and not _SAFE_SHELL.match(v):
            raise ValueError(f"{k}: недопустимые символы — не стану вписывать это в скрипт")
    d, found = _claude_bin_dir()
    os.makedirs(d, exist_ok=True)
    head = f"{title or MODEL_NAME} ({'this PC' if origin == 'мой ПК' else origin})"
    head = re.sub(r"[^A-Za-z0-9 _.()/-]", "", head)
    cmd = ["@echo off", f"rem {head}: Claude Code on your own model. Generated by UncensoredAI.",
           "rem Your normal `claude` is untouched; these variables live only in this run.",
           "setlocal"]
    cmd += [f'set "{k}={v}"' for k, v in env.items()]
    cmd += ["claude %*", ""]
    sh = ["#!/bin/sh", f"# {head}: Claude Code on your own model. Generated by UncensoredAI."]
    sh += [f"export {k}='{v}'" if v else f"unset {k}" for k, v in env.items()]
    sh += ['exec claude "$@"', ""]
    paths = []
    p_cmd = os.path.join(d, CLAUDE_LAUNCHER + ".cmd")
    p_sh = os.path.join(d, CLAUDE_LAUNCHER)
    if os.name == "nt":
        with open(p_cmd, "w", encoding="ascii", newline="\r\n") as f:
            f.write("\n".join(cmd))
        paths.append(p_cmd)
    with open(p_sh, "w", encoding="ascii", newline="\n") as f:
        f.write("\n".join(sh))
    if os.name != "nt":
        os.chmod(p_sh, 0o700)
    paths.append(p_sh)
    logf(f"Claude Code: команда {CLAUDE_LAUNCHER} записана в {d}")
    warn = []
    if not found:
        warn.append("Claude Code не найден в PATH — поставьте его (npm i -g @anthropic-ai/claude-code), "
                    f"а каталог {d} добавьте в PATH")
    if int(ctx or DEFAULT_CTX) < CLAUDE_MIN_CTX:
        warn.append(f"контекст {int(ctx or DEFAULT_CTX)} маловат: одни инструкции Claude Code "
                    f"занимают ~20 тыс. токенов. Нужно хотя бы {CLAUDE_MIN_CTX}")
    for w in warn:
        logf("внимание: " + w)
    return {"paths": paths, "dir": d, "command": CLAUDE_LAUNCHER, "warnings": warn}


DESKTOP_ENTRY = "UncensoredAI"
# Claude Desktop вычёркивает из списка модели, в id которых нет модели Anthropic
# ("is not an Anthropic model and was removed"). Поэтому для него у нашей модели второе имя.
# Sonnet 4.5 выбран сознательно: окно 200 тыс. (а не 1M) и без adaptive thinking —
# меньше параметров, которых llama.cpp не поймёт. llama-server имя модели не сверяет,
# vLLM отдаёт модель под обоими именами (templates/onstart_vllm.sh).
DESKTOP_MODEL_ID = f"{MODEL_NAME}/claude-sonnet-4-5"


def _served_models(url, key):
    req = urllib.request.Request(url.rstrip("/") + "/models", headers={"Authorization": f"Bearer {key}"})
    try:
        with urllib.request.urlopen(req, timeout=8) as r:
            d = json.loads(r.read().decode())
        return {m.get("id") for m in d.get("data") or [] if isinstance(m, dict)}
    except Exception:  # noqa
        return None


def _desktop_library():
    """configLibrary Claude Desktop: сюда же пишет его окно Configure Third-Party Inference."""
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
        return os.path.join(base, "Claude-3p", "configLibrary")
    if sys.platform == "darwin":
        return os.path.expanduser("~/Library/Application Support/Claude-3p/configLibrary")
    return os.path.expanduser("~/.config/Claude-3p/configLibrary")


def _desktop_managed():
    """Политика администратора перекрывает локальную настройку целиком — о ней надо предупредить."""
    if os.name != "nt":
        return None
    import winreg
    for hive, name in ((winreg.HKEY_LOCAL_MACHINE, "HKLM"), (winreg.HKEY_CURRENT_USER, "HKCU")):
        try:
            with winreg.OpenKey(hive, r"SOFTWARE\Policies\Claude") as k:
                if winreg.QueryInfoKey(k)[1]:
                    return name + r"\SOFTWARE\Policies\Claude"
        except OSError:
            pass
    return None


def write_claude_desktop(url, key, title=None, origin="Clore", engine=None, logf=log):
    """
    Прописывает модель в Claude Desktop — в режим стороннего провайдера (Claude Desktop on 3P).
    Пишем то же, что пишет окно Developer → Configure Third-Party Inference: отдельную запись
    UncensoredAI в configLibrary и делаем её применённой. Чужие записи не трогаем. Ключ кладём
    открытым — Desktop при запуске сам шифрует его DPAPI (так описано в его документации).
    """
    import uuid
    ok, why = claude_supported(engine)
    if not ok:
        raise ValueError(why)
    lib = _desktop_library()
    os.makedirs(lib, exist_ok=True)
    meta_path = os.path.join(lib, "_meta.json")
    meta = {}
    if os.path.isfile(meta_path):
        try:
            with open(meta_path, encoding="utf-8") as f:
                meta = json.load(f)
        except (OSError, ValueError):
            raise ValueError(f"не могу прочитать {meta_path} — поправьте или удалите его в окне настройки Claude Desktop")
        if not isinstance(meta, dict):
            raise ValueError(f"{meta_path}: неожиданный формат — не трогаю")
        backup = meta_path + ".before-uncensoredai"
        if not os.path.exists(backup):
            with open(backup, "w", encoding="utf-8") as f:
                json.dump(meta, f, indent=2)
    entries = [e for e in (meta.get("entries") or []) if isinstance(e, dict)]
    mine = next((e for e in entries if e.get("name") == DESKTOP_ENTRY
                 and re.fullmatch(r"[a-f0-9-]{36}", str(e.get("id", "")))), None)
    if not mine:
        mine = {"id": str(uuid.uuid4()), "name": DESKTOP_ENTRY}
        entries.append(mine)
    label = f"{title or MODEL_NAME} ({origin})"
    cfg = {
        "inferenceProvider": "gateway",
        "inferenceGatewayBaseUrl": anthropic_base(url),
        "inferenceGatewayApiKey": key,
        "inferenceGatewayAuthScheme": "bearer",
        # без явного списка Desktop покажет только модели с «claude» в id — нашей там не будет
        "inferenceModels": [{"name": DESKTOP_MODEL_ID, "labelOverride": label}],
    }
    cfg_path = os.path.join(lib, mine["id"] + ".json")
    tmp = cfg_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2, ensure_ascii=False)
    os.replace(tmp, cfg_path)
    prev = meta.get("appliedId")
    meta["entries"] = entries
    meta["appliedId"] = mine["id"]
    tmp = meta_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(meta, f, indent=2, ensure_ascii=False)
    os.replace(tmp, meta_path)
    logf(f"Claude Desktop: запись «{DESKTOP_ENTRY}» в {lib} применена")
    warn = []
    if engine == hfmodels.ENGINE_VLLM:
        served = _served_models(url, key)
        if served is not None and DESKTOP_MODEL_ID not in served:
            warn.append("сервер поднят старой версией софта и не знает имени модели для Desktop — "
                        "Desktop получит ошибку 404. Разверните модель заново")
    managed = _desktop_managed()
    if managed:
        warn.append(f"есть политика администратора {managed} — Desktop возьмёт настройки оттуда, а не наши")
    prev_name = next((e.get("name") for e in entries if e.get("id") == prev), None)
    if prev and prev != mine["id"]:
        warn.append(f"до этого была выбрана конфигурация «{prev_name or prev}» — она сохранена, "
                    "вернуть её можно в окне Configure Third-Party Inference")
    return {"dir": lib, "entry": DESKTOP_ENTRY, "label": label, "warnings": warn,
            "base_url": anthropic_base(url), "model": DESKTOP_MODEL_ID}


def remove_claude_desktop(logf=log):
    """Снимает нашу запись: Desktop возвращается к прежней конфигурации (или к обычному входу)."""
    lib = _desktop_library()
    meta_path = os.path.join(lib, "_meta.json")
    try:
        with open(meta_path, encoding="utf-8") as f:
            meta = json.load(f)
    except (OSError, ValueError):
        return False
    entries = [e for e in (meta.get("entries") or []) if isinstance(e, dict)]
    mine = [e for e in entries if e.get("name") == DESKTOP_ENTRY]
    if not mine:
        return False
    ids = {e.get("id") for e in mine}
    for i in ids:
        if re.fullmatch(r"[a-f0-9-]{36}", str(i)):
            try:
                os.remove(os.path.join(lib, i + ".json"))
            except OSError:
                pass
    rest = [e for e in entries if e.get("id") not in ids]
    meta["entries"] = rest
    if meta.get("appliedId") in ids:
        backup = meta_path + ".before-uncensoredai"
        old = None
        try:
            with open(backup, encoding="utf-8") as f:
                old = json.load(f).get("appliedId")
        except (OSError, ValueError):
            pass
        keep = old if any(e.get("id") == old for e in rest) else (rest[0]["id"] if rest else None)
        if keep:
            meta["appliedId"] = keep
        else:
            meta.pop("appliedId", None)
    with open(meta_path, "w", encoding="utf-8") as f:
        json.dump(meta, f, indent=2, ensure_ascii=False)
    logf("Claude Desktop: запись UncensoredAI снята")
    return True


# OpenCode ждёт ответа провайдера 5 минут (headerTimeout и chunkTimeout, по 300000 мс), потом
# рвёт запрос и повторяет его до трёх раз — каждый раз с обработкой промпта заново. Замер на
# RTX 5090D: заголовки приходят почти сразу, а первый кусок ответа — только после обработки
# всего промпта (68 тыс. токенов — 20 с). На медленном сервере, особенно с экспертами в RAM,
# 130–190 тыс. токенов обрабатываются дольше 5 минут, и OpenCode падал бы на ровном месте.
OPENCODE_TIMEOUT_MS = 30 * 60 * 1000
OPENCODE_TIMEOUT_MAX_MS = 3 * 3600 * 1000
# Во сколько раз обработка всего контекста медленнее замера на коротком промпте: внимание
# дорожает с длиной. Оценка с запасом, по замерам llama.cpp на длинных промптах.
PP_LONG_SLOWDOWN = 2.5


def request_timeout_ms(ctx, pp_tps=None):
    """Сколько клиенту ждать ответа: не меньше 30 мин и вдвое дольше обработки всего контекста."""
    if not pp_tps or not ctx:
        return OPENCODE_TIMEOUT_MS
    full = ctx / pp_tps * PP_LONG_SLOWDOWN * 1000
    return int(min(max(OPENCODE_TIMEOUT_MS, 2 * full), OPENCODE_TIMEOUT_MAX_MS))


def _backup_config(path, logf=log):
    """
    Копия конфига перед правкой: рядом, с суффиксом .bak-uncensoredai (одна, перезаписывается).
    Нечитаемый конфиг мы переписываем с нуля — для него копия ещё и с датой, чтобы следующий
    деплой не затёр единственный экземпляр ваших настроек.
    """
    if not os.path.isfile(path):
        return None
    import shutil
    dst = path + ".bak-uncensoredai"
    try:
        shutil.copy2(path, dst)
        return dst
    except OSError as e:
        logf(f"копию {path} сделать не удалось ({e})")
        return None


def _write_json_atomic(path, data):
    """Запись через временный файл: оборванная на середине запись не портит конфиг."""
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    os.replace(tmp, path)


def update_opencode(url, key, title=None, logf=log, ctx=None, engine=None, origin="Clore",
                    timeout_ms=None, reasoning=None):
    """
    Добавляет модель во все конфиги OpenCode, какие есть в системе. Именно во все:
    OpenCode складывает конфиги из нескольких мест, и забытый провайдер со старым адресом
    в соседнем файле может пережить обновление главного.

    Модели других работающих серверов остаются в списке: в одной сессии можно выбрать одну,
    во второй — другую. Убираются только записи, чей заказ закрыт в нашем журнале.
    """
    paths = opencode_configs()
    is_local = origin == LOCAL_ORIGIN
    ctx = int(ctx or DEFAULT_CTX)
    timeout_ms = int(timeout_ms or OPENCODE_TIMEOUT_MS)
    # OPENCODE_CONFIG_DIR не дополняет глобальный конфиг, а заменяет его целиком:
    # если переменную выставил кто-то другой, правки в ~/.config молча не применятся
    shadow = os.environ.get("OPENCODE_CONFIG_DIR")
    if shadow:
        logf(f"внимание: задан OPENCODE_CONFIG_DIR={shadow} — OpenCode читает только его, "
             f"остальные конфиги игнорируются")
    # Конфиг в каталоге проекта перебивает глобальный. Проверить чужие проекты мы не можем,
    # но про файл в текущем каталоге предупредить обязаны: именно он чаще всего и побеждает.
    for name in _OPENCODE_NAMES:
        local = os.path.join(os.getcwd(), name)
        if os.path.isfile(local) and os.path.abspath(os.getcwd()) != os.path.abspath(HERE):
            logf(f"внимание: рядом с вами лежит {local} — OpenCode возьмёт провайдера "
                 f"оттуда, если запускать его в этом каталоге")
    # управляемый конфиг накладывается поверх пользовательского, а записать туда нечем
    managed = _opencode_managed()
    if managed and any(os.path.isfile(os.path.join(managed, n)) for n in _OPENCODE_NAMES):
        logf(f"внимание: есть управляемый конфиг в {managed} — он накладывается поверх "
             f"вашего и может перекрыть провайдера. Правится только с правами админа")
    effort = reasoning_levels(url, key)
    keep = keeps_reasoning(url, key)
    if keep is None:
        keep = bool(reasoning)       # vLLM: судим по тому, включён ли парсер рассуждений
    # Чьи серверы уже не работают. Опрос — до замка: молчащий адрес держит его секундами.
    # Молчит, но заказ открыт или нам не знаком — не трогаем: сеть могла моргнуть, а сервер
    # мог арендовать второй экземпляр программы со своим журналом (UNCENSORED_HISTORY)
    rented, closed = _order_urls()
    dead, silent = {""}, []
    for p, e in _opencode_known(paths).items():
        if (e["local"] or e["url"] in ("", url) or e["url"] in rented
                or api_alive(e["url"], e["key"], timeout=5)):
            continue
        if e["url"] in closed:
            dead.add(e["url"])
        else:
            silent.append(f"{e['title'] or p} ({p}, {e['url']})")
    written, unhidden, v2_synced = [], [], []
    with _opencode_guard():
        ours = _opencode_known(paths)
        # тот же адрес, но другая модель — прежний заказ на этом хосте, его уже нет
        drop = [pid for pid, e in ours.items() if not e["local"] and (
            e["url"] in dead or (e["url"] == url and title and e["title"]
                                 and e["title"] != title))]
        gone = [ours.pop(pid)["title"] or pid for pid in drop]
        pid = _opencode_pick_id(ours, url, title, is_local)
        if not title and pid in ours and ours[pid]["url"] == url:
            title = ours[pid]["title"]      # сервер не назвал модель, но мы её уже знаем
        # origin — где крутится модель: на сервере Clore или на этом ПК
        name = f"{title} ({origin})" if title else None
        if name and any(p != pid and e["title"] == title and not e["local"] for p, e in ours.items()):
            # та же модель на втором сервере: без адреса две строки в списке не различить
            name = f"{title} ({url.split('//')[-1].split('/')[0]}, {origin})"
        for path in paths:
            cfg = {}
            if os.path.isfile(path):
                cfg = _read_config(path, logf)
                _backup_config(path, logf)
                if not cfg and os.path.getsize(path) > 0:
                    # не разобрали — перепишем с нуля; ваш вариант остаётся в копии с датой
                    import shutil
                    broken = f"{path}.broken-{time.strftime('%Y%m%d-%H%M%S')}"
                    try:
                        shutil.copy2(path, broken)
                        logf(f"прежний {os.path.basename(path)} сохранён как {broken}")
                    except OSError:
                        pass
            else:
                logf(f"конфига OpenCode не было — создаю {path}")
                parent = os.path.dirname(path)
                if parent:
                    os.makedirs(parent, exist_ok=True)
            on_v2 = bool(_opencode_ours({"providers": cfg.get("providers")}))
            _opencode_drop(cfg, drop)
            # "provider": null и подобное допустимо в JSON, но setdefault его не заменит
            if not isinstance(cfg.get("provider"), dict):
                cfg["provider"] = {}
            if not isinstance(cfg["provider"].get(pid), dict):
                cfg["provider"][pid] = {}
            prov = cfg["provider"][pid]
            prov.setdefault("npm", OPENCODE_NPM)
            if name:
                prov["name"] = name
            opts = prov.setdefault("options", {})
            opts["baseURL"] = url
            opts["apiKey"] = key
            # долгий промпт — не повод рвать запрос (см. OPENCODE_TIMEOUT_MS)
            opts["headerTimeout"] = timeout_ms
            opts["chunkTimeout"] = timeout_ms
            prov.pop("disabled", None)      # мог остаться от прошлой правки руками
            # Без секции models OpenCode не показывает провайдера вообще: baseURL и ключ он
            # принимает, но список моделей не запрашивает — их надо перечислить явно.
            # Идентификатор здесь тот же, под которым модель отдаёт сам движок.
            # limit обязателен: без context и output кастомный провайдер падает на валидации.
            prov["models"] = {
                MODEL_NAME: {
                    "name": title or MODEL_NAME,
                    "limit": {"context": ctx, "output": max(4096, ctx // 4)},
                    "tool_call": True,
                }
            }
            if effort:
                prov["models"][MODEL_NAME]["variants"] = _opencode_variants(effort)
            if keep:
                # прошлые рассуждения — обратно модели, полем, которое читает её шаблон
                prov["models"][MODEL_NAME]["interleaved"] = {"field": REASONING_FIELD}
            # мало прописать провайдера — надо ещё снять то, что его прячет
            for msg in _unhide_provider(cfg, pid):
                if msg not in unhidden:
                    unhidden.append(msg)
            # модель по умолчанию смотрела на снятый сервер — без замены OpenCode её не найдёт
            for k in ("model", "small_model"):
                old, _, m = (cfg[k] if isinstance(cfg.get(k), str) else "").partition("/")
                if (m == MODEL_NAME and old != pid and old not in ours
                        and (old + "-").startswith(OPENCODE_PROVIDER + "-")):
                    cfg[k] = f"{pid}/{MODEL_NAME}"
            if on_v2:
                _sync_v2_provider(cfg, pid, name, url, key, title, ctx, effort,
                                  timeout_ms=timeout_ms, keep=keep)
                v2_synced.append(path)
            try:
                # конфиг-ссылку (stow, chezmoi) правим по ссылке, а не заменяем обычным файлом
                _write_json_atomic(os.path.realpath(path), cfg)
            except OSError as e:
                logf(f"не смог записать {path}: {e}")
                continue
            written.append(path)
    if not written:
        logf("⚠️ ни один конфиг OpenCode не удалось обновить — пропишите провайдера вручную")
        return False
    OPENCODE_CFG_USED[:] = written
    logf(f"модель добавлена в OpenCode — его основной конфиг: {written[0]}")
    if len(written) > 1:
        logf("заодно обновлены другие найденные копии: " + ", ".join(written[1:]))
    for msg in unhidden:
        logf("провайдер был скрыт настройками: " + msg)
    if effort:
        logf("уровни рассуждений модели: " + ", ".join(effort["levels"])
             + " — в OpenCode оставлены только они")
    if v2_synced:
        logf("конфиг на схеме v2 — секция providers обновлена тоже: " + ", ".join(v2_synced))
    if gone:
        logf("из списка моделей OpenCode убраны снятые серверы: " + ", ".join(gone))
    rest = [e["title"] or p for p, e in ours.items() if p != pid]
    if rest:
        logf("в OpenCode остаются и другие модели: " + ", ".join(rest))
    if silent:
        logf("не отвечают, но оставлены в списке (сервера нет в журнале аренд; если он отменён — "
             "удалите запись из конфига): " + ", ".join(silent))
    logf(f"перезапустите OpenCode и выберите модель «{name or pid}» ({pid}/{MODEL_NAME})")
    return True


def _active_orders(clore):
    return [o for o in clore.my_orders() if not o.get("expired")]


def _orders_on(clore, sid, tries=3):
    """
    Активные заказы на сервере sid. Только что созданный заказ попадает в список с
    задержкой, поэтому пустой ответ перепроверяем: стереть пометку PENDING_SERVER по первому
    пустому списку значило потерять оплачиваемый заказ.
    """
    for n in range(tries):
        if n:
            time.sleep(POLL)
        mine = [o for o in _active_orders(clore) if str(o.get("si")) == str(sid)]
        if mine:
            return mine
    return []


def cancel_pending(env, logf=log, only=None, **kw):
    """
    Заказы, которые создавались в момент обрыва: номера нет, есть только сервер
    (PENDING_SERVER, «сервер@площадка»). Сервер сдаётся целиком, так что активный заказ на нём —
    наш. only — одна запись: у идущего рядом деплоя заказ в эту секунду создаётся, его не трогаем.
    Возвращает True, когда после вызова там точно ничего не оплачивается.
    """
    ok = True
    for item in ([only] if only else env_list(load_env(), "PENDING_SERVER")):
        sid, _, prov = item.partition("@")
        try:
            clore = client(env, provider=prov or None)
            mine = _orders_on(clore, sid)
        except (CloreError, SystemExit) as e:
            logf(f"⛔ не смог проверить, остался ли заказ на сервере {sid}: {e}")
            ok = False
            continue
        left = False
        for o in mine:
            if cancel_order_safe(clore, o["id"], None, logf, **kw) is None:
                logf(f"заказ {o['id']} на сервере {sid} (создавался в момент остановки) отменён")
            else:
                left = True
                logf(f"⛔ заказ {o['id']} на сервере {sid} отменить не удалось — он оплачивается")
        if left:
            ok = False
        else:
            env_list_edit("PENDING_SERVER", drop=[item])
    return ok


def prev_state(env):
    """
    Что вернуть в .env, если новый заказ не удался. У работающего прежнего заказа («арендовать
    ещё один сервер») — вместе с его моделью и паролем ssh: иначе карточка показывала старый
    сервер с моделью неудавшегося деплоя, а войти на него по паролю было уже нельзя.
    """
    prev = {k: env.get(k) or "" for k in ("ORDER", "SERVER", "API_URL", "SSH")}
    if prev["ORDER"]:
        prev.update({k: env[k] for k in ("MODEL_REPO", "MODEL_NAME", "ENGINE", "CTX", "SSH_PASSWORD", "PROVIDER")
                     if env.get(k)})
    return prev


def back_to(prev):
    """Что записать в .env вместо нового заказа: прежний — если его за это время не отменили."""
    o = history.orders().get(str(prev.get("ORDER") or ""))
    if o and not history.is_open(o):
        return {"ORDER": "", "SERVER": "", "API_URL": "", "SSH": ""}
    return prev


def order_provider(env, order_id):
    """Площадка заказа — по журналу аренд, иначе та, что в .env."""
    p = (history.orders().get(str(order_id)) or {}).get("provider")
    return p if p in PROVIDERS else provider_of(env)


def _check_leftovers(env, force, others=False, logf=log):
    """
    В .env могли остаться заказы прошлого деплоя: прерванного Ctrl+C, упавшего, с
    зависшим движком. Раньше новый деплой молча арендовал ещё один сервер и стирал номер
    старого — тот оплачивался дальше, а найти его было уже нечем. Теперь: заказ ещё
    активен — останавливаемся и говорим об этом; уже погашен — чистим ссылку.
    Заказы деплоев, которые идут прямо сейчас, — не забытые: их ведут. others — рядом работает
    деплой из другого окна, и про его заказы отсюда не узнать.
    """
    active = {}

    def on(prov):
        if prov not in active:
            active[prov] = (_active_orders(client(env, provider=prov))
                            if prov in PROVIDERS and provider_key(env, prov) else None)
        return active[prov]

    mine = live_orders()
    race = [x for x in env_list(env, "RACE_ORDERS") if x.isdigit() and int(x) not in mine]
    if race and not (others and force):
        alive, dead = [], []
        for x in race:
            rows = on(order_provider(env, x))
            if rows is not None:
                (alive if any(str(o.get("id")) == x for o in rows) else dead).append(x)
        if alive:
            raise SystemExit(f"от прошлого деплоя остались активные заказы ({', '.join(alive)}) — "
                             f"они оплачиваются. Отмените их: python stop.py или вкладка «Заказы»")
        if dead:
            env_list_edit("RACE_ORDERS", drop=dead)
    for item in env_list(env, "PENDING_SERVER"):
        sid, _, prov = item.partition("@")
        if (sid.isdigit() and int(sid) in live_servers()) or (others and force):
            continue
        prov = prov or provider_of(env)
        rows = on(prov)
        if rows is None:
            continue
        found = ([o for o in rows if str(o.get("si")) == sid]
                 or _orders_on(client(env, provider=prov), sid))
        if found:
            raise SystemExit(f"на сервере {sid} остался заказ {found[0].get('id')} от "
                             f"прерванного деплоя — он оплачивается. Отмените его: "
                             f"python stop.py или вкладка «Заказы»")
        env_list_edit("PENDING_SERVER", drop=[item])
    cur = (env.get("ORDER") or "").strip()
    if cur and not force:
        rows = on(provider_of(env))
        if rows is None:
            return
        if any(str(o.get("id")) == cur for o in rows):
            raise SystemExit(f"заказ {cur} ещё активен и оплачивается, но модель на нём не "
                             f"отвечает. Отмените его («Отменить заказ» или python stop.py) "
                             f"либо запустите с галочкой «арендовать ещё один сервер» (--force)")
        logf(f"заказ {cur} из .env уже неактивен — убираю ссылку на него")
        save_env_keys({"ORDER": "", "SERVER": "", "API_URL": "", "SSH": ""})


# ---------- главный сценарий ----------
# Пульс идущего деплоя: файл, который деплой обновляет раз в 30 с. По нему сторож простоя
# (idlewatch) отличает «заказ ещё поднимается — его ждут» от «деплой умер, а заказ остался
# оплачиваться» (окно deploy.bat закрыли посреди скачивания).
DEPLOY_PULSE = ENV_PATH + ".deploying"


_PULSES = [0]            # сколько деплоев идёт в этом процессе


def other_deploys():
    """Идёт ли деплой в другом процессе (второе окно, deploy.bat): у него свежий пульс."""
    try:
        return not _PULSES[0] and time.time() - os.path.getmtime(DEPLOY_PULSE) < 90
    except OSError:
        return False


@contextlib.contextmanager
def deploy_pulse():
    done = threading.Event()
    with _LIVE_LOCK:
        _PULSES[0] += 1

    def touch():
        try:
            with open(DEPLOY_PULSE, "w", encoding="utf-8") as f:
                f.write(str(os.getpid()))
        except OSError:
            pass

    def beat():
        while not done.wait(30):
            touch()

    touch()
    threading.Thread(target=beat, daemon=True).start()
    try:
        yield
    finally:
        done.set()
        with _LIVE_LOCK:
            _PULSES[0] -= 1
            last = not _PULSES[0]
        if last:                 # рядом идёт ещё один — пульс нужен ему
            try:
                os.remove(DEPLOY_PULSE)
            except OSError:
                pass


def deploy(cfg, env=None, logf=log):
    """Главный сценарий (_deploy) — с пульсом для сторожа простоя."""
    if cfg.get("dry_run"):
        return _deploy(cfg, env, logf)
    cfg = {**cfg, "others": other_deploys()}
    track = Tracker(provider_of(env or load_env(), cfg.get("provider")), cfg.get("job") or object())
    with deploy_pulse():
        try:
            return _deploy({**cfg, "track": track}, env, logf)
        finally:
            track.close()


def _deploy(cfg, env=None, logf=log):
    """
    cfg: model (ссылка/repo_id), ctx, max_price, currency, order_type, server_ids
         (очередь выбранных вручную серверов; одиночный server_id тоже принимается),
         gpu_filter, image, gguf_file, force, dry_run, ssh_password
    Возвращает dict с результатом; бросает SystemExit/CloreError при фатальной ошибке.
    """
    env = env or load_env()
    stop = cfg.get("stop")
    provider = provider_of(env, cfg.get("provider"))
    clore = client(env, stop, provider)
    # Заказы, оставшиеся в .env, проверяем на ТОЙ площадке, где они взяты
    prev_provider = provider_of(env)
    api_key = env.get("API_KEY") or ""
    # цены везде в USD; валюта списания выбирается автоматически, если не задана явно
    forced_currency = cfg.get("currency") if cfg.get("currency") in CURRENCIES else None
    exclude_hosts = [p for p in (cfg.get("exclude_hosts")
                                 or env.get("EXCLUDE_HOSTS")
                                 or EXCLUDE_HOSTS_DEFAULT).split(",") if p.strip()]
    if exclude_hosts:
        logf("исключённые регионы (по имени хоста): " + ", ".join(exclude_hosts))
    order_type = cfg.get("order_type") or "on-demand"

    # уже есть живой заказ?
    if not cfg.get("force") and not cfg.get("dry_run") and env.get("ORDER") and env.get("API_URL"):
        if api_alive(env["API_URL"], api_key):
            logf(f"заказ {env['ORDER']} уже работает: {env['API_URL']} (--force чтобы арендовать ещё)")
            return {"status": "already-running", "api_url": env["API_URL"], "order": env["ORDER"]}
    if not cfg.get("dry_run"):
        check_stop(stop)
        patient(lambda: _check_leftovers(env, bool(cfg.get("force")), cfg.get("others"), logf),
                clore, logf, stop)
    if prev_provider != provider:
        # «Текущий заказ» в .env остаётся прежним, пока новая модель не ответит, — вместе со
        # своей площадкой. Здесь переключаем её только для этого деплоя
        env = {**env, "PROVIDER": provider, "ORDER": "", "SERVER": "", "API_URL": "", "SSH": ""}

    ref = cfg.get("model") or env.get("MODEL_REPO")
    if not ref:
        raise SystemExit("не выбрана модель: укажите её в UI или передайте --model owner/name")
    logf(f"разбираю модель {ref}…")
    info = hfmodels.model_info(ref, ctx=cfg.get("ctx"), token=env.get("HF_TOKEN") or None)
    full_ctx = bool(cfg.get("full_ctx"))
    if full_ctx and not cfg.get("ctx") and info.get("ctx_max") and info["ctx"] < info["ctx_max"]:
        # «только полный контекст»: по умолчанию дорогой KV урезается — тут берём весь
        info = hfmodels.model_info(ref, ctx=info["ctx_max"], token=env.get("HF_TOKEN") or None)
    # пользователь мог выбрать не тот квант, что стоит по умолчанию, — тогда и размер весов,
    # и требования к серверу другие. Без этого сервер подбирался бы под дефолтный квант.
    chosen = cfg.get("gguf_file")
    if chosen:
        opt = next((o for o in info.get("gguf_options") or [] if o["path"] == chosen), None)
        if opt:
            info.update(weights_gib=opt["weights_gib"], vram_gib=opt["vram_gib"],
                        disk_gb=opt["disk_gb"], gguf_file=opt["path"])
            # Выгрузку экспертов тоже пересчитываем под этот квант — раньше она оставалась
            # от кванта по умолчанию — и по настоящим размерам тензоров из его заголовка
            if info.get("moe") and info["engine"] == hfmodels.ENGINE_LLAMACPP:
                moe = hfmodels.moe_for_file(info["moe"], info["repo_id"], opt["path"],
                                            env.get("HF_TOKEN") or None)
                info["moe"] = moe
                info["cpu_moe"] = hfmodels.cpu_moe_estimate(
                    moe, opt["weights_gib"], info.get("kv_gib") or 0, info.get("vocab") or 0)
                hs = hfmodels.host_share(moe)
                if hs:   # n-gram таблица этого кванта на карту не идёт
                    info["vram_gib"] = hfmodels.vram_estimate(
                        round(opt["weights_gib"] * (1 - hs), 1), info.get("kv_gib") or 0,
                        info.get("vocab") or 0)
            logf(f"квант выбран вручную: {opt['label'].split('/')[-1]}")
        else:
            logf(f"⚠️ кванта {chosen} нет среди подходящих (его убрали из репозитория или он ниже "
                 f"Q4_K_M) — беру по умолчанию")
            cfg = {**cfg, "gguf_file": None}
    pref = engine_pref(env, cfg)
    if info.get("strata") and not hfmodels.strata_quant_ok(info.get("gguf_file")):
        logf(f"квант {str(info.get('gguf_file')).split('/')[-1]} Strata не принимает — модель пойдёт на llama.cpp")
        info["strata"] = None
    if info.get("strata") and info["engine"] == hfmodels.ENGINE_LLAMACPP and pref != hfmodels.ENGINE_LLAMACPP:
        hfmodels.use_strata(info, full=full_ctx)
        logf(f"движок Strata: эта модель на нём в ~{info['strata'].get('speedup', 4):g} раза быстрее, "
             f"чем на llama.cpp (горячие эксперты в видеопамяти, остальные в RAM, спекуляция MTP). "
             f"Нужно ≥{info['strata_ram_gb']} GB RAM (лучше {info['strata_ram_good_gb']}), карта от "
             f"{info['vram_gib']:g} GiB и драйвер с CUDA {hfmodels.STRATA_MIN_CUDA:g}+. "
             f"Взять llama.cpp: движок «llama.cpp» в UI или ENGINE_PREF=llamacpp в .env")
    elif pref == hfmodels.ENGINE_STRATA and info["engine"] != hfmodels.ENGINE_STRATA:
        raise SystemExit(f"Strata эту модель или квант не поднимает (архитектура «{info.get('arch') or '?'}», "
                         f"квант {str(info.get('gguf_file') or '?').split('/')[-1]}) — движки Strata есть "
                         f"только для: " + ", ".join(r["title"] for r in hfmodels.STRATA_ARCHS.values()))
    if info["engine"] == hfmodels.ENGINE_LLAMACPP:
        info["llama_build"] = llama_build(info, env, logf)
    logf(f"{info['repo_id']}: формат {info['format']}, движок {info['engine']}, "
         f"веса {info['weights_gib']} GiB, нужно ~{info['vram_gib']} GiB VRAM, контекст {info['ctx']}")
    page = f"https://huggingface.co/{info['repo_id']}"
    if info["engine"] == hfmodels.ENGINE_LLAMACPP and info.get("arch_supported") is False:
        for line in arch_help(info):
            logf(line)
        if not cfg.get("dry_run"):
            raise SystemExit(f"llama.cpp не знает архитектуру «{info['arch']}» из этой сборки — "
                             f"модель не запустится ни на одном сервере. Что сделать, написано "
                             f"в логе выше. Ничего не арендовано")
    if info["engine"] == hfmodels.ENGINE_LLAMACPP and info.get("no_llamacpp"):
        logf(f"⛔ В описании {info['repo_id']} сказано, что llama.cpp эту сборку не запускает:")
        logf(f"   «{info['no_llamacpp']}»")
        logf(f"   Ей нужен другой движок (ссылка в описании: {page}). Возьмите другую "
             f"GGUF-сборку этой модели.")
        if not cfg.get("dry_run"):
            raise SystemExit("эта сборка не запускается в llama.cpp (так сказано в её описании) — "
                             "сервер не арендован")
    if info["gated"] and not env.get("HF_TOKEN"):
        # Раньше это было предупреждение — и деплой шёл по всей очереди: на каждом
        # сервере скачивание падало, а комиссия за создание заказа списывалась
        for line in hf_access_help(info["repo_id"], "no_token", info.get("gated_mode")):
            logf(line)
        if not cfg.get("dry_run"):
            raise SystemExit(f"модель закрытая, а HF_TOKEN не задан — что сделать, написано "
                             f"в логе выше. Страница модели: {page}. Ничего не арендовано")
    if info["gated"] and env.get("HF_TOKEN"):
        # Токена мало: доступ к закрытой модели выдаётся аккаунту после того, как на её
        # странице приняли условия. Раньше это выяснялось уже на арендованных серверах —
        # гонка из трёх машин по $6/ч десять минут повторяла «Access denied»
        probe = cfg.get("gguf_file") or info.get("gguf_file") or "config.json"
        ok, why = hfmodels.can_download(info["repo_id"], probe, env["HF_TOKEN"])
        if ok is False:
            for line in hf_access_help(info["repo_id"], "bad_token" if why == "HTTP 401" else "terms",
                                       info.get("gated_mode")):
                logf(line)
            if not cfg.get("dry_run"):
                raise SystemExit(f"нет доступа к закрытой модели на Hugging Face ({why}) — что "
                                 f"сделать, написано в логе выше. Страница модели: {page}. "
                                 f"Ничего не арендовано")
        elif ok is None:
            logf(f"⚠️ не смог проверить доступ к закрытому репозиторию ({why}) — продолжаю")
        else:
            logf("доступ к закрытому репозиторию с вашим HF_TOKEN есть")

    # До аренды ничего не оплачивается, поэтому «Стоп» здесь срабатывает сразу
    check_stop(stop)
    rates = patient(clore.currency_rates, clore, logf, stop)
    balances = patient(lambda: wallet_balances(clore), clore, logf, stop)
    bal_usd = sum(amount * rates.get(cur, 0) for cur, amount in balances.items())
    logf(f"баланс {PROVIDERS[provider]['title']}: " + (", ".join(f"{amount:g} {cur}" for cur, amount in balances.items() if amount)
                             or "пусто") + f" (≈ ${bal_usd:.2f})")

    # Выгрузка экспертов в оперативку: работает только у llama.cpp и только для MoE.
    # Требование к карте падает в разы, зато появляется требование к объёму RAM.
    offload = info.get("cpu_moe") if info["engine"] == hfmodels.ENGINE_LLAMACPP else None
    cpu_moe = bool(cfg.get("cpu_moe")) and bool(offload)
    need_vram, need_ram = info["vram_gib"], 0
    if cpu_moe:
        need_vram, need_ram = offload["vram_gib"], offload["ram_gb"]
        logf(f"эксперты можно держать в оперативке: VRAM {info['vram_gib']} -> "
             f"{need_vram} GiB, зато нужно {need_ram} GB RAM "
             f"({info['moe']['experts']} экспертов, активны {info['moe']['active']})")
    elif cfg.get("cpu_moe"):
        logf("выгрузка экспертов не применима: нужна MoE-модель в GGUF (движок llama.cpp)")
    # Фильтры, которые пользователь задал на вкладке «Сервер». Список показывал серверы по
    # ним, а автоподбор деплоя искал по умолчаниям — и брал не тот сервер, что был первым
    # в списке, или не находил ни одного. Ниже расчётного требования не опускаем: модель
    # должна влезть, что бы ни стояло в поле
    need_disk = info["disk_gb"]
    if cfg.get("min_vram"):
        need_vram = max(need_vram, cfg["min_vram"])
    if cfg.get("min_disk"):
        need_disk = max(need_disk, cfg["min_disk"])
    if cfg.get("min_ram"):
        need_ram = max(need_ram, cfg["min_ram"])
    min_net = cfg["min_net"] if cfg.get("min_net") is not None else MIN_NET_DOWN_MBPS

    if info["engine"] == hfmodels.ENGINE_STRATA:
        need_ram = max(need_ram, info.get("strata_ram_gb") or 0)
    read_gpu, read_ram = hfmodels.token_read_gib(info["weights_gib"], info.get("moe"),
                                                 cpu_moe or info["engine"] == hfmodels.ENGINE_STRATA)
    offers = patient(lambda: find_offers(
        clore, need_vram, need_disk, cfg.get("max_price_usd"),
        forced_currency, cfg.get("gpu_filter"), order_type,
        min_net=min_net, download_gib=info["weights_gib"],
        engine=info["engine"], quant=info.get("precision"),
        allow_old_gpu=bool(cfg.get("allow_old_gpu")), allow_slow_region=bool(cfg.get("slow_region")),
        balance_usd=bal_usd or None, spread=bool(cfg.get("spread")),
        need_ram=need_ram, cpu_moe=cpu_moe,
        read_gpu_gib=read_gpu, read_ram_gib=read_ram,
        moe_fit=(hfmodels.moe_fit(info, info["weights_gib"],
                                  info["ctx"] if full_ctx else min(info["ctx"], hfmodels.MOE_CTX))
                 if cpu_moe else None),
        sort=cfg.get("sort") or "value"), clore, logf, stop)
    check_stop(stop)
    if full_ctx:
        # «только полный контекст»: серверы, куда весь контекст не влезает, не предлагаем —
        # та же оценка, что в списке UI. Выбранные руками проверит plan() перед арендой
        def full_fits(o):
            if info["engine"] == hfmodels.ENGINE_STRATA:
                return o["vram_gb"] / max(o.get("gpu_count") or 1, 1) >= info["vram_gib"]
            return hfmodels.server_ctx(info, o["vram_gb"], o.get("gpu_count") or 1, cpu_moe,
                                       full=True)["ctx"] >= info["ctx"]
        before = len(offers)
        offers = [o for o in offers if full_fits(o)]
        logf(f"только полный контекст ({info['ctx']}): подходит {len(offers)} серверов из {before}")
    picked = picked_servers(cfg)
    if picked:
        known = {int(o["id"]): o for o in offers}
        if not all(sid in known for sid in picked):
            # Выбранный руками сервер мог не пройти фильтры подбора (мало VRAM под этот
            # квант, медленная сеть, чёрный список) — ищем такие отдельно, без ограничений
            # (в том числе без чёрного списка и порога надёжности: раньше такой сервер
            # «не находился», и деплой врал, что его успели занять)
            by_hand = {"blacklist": (), "min_reliability": 0, "allow_slow_region": True}
            wide = find_offers(clore, 0, 0, None, forced_currency, None, order_type,
                               min_net=0, download_gib=info["weights_gib"], limit=10_000,
                               engine=info["engine"], quant=info.get("precision"),
                               allow_old_gpu=True, check_driver=False, **by_hand)
            for o in wide:
                if int(o["id"]) in picked:
                    known.setdefault(int(o["id"]), o)
            for sid in blacklist_ids() & set(picked) & set(known):
                logf(f"⚠️ сервер {sid} выбран вручную, хотя он в чёрном списке: раньше не поднялся "
                     f"или качал слишком медленно")
            # Список мог быть из кэша минутной давности, а у некоторых площадок
            # предложения на секунды пропадают из выдачи и возвращаются: из двух запросов
            # подряд один сервер то есть, то нет. Перед тем как объявить сервер пропавшим,
            # смотрим до трёх свежих списков
            for attempt in range(3):
                if all(sid in known for sid in picked) or not hasattr(clore, "marketplace"):
                    break
                if attempt:
                    nap(10, stop)
                clore.marketplace(fresh=True)
                for o in find_offers(clore, 0, 0, None, forced_currency, None, order_type,
                                     min_net=0, download_gib=info["weights_gib"], limit=10_000,
                                     engine=info["engine"], quant=info.get("precision"),
                                     allow_old_gpu=True, check_driver=False, **by_hand):
                    if int(o["id"]) in picked:
                        known.setdefault(int(o["id"]), o)
        gone = [sid for sid in picked if sid not in known]
        if gone:
            logf("не нашлись в маркетплейсе (заняты или сняты с продажи): "
                 + ", ".join(str(s) for s in gone))
        # порядок — тот, в котором серверы выбирали в UI: это очередь аренды, а не цены
        offers = [known[sid] for sid in picked if sid in known]
        for o in offers:
            if not o.get("gpu_ok"):
                logf(f"⚠️ сервер {o['id']} выбран вручную, но {o['gpu_note']}")
        far = [str(o["id"]) for o in offers if o.get("slow_region")]
        if far:
            logf(f"⚠️ серверы в Китае: {', '.join(far)}. Hugging Face оттуда обычно качается в разы "
                 f"медленнее заявленного — установка может не дождаться конца")
        sites = {}
        for o in offers:
            sites.setdefault(o.get("site"), []).append(str(o["id"]))
        for ids in sites.values():
            if cfg.get("race") and len(ids) > 1:
                logf(f"⚠️ серверы {', '.join(ids)} — на одном адресе и делят один канал: в гонке они "
                     f"тормозят друг друга, хватило бы одного")
        cap = cfg.get("max_price_usd")
        if cap:
            # сервер мог подорожать с тех пор, как его поставили в очередь: потолок — это потолок
            dear = [o for o in offers if (o.get("price_used") or 0) > cap]
            for o in dear:
                logf(f"сервер {o['id']} стоит ${o['price_used']:.3f}/ч — дороже потолка ${cap:g}/ч, пропускаю")
            offers = [o for o in offers if o not in dear]
            if dear and not offers:
                raise SystemExit(f"все выбранные серверы дороже потолка ${cap:g}/ч — поднимите "
                                 f"«Цена ≤ $/ч» на вкладке «Сервер» или выберите другие")
    if not offers and picked:
        msg = ("ни один из выбранных серверов недоступен: "
               + ", ".join(str(s) for s in picked)
               + ". Их успели арендовать или хост снял их с продажи — "
                 "обновите список на вкладке «Сервер» и выберите другие")
        tg(env, "⛔ " + msg)
        raise SystemExit(msg)
    if not offers:
        ceiling = bal_usd or 0
        msg = (f"на Clore нет подходящих серверов: нужно ≥{info['vram_gib']} GiB VRAM, "
               f"≥{info['disk_gb']} GB диска" +
               (f", цена ≤ ${cfg['max_price_usd']}/ч" if cfg.get("max_price_usd") else "") +
               (f", GPU содержит «{cfg['gpu_filter']}» — снимите фильтр, если таких машин нет"
                if cfg.get("gpu_filter") else "") +
               (". Карты, на которых vLLM не запускается (старее Ampere), отсеяны"
                if info["engine"] == hfmodels.ENGINE_VLLM else "") + ". "
               f"Баланс ${bal_usd:.2f}: оплата идёт по часам, поэтому отсеяны только "
               f"серверы дороже ${ceiling:.2f}/ч — на них не хватит и на час")
        tg(env, "⛔ " + msg)
        raise SystemExit(msg)

    # Выбранные руками серверы пробуем все: это и есть очередь, которую задал пользователь.
    # Автоподбору хватает пяти лучших — дальше по списку цена растёт быстрее, чем шансы.
    if not picked:
        # машины за одним адресом делят канал — автоподбору хватит одной с каждого
        seen_sites = set()
        offers = [o for o in offers if not (o.get("site") in seen_sites or seen_sites.add(o.get("site")))]
    candidates = offers if picked else offers[:TRY_OFFERS]
    if picked and len(candidates) > 1:
        logf(f"очередь аренды из {len(candidates)} серверов — пробую по порядку, "
             f"пока один не поднимется")
    for n, o in enumerate(candidates, 1):
        arch = f" ({o['arch']})" if o.get("arch") and o["arch"] not in o["gpu"] else ""
        logf(f"кандидат {n}: {o['id']} — {o['gpu_count']}x {o['gpu']}"
             f"{arch} ({o['vram_gb']} GiB VRAM) "
             f"${o['price_used']:.3f}/ч, диск {o['disk_gb']} GB, {o['net_down']:.0f} Mbps")
    if cfg.get("dry_run"):
        return {"status": "dry-run", "model": info, "offers": candidates}
    check_stop(stop)

    script, order_env = render_onstart(info, env, ctx=info["ctx"], gguf_file=cfg.get("gguf_file"))
    if info["engine"] == hfmodels.ENGINE_LLAMACPP:
        try:
            n_mtp = hfmodels.gguf_mtp_layers(info["repo_id"], order_env.get("GGUF_FILE"),
                                             env.get("HF_TOKEN") or None)
        except Exception:  # noqa — справочное: без MTP деплой идёт как раньше
            n_mtp = None
        if n_mtp and mtp_enabled(env, cfg):
            order_env["MTP"] = "1"
            order_env["MTP_N"] = str(mtp_draft_n(info))
            logf(f"в файле модели есть головы MTP ({n_mtp}) — включаю спекулятивное "
                 f"декодирование (SPEC_MTP в .env; 0 — выключить)")
        elif n_mtp:
            logf("в файле модели есть головы MTP, но спекулятивное декодирование выключено "
                 "настройкой SPEC_MTP=0")
        order_env["SPEC_NGRAM"] = "1" if ngram_enabled(env) else "0"
    command = build_command(script)
    image = cfg.get("image") or IMAGES[info["engine"]]
    # Раньше паролем были первые 32 символа ключа API, и он печатался в лог: кто видел
    # лог, получал две трети ключа. Теперь это отдельный случайный секрет на каждый
    # деплой, лежит он только в .env.
    ssh_password = cfg.get("ssh_password") or secrets.token_hex(16)
    if not re.fullmatch(r"[A-Za-z0-9_.:@=+-]{8,64}", ssh_password, re.ASCII):
        raise SystemExit("SSH-пароль: от 8 до 64 символов, только латинские буквы, цифры и _ . : @ = + -")
    if not cfg.get("dry_run") and not load_env().get("ORDER"):
        # рядом с работающим сервером лежит его пароль: новый запишет finish()
        save_env_keys({"SSH_PASSWORD": ssh_password})
    # entrypoint Clore читает пароль из переменной SSH_PASSWORD, поля заказа ему мало
    order_env["SSH_PASSWORD"] = ssh_password
    pubkey = ssh_pubkey(env)
    if pubkey:
        order_env["SSH_KEY"] = pubkey
        logf("в заказ добавлен ваш публичный ключ — вход по ssh без пароля")
    else:
        logf("публичного ключа нет, вход по паролю — он сохранён в .env (SSH_PASSWORD)")

    # Заказ могут отменить руками, пока он поднимается. Без этой проверки деплой принимал
    # отменённый сервер за неподнявшийся и молча арендовал следующего кандидата.
    race = bool(cfg.get("race")) and len(candidates) > 1

    no_ctx = []       # серверы, куда не влез полный контекст (см. none_fits)

    def plan(offer, lg):
        """Валюта, выгрузка экспертов и контекст под этот сервер. None — сервер не годится."""
        sid = offer["id"]
        currency, amount, usd = pick_currency(offer, balances, rates, forced_currency)
        if not amount:
            lg(f"сервер {sid}: нет цены в валюте {currency} — пропускаю")
            return None
        if balances.get(currency, 0) <= 0:
            lg(f"сервер {sid}: принимает только {currency}, а на этом кошельке пусто — пропускаю")
            return None
        # Выгружаем минимум необходимого: каждый слой в оперативке — это работа для CPU.
        # На большой карте выгрузка может не понадобиться вовсе, даже если включена.
        card_gib = offer["vram_gb"] / max(offer["gpu_count"], 1)
        use_moe = cpu_moe
        # «Не входит» — это не «не входит с полным контекстом»: контекст llama.cpp урежет
        # сам, и модель целиком на карте с контекстом поменьше в разы быстрее, чем эксперты
        # в оперативке. Раньше сравнивали с VRAM под полный контекст — и Qwen3-Coder-30B Q6
        # на 32 ГБ уезжал в RAM, хотя на карту влезал с контекстом ≈130k.
        gpu_ctx = (hfmodels.llama_fit_ctx(info, info["weights_gib"], offer["vram_gb"],
                                          offer.get("gpu_count") or 1) if offload else 0)
        if (not use_moe and offload and picked
                and gpu_ctx < min(AUTO_CTX_MIN, info["ctx"])
                and offload["vram_gib"] <= offer["vram_gb"]):
            # Сервер выбран вручную (например, пока стояла галочка «эксперты в RAM», а потом
            # её сняли), и модель в его карты целиком не входит. Арендовать его в обычном
            # режиме — заведомый OOM; если оперативки хватает, включаем выгрузку для него.
            if (offer.get("ram_gb") or 0) >= offload["ram_gb"]:
                lg(f"модель ({info['weights_gib']} GiB весов) не входит в {offer['vram_gb']} GiB VRAM "
                   f"даже с контекстом {min(AUTO_CTX_MIN, info['ctx'])} — "
                   f"на этом сервере включаю «эксперты в RAM» ({offer.get('ram_gb')} ГБ RAM)")
                use_moe = True
        n_cpu_moe = (hfmodels.cpu_moe_layers(offload, info["vram_gib"], offer["vram_gb"],
                                             card_gib=card_gib) if use_moe else 0)
        if n_cpu_moe:
            lg(f"эксперты {n_cpu_moe} слоёв из {offload['max_layers']} уедут в оперативку "
               f"({offer['vram_gb']} GiB VRAM против {info['vram_gib']} нужных)")
        elif use_moe:
            lg("карта вмещает модель целиком — выгрузка не нужна")
        # Контекст задают до выбора сервера, поэтому он может в карту и не влезть.
        # Подгоняем под фактическую VRAM: иначе OOM через полчаса после начала скачивания.
        gpu_weights = info["weights_gib"] - (n_cpu_moe * offload["per_layer_gib"]
                                             if n_cpu_moe else 0)
        llama = info["engine"] == hfmodels.ENGINE_LLAMACPP
        if info["engine"] == hfmodels.ENGINE_STRATA:
            if offer.get("cuda") and offer["cuda"] < hfmodels.STRATA_MIN_CUDA:
                lg(f"⛔ драйвер сервера тянет CUDA {offer['cuda']:g}, а Strata нужна "
                   f"{hfmodels.STRATA_MIN_CUDA:g}+ — не арендую")
                return None
            card = (offer.get("vram_gb") or 0) / max(offer.get("gpu_count") or 1, 1)
            if card and card < info["vram_gib"]:
                lg(f"⛔ у сервера карта на {card:g} GiB, а Strata нужна одна карта от "
                   f"{info['vram_gib']:g} GiB — не арендую")
                return None
            if offer.get("ram_gb") and offer["ram_gb"] < (info.get("strata_ram_gb") or 0):
                lg(f"⛔ у сервера {offer['ram_gb']} GB RAM, а Strata держит экспертов в оперативке: "
                   f"нужно {info['strata_ram_gb']} GB — не арендую")
                return None
            ctx = info["ctx"]
            oenv = {**order_env, "N_CPU_MOE": "0", "CTX": str(ctx),
                    "EXPECT_GPUS": str(int(offer.get("gpu_count") or 1)),
                    "EXPECT_VRAM_MIB": str(int(offer["vram_gb"] * 1024))}
            return {"currency": currency, "amount": amount, "usd": usd, "env": oenv,
                    "fit_ctx": ctx, "n_cpu_moe": 0}
        if llama:
            # Та же оценка, что в списке серверов UI: что подберёт сам llama.cpp (--fit).
            # Прежняя (vram_estimate + запас 10%) была слишком осторожной: Qwen3.8-27B Q8 на
            # RTX 5090D получала по ней 4096, а реально влезло 113664.
            fit_ctx = hfmodels.llama_fit_ctx(info, gpu_weights, offer["vram_gb"],
                                             offer.get("gpu_count") or 1)
            fits = fit_ctx >= hfmodels.CTX_FLOOR
            fit_ctx = max(fit_ctx, hfmodels.CTX_FLOOR)
            why_need = f"после весов ({round(gpu_weights, 1)} GiB) на кэш контекста не остаётся места"
        else:
            fit_ctx = hfmodels.ctx_for_vram(info["ctx"], info["kv_gib"], gpu_weights,
                                            offer["vram_gb"] / VRAM_HEADROOM,
                                            info.get("vocab") or 0)
            fit_need = hfmodels.vram_estimate(gpu_weights, info["kv_gib"] * fit_ctx / info["ctx"],
                                              info.get("vocab") or 0)
            fits = fit_need <= offer["vram_gb"]
            why_need = f"нужно {fit_need} GiB даже при {fit_ctx}"
        if not fits:
            # даже на минимальном контексте не влезает: бывает только при ручном выборе
            # сервера, фильтр такие предложения не пропускает. Раньше тут было только
            # предупреждение — и сервер арендовался, качал веса полчаса и падал по OOM
            why = (f"модель не влезает в {offer['vram_gb']} GiB VRAM ни при каком контексте "
                   f"({why_need})")
            if offload and not use_moe:
                why += (f", а для «эксперты в RAM» мало оперативки "
                        f"({offer.get('ram_gb') or '?'} ГБ из {offload['ram_gb']} нужных)")
            lg(f"⛔ {why} — не арендую")
            return None
        # Полный (нативный) контекст на llama.cpp подбирает сам движок (--fit) по
        # фактической памяти, а CTX — запасной вариант для сборок без подбора и оценка
        # для лога. Урезанный пользователем контекст остаётся точным -c: больше не просили.
        auto_ctx = llama and bool(info.get("ctx_max")) and info["ctx"] >= info["ctx_max"]
        if llama and n_cpu_moe:
            # эксперты в RAM: контекст не отдаём подбору на съедение (см. hfmodels.MOE_CTX)
            fit_ctx = max(hfmodels.moe_ctx(info, offer["vram_gb"], offer.get("gpu_count") or 1,
                                           full_ctx=full_ctx),
                          hfmodels.CTX_FLOOR)
        if full_ctx and fit_ctx < info["ctx"]:
            lg(f"⛔ полный контекст {info['ctx']} сюда не влезает (≈{fit_ctx}) — "
               f"включено «только полный контекст», не арендую")
            no_ctx.append(offer["id"])
            return None
        if full_ctx:
            auto_ctx = False     # ровно -c полного контекста: урезать его подбору нельзя
        if fit_ctx < info["ctx"]:
            lg(f"контекст на этом сервере ≈{fit_ctx} из {info['ctx']} — больше не влезает в "
               f"{offer['vram_gb']} GiB VRAM" + (" (точное значение подберёт llama.cpp)" if auto_ctx else
                                                "; нужен полный — берите карту крупнее"))
        oenv = {**order_env, "N_CPU_MOE": str(n_cpu_moe), "CTX": str(fit_ctx),
                # сервер сверит карты с заказанными до скачивания весов (check_gpus)
                "EXPECT_GPUS": str(int(offer.get("gpu_count") or 1)),
                "EXPECT_VRAM_MIB": str(int(offer["vram_gb"] * 1024))}
        if auto_ctx:
            # нижняя граница подбора — не выше оценки: иначе ради неё движок уведёт слои в RAM
            oenv.update(CTX_AUTO="1", CTX_MIN=str(fit_ctx if n_cpu_moe else min(AUTO_CTX_MIN, fit_ctx)))
        return {"currency": currency, "amount": amount, "usd": usd, "env": oenv,
                "fit_ctx": fit_ctx, "n_cpu_moe": n_cpu_moe}

    def rent(offer, p, lg, track):
        """
        Создаёт заказ и находит его номер. Возвращает номер заказа или None — тогда этот
        сервер пропускаем. track(oid) записывает заказ туда, откуда его найдёт отмена.
        """
        sid = offer["id"]
        lg(f"арендую сервер {sid} ({offer['gpu_count']}x {offer['gpu']}) за ${p['usd']:.3f}/ч "
           f"(списание {p['amount']:g} {p['currency']}/сутки)")
        # Запоминаем, какие заказы на этом сервере уже есть: иначе чужой (или свой прошлый)
        # заказ на том же сервере будет принят за только что созданный
        before = None
        for _ in range(4):
            wait_clore(clore, lg, stop)
            try:
                before = {int(o.get("id", -1)) for o in clore.my_orders()}
                break
            except CloreError as e:
                if not getattr(e, "not_sent", False):
                    break
                lg(f"список заказов не прочитался ({e}) — жду и повторяю")
        if before is None:
            before = set()
        before |= live_orders()        # заказ соседнего деплоя — не наш
        http500 = False
        for attempt in range(4):
            # Clore на паузе (лимит частоты или сбой связи) — ждём её, а не пропускаем
            # сервер: раньше вся очередь «пропускалась» за одну секунду
            wait_clore(clore, lg, stop)
            # С этого места заказ может существовать и оплачиваться, а его номера у нас
            # ещё нет. Поэтому сервер помечаем ДО запроса (PENDING_SERVER): что бы ни
            # случилось дальше — Ctrl+C, закрытое окно, сбой сети, — stop.py найдёт заказ.
            track(None, sid)
            try:
                clore.create_order(
                    server_id=sid, image=image, currency=p["currency"], order_type=order_type,
                    ports={22: "tcp", API_PORT: "tcp", STATUS_PORT: "tcp"},
                    env=p["env"], command=command,
                    ssh_password=ssh_password, ssh_key=pubkey,
                    # обычный образ (nvidia/cuda) не содержит sshd и долгоживущего процесса —
                    # без entrypoint Clore контейнер не держится и SSH недоступен
                    autossh_entrypoint=True,
                    spot_price=p["amount"] if order_type == "spot" else None,
                    required_price=p["amount"],
                    # Clore размер диска не спрашивает, другим площадкам он нужен заранее
                    disk_gb=need_disk,
                )
                unsure = False
                break
            except CloreError as e:
                if getattr(e, "uncertain", False):
                    # Ответ не дошёл, а запрос мог: заказ, возможно, создан и уже
                    # тарифицируется. Не уходим к следующему серверу, а ищем его ниже.
                    lg(f"сервер {sid}: {e} — ответ Clore не получен, проверяю, не создался ли заказ")
                    unsure = True
                    http500 = "HTTP 500" in str(e)
                    break
                track(None, None)
                if getattr(e, "not_sent", False) and attempt < 3:
                    # запрос точно не выполнен — сервер ни при чём, пробуем его же ещё раз
                    lg(f"сервер {sid}: Clore просит подождать ({e}) — повторю этот же сервер")
                    nap(5 * (attempt + 1), stop)
                    continue
                lg(f"сервер {sid}: {e} — пропускаю")
                return None
        polls = 0            # сколько раз список заказов реально прочитался
        for n in range(8):
            if n:
                time.sleep(POLL)
            try:
                orders = [o for o in clore.my_orders()
                          if int(o.get("si", -1)) == int(sid) and not o.get("expired")
                          and int(o.get("id", -1)) not in before]
            except CloreError as e:
                lg(f"не смог прочитать список заказов ({e}) — повторяю")
                continue
            polls += 1
            if orders:
                found = max(orders, key=lambda o: o.get("ct") or 0)
                track(found["id"], sid)
                lg(f"заказ {found['id']} создан на сервере {sid}")
                history.record("rent", order=found["id"], server=sid, provider=provider,
                               gpu=offer.get("gpu"), gpu_count=offer.get("gpu_count"),
                               vram_gb=offer.get("vram_gb"), ram_gb=offer.get("ram_gb"),
                               repo=info["repo_id"], gguf=p["env"].get("GGUF_FILE") or None,
                               engine=info["engine"], price_usd=round(p["usd"], 4),
                               ctx_pred=p["fit_ctx"], ctx_model=info.get("ctx"),
                               n_cpu_moe=p["n_cpu_moe"] or None, tps_est=offer.get("tps_est"),
                               dl_hours=offer.get("download_hours"))
                # сторож — сразу после аренды: закроют окно деплоя посреди скачивания, и
                # без него заказ оплачивался бы, пока о нём не вспомнят
                if not cfg.get("no_idle_watch"):
                    try:
                        import idlewatch
                        idlewatch.ensure_running(lambda m: None)
                    except Exception:  # noqa — страховка, не условие деплоя
                        pass
                return found["id"]
            if unsure and polls >= 3:
                break
        if unsure and polls >= 3:
            # список читался, а заказа в нём нет — значит, запрос до Clore не дошёл
            track(None, None)
            if http500:
                # HTTP 500 не зависит от сервера (чаще всего слишком длинная команда
                # заказа) — перебирать остальных кандидатов бессмысленно
                raise SystemExit("Clore отвечает HTTP 500 на создание заказа — проблема "
                                 "не в сервере. Чаще всего это слишком длинная команда заказа")
            lg(f"сервер {sid}: заказ не создался — пропускаю")
            return None
        # Либо Clore подтвердил создание, а заказа в списке нет, либо список так и не
        # удалось прочитать. Идти дальше нельзя: заказ может тарифицироваться, и следующий
        # сервер стал бы вторым оплачиваемым. Пометка PENDING_SERVER остаётся в .env.
        msg = (f"заказ на сервер {sid} мог быть создан, но найти его в списке заказов не "
               f"удалось. Он может тарифицироваться: проверьте вкладку «Заказы» или "
               f"запустите python stop.py — он найдёт заказ по номеру сервера")
        tg(env, "⛔ " + msg)
        raise SystemExit(msg)

    def none_fits(tried):
        """Почему не арендовали ничего, если причина одна на всех, — иначе None."""
        if tried and len(no_ctx) >= tried:
            return (f"полный контекст {info['ctx']} не влезает ни на один из {tried} серверов — заказов "
                    f"не было. Снимите «только полный контекст» на вкладке «Сервер» (--full-ctx в "
                    f"консоли), возьмите квант поменьше или карты крупнее")
        return None

    def bring_up(offer, p, oid, lg, stp, report=None, on_access=None):
        """
        Ждёт, пока заказ получит адрес и модель ответит. Ничего не отменяет — это решает
        вызывающий. Возвращает dict: status = ready | fail, плюс подробности.
        """
        ready = wait_order_ready(clore, oid, lg, stop=stp)
        if not ready:
            return {"status": "fail", "why": f"не выдал адрес за {ORDER_TIMEOUT // 60} мин",
                    "reason": "сервер не стартовал"}
        _, acc = ready
        host = acc["host"]
        # регион виден только сейчас — раньше Clore его не сообщает
        hit = host_excluded(host, exclude_hosts)
        if hit:
            return {"status": "fail", "why": f"исключённый регион ({host} содержит «{hit}»)",
                    "reason": "исключённый регион"}
        api_url = f"http://{host}:{acc['ports'][API_PORT]}/v1"
        ssh_port = acc["ports"].get(22, 22)
        ssh = f"ssh -p {ssh_port} root@{host}"
        if on_access:
            on_access(api_url, ssh)
        lg(f"контейнер поднят. API будет на {api_url}; {ssh}"
           + ("" if pubkey else " (пароль — SSH_PASSWORD в .env)"))
        sign = wait_alive(host, acc["ports"], api_url, api_key, lg, stop=stp)
        if not sign:
            return {"status": "fail", "why": f"контейнер молчал {SILENT_LIMIT // 60} мин после аренды",
                    "reason": "контейнер не отвечал", "blacklist": True}
        lg(f"сервер отвечает ({sign})")
        # Фиксированных 90 минут не хватает большим моделям: 150+ ГиБ по реальному каналу
        # качаются полтора часа, и деплой падал по таймауту, уже почти доехав.
        api_timeout = max(API_TIMEOUT, int(offer.get("download_hours", 0) * 3600 * 2.5) + 30 * 60)
        # Сколько скачалось и за какое время — в журнал по адресу хоста: в следующий раз подбор
        # будет знать настоящую скорость, а не заявленную
        dl, full = [], (info.get("weights_gib") or 0) * GIB_BYTES

        def seen(d):
            if d.get("stage") == "download" and d.get("bytes") is not None:
                if dl and d["bytes"] < dl[-1][1]:
                    dl.clear()                       # скачивание началось заново
                if not full or d["bytes"] < full * 0.95:
                    dl.append((time.time(), d["bytes"]))
            if report:
                report(d)

        def note_speed():
            if len(dl) > 1 and dl[-1][0] - dl[0][0] >= 90 and offer.get("site"):
                mbps = (dl[-1][1] - dl[0][1]) * 8 / (dl[-1][0] - dl[0][0]) / 1e6
                history.record("net", site=offer["site"], mbps=round(mbps, 1), server=offer["id"],
                               claimed=round(offer.get("net_down") or 0), location=offer.get("location") or None)

        # Сравниваем именно с «ready»: wait_api возвращает непустую строку и при отказе.
        fail_box = []
        try:
            outcome = wait_api(api_url, api_key, lg, timeout=api_timeout,
                               ssh_host=host, ssh_port=ssh_port,
                               total_gib=info.get("weights_gib"),
                               status_port=acc["ports"].get(STATUS_PORT), stop=stp, report=seen,
                               net_mbps=net_est_of(offer), fail_box=fail_box)
        finally:
            note_speed()
        if outcome == "ready":
            sp = acc["ports"].get(STATUS_PORT)
            st_url = f"http://{host}:{sp}/" if sp else None
            why_cpu = cpu_fallback(st_url, info, n_cpu_moe=p.get("n_cpu_moe"))
            if why_cpu:
                # Модель отвечает, но считает её процессор: 1 ток/с вместо десятков. Это
                # поломка хоста (драйвер, CUDA), а не модели — на другом сервере поднимется
                return {"status": "fail", "reason": "движок без видеокарты", "blacklist": True,
                        "why": why_cpu}
            return {"status": "ready", "api_url": api_url, "ssh": ssh, "status_url": st_url}
        if outcome == "slow":
            # канал оказался в разы медленнее заявленного — сервер негодный
            return {"status": "fail", "why": "скачивание в разы медленнее заявленного",
                    "reason": "медленная сеть", "blacklist": True}
        # Не поднялся. Логи забираем до отмены: вместе с контейнером исчезнут и они
        tail = remote_tail(host, ssh_port, lines=40 if outcome == "failed" else 12)
        if outcome == "failed":
            # установочный скрипт сам сообщил об ошибке — ждать застоя незачем
            if any("нет доступа к" in f or "на Hugging Face нет" in f for f in fail_box):
                # Один сервер — ещё не приговор: у хоста бывает зеркало или сбой CDN. Так «файла
                # нет» с одной карты остановило гонку, хотя соседняя этот файл уже скачала
                seen, _ = hfmodels.can_download(info["repo_id"], info.get("gguf_file") or "config.json",
                                                env.get("HF_TOKEN") or None)
                if seen is not False:
                    return {"status": "fail", "reason": "сервер не видит Hugging Face",
                            "why": "сервер получил от Hugging Face отказ, хотя с этого компьютера файл "
                                   "доступен — дело в сервере"}
            if any("нет доступа к" in f for f in fail_box):
                # закрытая модель: на любом другом сервере будет то же самое
                return {"status": "fail", "reason": "нет доступа к модели", "access_denied": True,
                        "why": "Hugging Face не даёт скачать закрытую модель"}
            if any("на Hugging Face нет" in f for f in fail_box):
                # нет такого репозитория или файла — на любом сервере будет то же самое
                why = next(f for f in fail_box if "на Hugging Face нет" in f)
                return {"status": "fail", "reason": "файла нет на Hugging Face",
                        "why": why.replace("ОШИБКА: ", ""),
                        "fatal": f"{why.replace('ОШИБКА: ', '')} — проверьте ссылку на модель и "
                                 f"выбранный квант. Остальные серверы не пробую"}
            if any("карты не совпадают" in f for f in fail_box):
                # хост выдал не то, что сдавал: в чёрный список и к следующему
                why = next(f for f in fail_box if "карты не совпадают" in f)
                return {"status": "fail", "reason": "не те карты", "blacklist": True,
                        "why": why.replace("ОШИБКА: ", "")}
            if any("движок не запустился" in f for f in fail_box):
                if tail:
                    lg("последние строки логов сервера:\n" + tail)
                for f in fail_box:
                    if "движок не запустился" in f:
                        lg(f"причина: {f}")
                if any("unknown pre-tokenizer" in f for f in fail_box):
                    # на остальных серверах та же сборка llama.cpp
                    return {"status": "fail", "reason": "движок старее модели",
                            "why": "llama.cpp не знает токенизатор этой модели",
                            "fatal": f"сборка llama.cpp не знает токенизатор {info['repo_id']} — нужна новее. "
                                     f"Попробуйте LLAMA_TAG=master в .env"}
                if any(re.search(r"not a model size Strata knows|files cannot be used as they are", f, re.I)
                       for f in fail_box):
                    # движок не знает саму модель — на любом другом сервере ответ тот же
                    return {"status": "fail", "reason": "Strata не знает эту модель",
                            "why": "Strata не поднимает модель такого размера",
                            "fatal": f"Strata не поднимает {info['repo_id']}: такого размера модели она "
                                     f"не знает. Выберите в карточке модели движок «llama.cpp» "
                                     f"(в консоли --engine llamacpp) и разверните заново"}
                if any(re.search(r"driver version is insufficient|cudaErrorInsufficientDriver|"
                                 r"no CUDA-capable|CUDA driver", f, re.I) for f in fail_box):
                    # драйвер хоста старее, чем нужно движку: на другом сервере поднимется
                    return {"status": "fail", "reason": "старый драйвер", "blacklist": True,
                            "why": "драйвер хоста не тянет CUDA движка"}
                if any(re.search(r"no host memory|not enough (host )?memory", f, re.I) for f in fail_box):
                    # Strata закрепляет экспертов в RAM: на сервере с памятью побольше поднимется
                    return {"status": "fail", "reason": "не хватило оперативки",
                            "why": "движку не хватило оперативки на экспертов модели"}
                if any(re.search(r"не хватило видеопамяти|out of memory|failed to allocate|unable to allocate|cudaMalloc",
                                 f, re.I) for f in fail_box):
                    # нехватка видеопамяти — дело в сервере и контексте, а не в модели:
                    # на сервере с запасом памяти она может подняться
                    return {"status": "fail", "reason": "не хватило видеопамяти",
                            "why": "движку не хватило видеопамяти на веса и контекст"}
                # движок упал при загрузке скачанных весов: дело в модели, а не в сервере
                return {"status": "fail", "reason": "движок не запустился", "model_problem": True,
                        "arch_unknown": any("unknown model architecture" in f for f in fail_box),
                        "why": "движок не смог загрузить скачанную модель"}
            if any("нет доступа в интернет" in f for f in fail_box):
                # поломка хоста, а не модели: в чёрный список и к следующему серверу
                return {"status": "fail", "reason": "у хоста нет интернета", "blacklist": True,
                        "why": "сервер не может скачать веса: у него нет выхода в интернет"}
            if tail:
                lg("последние строки логов сервера:\n" + tail)
            return {"status": "fail", "reason": "ошибка установки", "setup_failed": True,
                    "why": "установка на сервере завершилась ошибкой"}
        if outcome == "blind":
            return {"status": "fail", "reason": "нет связи",
                    "why": f"сервер {BLIND_TIMEOUT // 60} мин не отвечал на опросы"}
        if tail:
            lg("последние строки логов сервера:\n" + tail)
        return {"status": "fail", "reason": "завис",
                "why": f"за {STALL_TIMEOUT // 60} мин на сервере ничего не изменилось",
                # движок упал на уже скачанных весах — дело, скорее всего, в модели или
                # контексте, и на другом сервере будет то же самое
                "model_problem": outcome == "stalled-engine"}

    def drop(oid, sid, res, lg):
        """Отменить неудачный заказ; сервер с явной поломкой — в чёрный список."""
        history.record("fail", order=oid, server=sid, reason=res.get("reason"), why=res.get("why"))
        if res.get("blacklist"):
            blacklist_add(sid, res["why"])
        # Причина отмены уходит в Clore как жалоба на хост, поэтому передаём её только
        # при настоящей поломке сервера, а не когда он просто проиграл или не подошёл
        return cancel_order_safe(clore, oid, res["reason"][:64] if res.get("blacklist") else None, lg)

    def finish(offer, p, oid, api_url, ssh, status_url=None):
        """Модель поднялась: замер скорости, OpenCode, итог в лог и Telegram."""
        sid = offer["id"]
        # Номер и «поднялся» — первым делом, до замеров. Раньше запись шла последней: окно,
        # закрытое во время замеров, или нечитаемый конфиг OpenCode оставляли рабочий сервер
        # без неё, и сторож через 3 часа отменял его как «так и не поднялся»
        before = prev_state(load_env())
        track.drop(oid, ORDER=str(oid), SERVER=str(sid), API_URL=api_url, SSH=ssh, PROVIDER=provider,
                   MODEL_REPO=info["repo_id"], MODEL_NAME=MODEL_NAME, ENGINE=info["engine"],
                   CTX=str(p["fit_ctx"]), SSH_PASSWORD=ssh_password)
        try:
            return _finish(offer, p, oid, api_url, ssh, status_url)
        except DeployStopped:
            track.back(oid, **back_to(before))     # вызывающий отменит заказ и снимет его с учёта
            raise

    def _finish(offer, p, oid, api_url, ssh, status_url):
        """Замеры, OpenCode и итог — модель уже отвечает и записана как текущая."""
        sid, usd, amount, currency = offer["id"], p["usd"], p["amount"], p["currency"]
        history.record("ready", order=oid, server=sid, api_url=api_url)
        # контекст мог подобрать сам движок — в .env и OpenCode пишем фактический
        real_ctx = order_model("", {}, api_url, api_key).get("ctx") or 0
        if real_ctx and real_ctx != p["fit_ctx"]:
            logf(f"контекст на сервере: {real_ctx}")
            p = {**p, "fit_ctx": real_ctx}
            if str(load_env().get("ORDER") or "") == str(oid):   # соседний деплой не успел раньше
                save_env_keys({"CTX": str(p["fit_ctx"])})
        # «Стоп» во время замеров — тоже остановка этого деплоя: вызывающий отменит заказ
        check_stop(stop)
        speed = bench(api_url, api_key)
        check_stop(stop)
        if p["n_cpu_moe"]:
            # С экспертами в оперативке первый замер нечестно низкий: файл ещё не весь
            # в страничном кэше, и часть экспертов читается с диска. Замерено на живом
            # сервере: 8 ток/с сразу после старта против 19 через минуту прогрева.
            speed = max(speed or 0, bench(api_url, api_key) or 0) or None
        pp = bench_prompt(api_url, api_key)
        check_stop(stop)
        tool_ok, tool_detail = tool_probe(api_url, api_key)
        place = server_placement(status_url)
        check_stop(stop)
        opencode_ok = False
        # при пакетных прогонах переключать OpenCode на каждую проверяемую модель незачем
        if not cfg.get("skip_opencode"):
            try:
                update_opencode(api_url, api_key, info["repo_id"].split("/")[-1], logf,
                                ctx=p["fit_ctx"], engine=info["engine"],
                                timeout_ms=request_timeout_ms(p["fit_ctx"], pp),
                                reasoning=(bool(info.get("reasoning_parser"))
                                           if info["engine"] == hfmodels.ENGINE_VLLM
                                           else True if info["engine"] == hfmodels.ENGINE_STRATA else None))
                opencode_ok = True
            except Exception as e:  # noqa — чужой конфиг не повод считать деплой неудачным
                logf(f"⚠️ OpenCode не обновлён ({e.__class__.__name__}: {e}) — модель при этом работает: {api_url}")
        history.record("ready", order=oid, server=sid, api_url=api_url, ctx_real=p["fit_ctx"],
                       tps=round(speed, 1) if speed else None, pp_tps=round(pp) if pp else None,
                       tool_call={True: "ok", False: "fail"}.get(tool_ok, "unknown"),
                       tool_detail=tool_detail, offload=place.get("offload"))
        blacklist_remove(sid)            # поднялся — значит, хост рабочий, что бы о нём ни думали
        if not cfg.get("no_idle_watch"):
            try:
                import idlewatch
                idlewatch.ensure_running(logf)
            except Exception as e:  # noqa — сторож — страховка, деплой без него не ломается
                logf(f"сторож простоя не запустился: {e}")
        # Баланс нужен только для справочной строки. Разовый сбой сети здесь не должен
        # ронять полностью удавшийся деплой.
        try:
            bals = wallet_balances(clore)
            bal = sum(a * rates.get(cur, 0) for cur, a in bals.items())
        except CloreError as e:
            logf(f"баланс не прочитался ({e}) — на результат деплоя это не влияет")
            bal = 0.0
        hours = f"{bal / usd:.0f} ч" if bal and usd else "?"
        msg = [f"✅ {info['repo_id']} готова",
               f"Base URL: {api_url}", f"Модель в API: {MODEL_NAME}", f"Движок: {info['engine']}"]
        if speed:
            est = offer.get("tps_est")
            line = f"Скорость: {speed:.0f} ток/с"
            if est:
                line += f" (прогноз {est:.0f})"
            msg.append(line)
            if est and speed < est * SPEED_LOW_RATIO:
                msg.append(f"⚠️ скорость в {est / speed:.1f} раза ниже прогноза — "
                           + (place.get("why_slow") or "возможно, часть модели работает на CPU "
                              "или карта занята чем-то ещё"))
        if pp:
            full = p["fit_ctx"] / pp * PP_LONG_SLOWDOWN
            msg.append(f"Обработка промпта: {pp:.0f} ток/с — весь контекст ({p['fit_ctx']}) "
                       f"≈ {_dur(full)}")
        if place.get("offload"):
            msg.append(f"Слои на GPU: {place['offload']}")
        if tool_ok:
            msg.append(f"Вызов инструментов: работает ({tool_detail})")
        elif tool_ok is False:
            msg.append(f"⚠️ Вызов инструментов НЕ работает: {tool_detail}. OpenCode и Claude Code "
                       f"с этой моделью работать не смогут — нужна другая сборка модели")
        else:
            msg.append(f"Вызов инструментов: не проверен — {tool_detail}")
        msg += [f"Сервер: {offer['gpu_count']}x {offer['gpu']}, ${usd:.3f}/ч "
                f"(списание {amount:g} {currency})",
                f"SSH: {ssh}", f"Баланс: ≈${bal:.2f} (~{hours})"]
        if opencode_ok:
            msg.append("Модель добавлена в OpenCode (" + ", ".join(OPENCODE_CFG_USED)
                       + ") — перезапустите его.")
        # итог нужен в логе, а не только в Telegram: бот настроен далеко не у всех
        for line in msg:
            logf(line)
        tg(env, "\n".join(msg))
        return {"status": "ready", "order": oid, "server": sid, "api_url": api_url, "ssh": ssh,
                "model": info, "speed": speed, "price_usd": usd, "pay_amount": amount,
                "currency": currency, "balance_usd": round(bal, 2), "offer": offer}

    track = cfg["track"] if cfg.get("track") else Tracker(provider, cfg.get("job"))
    if race:
        return _deploy_race(candidates, plan, rent, bring_up, drop, finish, clore, env,
                            info, stop, logf, none_fits, track)

    # ── по очереди: не поднялся первый — берём следующий ──
    tried = setup_fails = 0
    for offer in candidates:
        check_stop(stop)
        tried += 1
        sid = offer["id"]
        if len(candidates) > 1:
            logf(f"— попытка {tried} из {len(candidates)}: сервер {sid}")
        p = plan(offer, logf)
        if not p:
            continue
        oid = None
        try:
            oid = rent(offer, p, logf, track)
            if not oid:
                continue
            check_stop(stop)
            tg(env, f"🚀 Clore: заказ {oid}, {offer['gpu_count']}x {offer['gpu']} "
                    f"({offer['vram_gb']} GiB VRAM), ${p['usd']:.3f}/ч (списание {p['amount']:g} "
                    f"{p['currency']}).\nСтавлю {info['engine']} и качаю {info['repo_id']} "
                    f"({info['weights_gib']} GiB).")
            res = bring_up(offer, p, oid, logf, stop)
            if res["status"] == "ready":
                return finish(offer, p, oid, res["api_url"], res["ssh"], res.get("status_url"))
        except DeployStopped:
            # Остановили — отменяем заказ, который арендовал ЭТОТ деплой, и только его.
            # Раньше остановку обслуживал обработчик кнопки по номеру из .env: он мог
            # отменить чужой работающий сервер, а заказ, создававшийся в эту секунду,
            # оставался оплачиваться.
            if oid:
                logf(f"деплой остановлен — отменяю заказ {oid}")
                if cancel_order_safe(clore, oid, None, logf) is None:
                    track.drop(oid)
                    logf(f"заказ {oid} отменён")
                else:
                    logf(f"⛔ заказ {oid} отменить не удалось — он оплачивается. Отмените его "
                         f"на вкладке «Заказы» или через stop.py")
            elif track.pending:
                cancel_pending(env, logf, only=track.pending)
            raise
        except KeyboardInterrupt:
            if oid:
                logf(f"⚠️ прервано. Заказ {oid} НЕ отменён и продолжает оплачиваться. "
                     f"Отменить: python stop.py")
            else:
                logf(f"⚠️ прервано во время аренды сервера {sid}: заказ мог успеть создаться. "
                     f"Запустите python stop.py — он проверит и отменит")
            raise
        # Заказ могли отменить снаружи (stop.py, вкладка «Заказы»): тогда «сервер не поднялся» —
        # это не сбой, и арендовать следующий нельзя
        if not track.has(oid):
            err = cancel_order_safe(clore, oid, None, logf)
            raise SystemExit(f"заказ {oid} отменён извне — очередь серверов дальше не идёт"
                             + (f". ⛔ Он ещё оплачивается: {err}" if err else ""))
        logf(f"⛔ сервер {sid}: {res['why']} — отменяю заказ {oid}")
        history.record("fail", order=oid, server=sid, reason=res.get("reason"), why=res.get("why"))
        if res.get("blacklist"):
            blacklist_add(sid, res["why"])
        # отмена не прошла — дальше нельзя: второй сервер оплачивался бы вместе с первым
        cancel_or_halt(clore, env, oid, res["reason"] if res.get("blacklist") else None, logf)
        track.drop(oid)
        if res.get("access_denied"):
            for line in hf_access_help(info["repo_id"], "terms", info.get("gated_mode")):
                logf(line)
            msg = (f"нет доступа к закрытой модели {info['repo_id']} — остальные серверы очереди "
                   f"не пробую, там было бы то же самое. Что сделать, написано в логе выше")
            tg(env, "⛔ " + msg)
            raise SystemExit(msg)
        if res.get("fatal"):
            tg(env, "⛔ " + res["fatal"])
            raise SystemExit(res["fatal"])
        if res.get("model_problem"):
            msg = (f"⛔ модель скачалась, но движок не запустился на сервере {sid} — похоже, "
                   f"дело в модели или контексте, а не в сервере. Остальные серверы очереди "
                   f"не пробую: там было бы то же самое. Логи — выше")
            tg(env, msg)
            raise SystemExit(msg)
        if res.get("setup_failed"):
            setup_fails += 1
            if setup_fails >= 2:
                msg = ("⛔ установка упала с ошибкой на двух серверах подряд — похоже, дело "
                       "не в серверах. Остальные не пробую. Логи — выше")
                tg(env, msg)
                raise SystemExit(msg)
        if tried < len(candidates):
            logf("беру следующий сервер очереди")

    msg = none_fits(tried) or f"не удалось арендовать ни один из {tried} серверов"
    tg(env, "⛔ " + msg)
    raise SystemExit(msg)


# Гонка: сколько серверов держим, даже если они отстают от лидера, — на случай, если
# лидер упадёт уже на запуске движка. И во сколько раз прогноз окончания скачивания может
# быть хуже, чем у лидера, прежде чем сервер отменяем, чтобы не платить за него зря.
RACE_KEEP = 2
RACE_CULL_RATIO = 1.5
RACE_CULL_SLACK = 120           # секунд: разницу меньше этой отставанием не считаем
RACE_CULL_AFTER = 3 * 60        # столько сервер должен прокачать, прежде чем его судить


def _deploy_race(candidates, plan, rent, bring_up, drop, finish, clore, env, info, stop, logf,
                 none_fits=lambda n: None, track=None):
    """
    Параллельная установка: арендуем все выбранные серверы сразу, побеждает тот, где модель
    поднялась первой, остальные отменяем. Аренда считается по фактическому времени, поэтому проигравшие
    стоят минуты, а не часы. Номера всех заказов гонки лежат в .env (RACE_ORDERS), чтобы
    stop.py отменил их, даже если этот процесс упадёт.
    """
    track = track or Tracker(provider_of(env))
    total = (info.get("weights_gib") or 0) * GIB_BYTES

    logf(f"параллельная установка на {len(candidates)} серверах: побеждает первый, где модель "
         f"поднимется, остальные отменяю. Платите только за фактическое время")
    racers = {}           # oid -> состояние
    winner = None
    try:
        # 1. арендуем всех. create_order у Clore не чаще раза в 5 с — это займёт минуту-две
        for offer in candidates:
            check_stop(stop)
            # stop.py из другого окна уже отменил всё, что успели взять: брать новые нельзя
            if track.halted.is_set() or (track.orders and not track.alive()):
                raise SystemExit("заказы параллельной установки отменены извне — новые серверы не арендую")
            sid = offer["id"]
            lg = (lambda s: (lambda m: logf(f"[{s}] {m}")))(sid)
            p = plan(offer, lg)
            if not p:
                continue
            oid = rent(offer, p, lg, track)
            if oid:
                if track.halted.is_set():
                    raise SystemExit("заказы параллельной установки отменены извне — новые серверы не арендую")
                racers[int(oid)] = {"offer": offer, "p": p, "sid": sid, "lg": lg, "res": None,
                                    "cull": False, "bytes": 0, "rate": None, "stage": None,
                                    "dl0": None, "t0": time.time()}
        if not racers:
            raise SystemExit(none_fits(len(candidates))
                             or f"не удалось арендовать ни один из {len(candidates)} серверов")
        tg(env, f"🚀 Clore: гонка на {len(racers)} серверах — {info['repo_id']} "
                f"({info['weights_gib']} GiB). Оставлю самый быстрый")
        done = threading.Event()

        def run(oid):
            r = racers[oid]
            stp = lambda: bool(stop and stop()) or done.is_set() or r["cull"]  # noqa: E731

            def rep(d):
                # Скорость для отсева — средняя с начала скачивания, а не между двумя
                # соседними опросами: одиночный замер шумит, и сервер, начавший качать за
                # секунды до опроса, выглядел в десять раз медленнее, чем есть
                r["stage"], r["bytes"] = d.get("stage"), d.get("bytes") or 0
                if r["stage"] != "download":
                    return
                now = time.time()
                if r["dl0"] is None or r["bytes"] < r["dl0"][1]:
                    r["dl0"] = (now, r["bytes"])
                elif now > r["dl0"][0]:
                    r["rate"] = (r["bytes"] - r["dl0"][1]) / (now - r["dl0"][0])

            try:
                r["res"] = bring_up(r["offer"], r["p"], oid, r["lg"], stp, report=rep)
            except DeployStopped:
                r["res"] = {"status": "stopped"}
            except Exception as e:  # noqa — сбой одного участника не должен валить гонку
                r["res"] = {"status": "fail", "why": f"ошибка: {e}", "reason": "ошибка деплоя"}

        threads = {oid: threading.Thread(target=run, args=(oid,), daemon=True) for oid in racers}
        for t in threads.values():
            t.start()

        finished = set()
        broken = 0             # на скольких серверах движок упал на уже скачанных весах
        last_board = 0
        while True:
            if stop and stop():
                raise DeployStopped("деплой остановлен вручную")
            # отменённые по одному на вкладке «Заказы»: ждать их ответа незачем
            here = set(env_list(load_env(), "RACE_ORDERS"))
            for oid, r in racers.items():
                if oid not in finished and oid in track.orders and str(oid) not in here and not r["cull"]:
                    r["cull"] = True
                    track.drop(oid)
                    r["lg"](f"заказ {oid} отменён вручную — продолжаю без него")
            for oid, r in racers.items():
                if oid in finished or r["res"] is None:
                    continue
                finished.add(oid)
                res = r["res"]
                if r["cull"]:
                    continue        # заказ уже отменён: даже если сервер успел ответить, он не победитель
                if res["status"] == "ready" and winner is None:
                    winner = oid
                    done.set()
                    r["lg"]("🏁 модель поднялась первой — этот сервер и оставляю")
                elif res["status"] == "fail":
                    r["lg"](f"⛔ {res['why']} — отменяю заказ {oid}")
                    if drop(oid, r["sid"], res, r["lg"]) is None:
                        track.drop(oid)
                    if res.get("model_problem"):
                        broken += 1
                        r["lg"]("движок упал на скачанных весах — похоже, дело в модели; "
                                "на остальных серверах, скорее всего, будет то же")
                        if broken >= 2:
                            # один сбой бывает и из-за хоста, два одинаковых — уже нет:
                            # остальные только доплачивали бы за то же самое
                            done.set()
                            raise SystemExit("движок упал на скачанной модели на двух серверах — дело "
                                             "в модели, контексте или движке. Гонка остановлена, все "
                                             "её заказы отменены. Причина — в логе выше")
                    if res.get("arch_unknown"):
                        # llama.cpp не знает архитектуру файла — на других серверах тот же
                        # llama.cpp, ждать их бессмысленно: гонку заканчиваем сразу
                        for line in arch_help(info):
                            logf(line)
                        done.set()
                        raise SystemExit("llama.cpp не знает архитектуру этой сборки — все серверы "
                                         "гонки отменены. Что сделать, написано в логе выше")
                    if res.get("fatal"):
                        # на других серверах гонки будет то же самое — заканчиваем сразу
                        done.set()
                        raise SystemExit(res["fatal"] + " (все серверы гонки отменены)")
                    if res.get("access_denied"):
                        # закрытая модель не скачается ни на одном сервере — гонку
                        # заканчиваем сразу, finally ниже отменит все её заказы
                        for line in hf_access_help(info["repo_id"], "terms", info.get("gated_mode")):
                            logf(line)
                        done.set()
                        raise SystemExit(f"нет доступа к закрытой модели {info['repo_id']} — все "
                                         f"серверы гонки отменены. Что сделать, написано в логе выше")
            if winner is not None:
                break
            if len(finished) == len(racers):
                break
            # Отсев отстающих: по прогнозу окончания скачивания относительно лидера
            live = [(oid, r) for oid, r in racers.items() if oid not in finished and not r["cull"]]
            etas = {}
            for oid, r in live:
                if (r["stage"] == "download" and r["rate"] and total and r["dl0"]
                        and time.time() - r["dl0"][0] >= RACE_CULL_AFTER):
                    # почти всё скачано — сервер уже собирает движок, отставшим его считать
                    # нельзя: средняя скорость после конца скачивания только падает
                    etas[oid] = (0.0 if r["bytes"] >= total * 0.9
                                 else max(0.0, total - r["bytes"]) / r["rate"])
            if len(etas) >= 2 and len(live) > RACE_KEEP:
                best = min(etas.values())
                for oid, eta in sorted(etas.items(), key=lambda x: -x[1]):
                    if len([1 for _, r in live if not r["cull"]]) <= RACE_KEEP:
                        break
                    if eta > best * RACE_CULL_RATIO + RACE_CULL_SLACK:
                        r = racers[oid]
                        r["cull"] = True
                        # при почти нулевой скорости ETA выходит в миллионы минут
                        when = (f"~{eta / 60:.0f} мин" if eta < 24 * 3600
                                else "неизвестно когда — скачивание почти стоит")
                        r["lg"](f"отстаёт: докачает через {when}, лидер — через "
                                f"~{best / 60:.0f} мин. Отменяю, чтобы не платить зря")
                        # не просто медленнее соседей, а вдвое хуже своего же обещания — в чёрный
                        # список, как и в очереди: иначе подбор предложит его снова
                        claim = min(net_est_of(r["offer"]) or 0, SPEED_CLAIM_CAP)
                        if claim and r["rate"] * 8 / 1e6 < claim * SPEED_MIN_RATIO:
                            blacklist_add(r["sid"], "скачивание в разы медленнее заявленного")
                        if cancel_order_safe(clore, oid, None, r["lg"]) is None:
                            track.drop(oid)
            # сводка раз в две минуты: кто сколько скачал
            if time.time() - last_board > 120:
                last_board = time.time()
                rows = []
                for oid, r in racers.items():
                    if oid in finished or r["cull"]:
                        continue
                    got = r["bytes"] / GIB_BYTES
                    spd = f", {r['rate'] * 8 / 1e6:.0f} Mbps" if r["rate"] else ""
                    rows.append(f"{r['sid']}: {r['stage'] or 'старт'} {got:.1f} ГиБ{spd}")
                if rows:
                    logf("гонка: " + " · ".join(rows))
            nap(10, stop)
    finally:
        # всё, что не победило, — отменяем, что бы ни случилось выше. В том числе заказ,
        # который создавался в момент остановки и номера ещё не получил
        if track.pending:
            cancel_pending(env, logf, only=track.pending)
        for oid in sorted(track.orders):
            if oid == winner:
                continue                 # его запишет текущим finish(), до тех пор он в RACE_ORDERS
            r = racers.get(oid)
            lg = r["lg"] if r else logf
            if cancel_order_safe(clore, oid, None, lg) is None:
                track.drop(oid)
            else:
                lg(f"⛔ заказ {oid} отменить не удалось — он оплачивается. Отмените его на "
                   f"вкладке «Заказы» или через stop.py")
        if winner is not None and len(racers) > 1:
            logf(f"остальные заказы гонки отменены: {len(racers) - 1}")

    if winner is None:
        msg = f"ни на одном из {len(racers)} серверов модель не поднялась"
        tg(env, "⛔ " + msg)
        raise SystemExit(msg)
    r = racers[winner]
    res = r["res"]
    logf(f"победил сервер {r['sid']} за {(time.time() - r['t0']) / 60:.0f} мин")
    try:
        return finish(r["offer"], r["p"], winner, res["api_url"], res["ssh"], res.get("status_url"))
    except DeployStopped:
        logf(f"деплой остановлен — отменяю заказ {winner}")
        err = cancel_order_safe(clore, winner, None, logf)
        if err is None:
            track.drop(winner)
        else:
            logf(f"⛔ заказ {winner} отменить не удалось — он оплачивается: {err}")
        raise


# ---------- CLI ----------
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", help="ссылка на HF или owner/name")
    ap.add_argument("--ctx", type=int, help="контекст (по умолчанию из конфига модели)")
    ap.add_argument("--max-price", type=float, help="потолок цены в долларах за час, например 1.5")
    ap.add_argument("--currency", default=None,
                    choices=["auto"] + CURRENCIES,
                    help="валюта списания с баланса Clore; auto — самая дешёвая из доступных")
    ap.add_argument("--order-type", default=None, choices=["on-demand", "spot"])
    ap.add_argument("--server", help=f"арендовать конкретные серверы Clore по id; через "
                                     f"запятую можно указать до {MAX_PICK_SERVERS} — они "
                                     f"образуют очередь: не поднялся первый, берём следующий")
    ap.add_argument("--gpu", help="фильтр по названию GPU, например 4090")
    ap.add_argument("--gguf-file", help="какой квант брать из GGUF-репозитория "
                                        "(путь внутри репозитория; по умолчанию Q4_K_M)")
    ap.add_argument("--image", help="переопределить docker-образ")
    ap.add_argument("--min-disk", type=float, help="диск сервера не меньше, GB (по умолчанию — под веса)")
    ap.add_argument("--min-ram", type=float, help="оперативка сервера не меньше, GB")
    ap.add_argument("--engine", choices=["auto", "strata", "llamacpp"], default=None,
                    help="движок для моделей, которые умеет Strata (по умолчанию — Strata, где он есть)")
    ap.add_argument("--no-opencode", action="store_true",
                    help="не переключать OpenCode на эту модель (для пакетных проверок)")
    ap.add_argument("--allow-old-gpu", action="store_true",
                    help="не отсеивать карты старее Ampere")
    ap.add_argument("--exclude-hosts",
                    help="не брать серверы, в имени хоста которых есть эти подстроки "
                         "(через запятую, например «.ru,msk»). Регион Clore сообщает "
                         "только после аренды, поэтому такой заказ сразу отменяется")
    ap.add_argument("--spread", action="store_true",
                    help="брать случайный сервер из близких по цене, а не всегда самый "
                         "дешёвый — нужно, когда деплоев несколько одновременно")
    ap.add_argument("--cpu-moe", action="store_true",
                    help="у MoE-модели держать экспертов в оперативке (llama.cpp): "
                         "карта нужна в разы скромнее, скорость ниже на проценты")
    ap.add_argument("--full-ctx", action="store_true",
                    help="только полный контекст модели: без потолка 131k у Strata и «экспертов "
                         "в RAM», и только серверы, куда весь контекст влезает")
    ap.add_argument("--race", action="store_true",
                    help="ставить на все серверы из --server параллельно и оставить самый быстрый")
    ap.add_argument("--force", action="store_true", help="арендовать ещё один сервер")
    ap.add_argument("--dry-run", action="store_true", help="только показать кандидатов")
    ap.add_argument("--no-preset", action="store_true",
                    help="не брать пресет по умолчанию из UI (модель — из --model или .env)")
    args = ap.parse_args()

    env = load_env()
    # Пресет по умолчанию (задаётся в UI) — то, что ставится запуском deploy.bat без
    # флагов. С --model ставится другая модель, и квант/контекст пресета к ней не относятся.
    base = {}
    if not args.no_preset and not args.model:
        preset = load_preset()
        if preset.get("model"):
            # «is not», а не «in»: min_net = 0 («сеть любая») равен False и иначе потерялся бы
            base = {k: v for k, v in preset_cfg(preset).items() if v is not None and v is not False}
            price = f"до ${base['max_price_usd']}/ч" if base.get("max_price_usd") else "цена любая"
            log(f"пресет по умолчанию: {base['model']}"
                + (f" · {base['gguf_file']}" if base.get("gguf_file") else "")
                + (f" · контекст {base['ctx']}" if base.get("ctx") else "")
                + f" · {price}" + (" · эксперты в RAM" if base.get("cpu_moe") else "")
                + (" · только полный контекст" if base.get("full_ctx") else ""))
    cli = {"model": args.model, "ctx": args.ctx, "max_price_usd": args.max_price,
           "currency": args.currency, "order_type": args.order_type,
           "server_ids": args.server, "gpu_filter": args.gpu, "image": args.image,
           "gguf_file": args.gguf_file, "skip_opencode": args.no_opencode,
           "allow_old_gpu": args.allow_old_gpu, "spread": args.spread,
           "cpu_moe": args.cpu_moe, "full_ctx": args.full_ctx,
           "engine": args.engine,
           "min_disk": args.min_disk,
           "min_ram": args.min_ram,
           "exclude_hosts": args.exclude_hosts, "race": args.race,
           "force": args.force, "dry_run": args.dry_run}
    # флаг командной строки сильнее пресета; не заданный флаг пресет не затирает
    cfg = {**base, **{k: v for k, v in cli.items() if v is not None and v is not False}}
    cfg.setdefault("currency", "auto")
    cfg.setdefault("order_type", "on-demand")
    provider = provider_of(env, cfg.get("provider"))
    cfg["provider"] = provider
    if not provider_key(env, provider):
        raise SystemExit(f"в .env нет {PROVIDERS[provider]['key']} — задайте его в UI "
                         f"(ui.bat, вкладка «Настройки») или вручную")
    res = deploy(cfg, env)
    return 0 if res.get("status") in ("ready", "already-running", "dry-run") else 1


_load_extensions()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        left = load_env()
        if left.get("ORDER") or left.get("PENDING_SERVER") or left.get("RACE_ORDERS"):
            log("⚠️ прервано. В .env остались заказы — проверьте их и отмените: python stop.py")
        sys.exit(130)
    except (CloreError, SystemExit) as e:
        if isinstance(e, SystemExit) and e.code in (0, None):
            raise
        log(f"⛔ {e}")
        sys.exit(1)
    except Exception as e:  # noqa
        try:
            tg(load_env(), f"⛔ deploy.py упал: {e!r}")
        finally:
            raise
