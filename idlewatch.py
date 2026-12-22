# -*- coding: utf-8 -*-
"""
idlewatch.py — сторож простоя: отменяет арендованный сервер, которым никто не пользуется.

Арендованный GPU оплачивается, пока заказ не отменён, — в том числе ночью, когда OpenCode
закрыт. Забытый сервер за 0.5 $/ч за выходные съедает 25 $. Сторож этого не допускает.

Правила (только для наших заказов — из журнала history.jsonl и текущего заказа в .env;
чужие заказы на том же аккаунте не трогаем):
1. Простой. Раз в минуту читаем /metrics движка: счётчики обработанных и сгенерированных
   токенов и запросы в работе. Не менялись IDLE_STOP_MIN минут (по умолчанию 60, 0 —
   сторож выключен) — заказ отменяется. За 10 минут до этого — предупреждение в лог и
   Telegram. Чтение /metrics счётчики не двигает, так что сторож сервер «в живых» не держит.
2. Так и не поднялся. Заказ создан больше NEVER_READY_H часов назад, модель ни разу не
   ответила, а деплой, который его ждал, уже не работает (нет свежего пульса) — например,
   окно с deploy.bat закрыли посреди скачивания.
3. Умер. Модель отвечала, а потом сервер перестал отвечать вовсе — и так NEVER_READY_H часов.

Метрики не читаются (старая сборка без --metrics, TabbyAPI) — по простою не отменяем.

Работает потоком внутри UI или отдельным фоновым процессом, который запускает deploy.py
после удачного деплоя. Одновременно работает один экземпляр (файл-замок с пульсом).
  python idlewatch.py            # фоновый режим: выходит сам, когда сторожить нечего
  python idlewatch.py --once     # одна проверка и выход
"""
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import deploy  # noqa: E402
import history  # noqa: E402
from clore import order_access  # noqa: E402

IDLE_DEFAULT_MIN = 60
WARN_BEFORE_MIN = 10
NEVER_READY_H = 3
GONE_CHECKS = 3              # столько сверок подряд без заказа — значит, его правда нет
TICK = 60                    # как часто читать метрики, с
ORDERS_EVERY = 5 * 60        # как часто сверяться со списком заказов площадки, с
LOCK_STALE = 3 * 60          # замок без пульса дольше этого — его хозяин умер
DAEMON_IDLE_EXIT = 10 * 60   # фоновому процессу нечего сторожить столько — выходит
PULSE_FRESH = 3 * 60         # пульс деплоя свежее этого — деплой жив

LOCK_PATH = deploy.ENV_PATH + ".idlewatch.lock"
DAEMON_PATH = deploy.ENV_PATH + ".idlewatch.daemon"   # pid фонового процесса (даже ждущего)
STATE_PATH = deploy.ENV_PATH + ".idle.json"
CANCEL_RETRY = 30 * 60       # отмена не прошла — следующая попытка не раньше, чем через это
LOG_PATH = os.path.join(HERE, "idlewatch.log")

# для UI: что сторож видит сейчас
STATUS = {"owner": None, "orders": {}, "events": [], "enabled": True, "limit_min": IDLE_DEFAULT_MIN}
_STATUS_LOCK = threading.Lock()
_SPAWNED_AT = 0.0


def _log(msg, logf=None):
    line = time.strftime("%H:%M:%S") + " " + msg
    with _STATUS_LOCK:
        STATUS["events"].append(line)
        del STATUS["events"][:-50]
    (logf or deploy.log)(msg)


def idle_limit_min(env):
    """IDLE_STOP_MIN из .env: минуты простоя до отмены, 0 — сторож выключен."""
    raw = str(env.get("IDLE_STOP_MIN") or "").strip()
    if not raw:
        return IDLE_DEFAULT_MIN
    try:
        return max(0, int(float(raw.replace(",", "."))))
    except (ValueError, OverflowError):      # «inf» — тоже не число минут
        return IDLE_DEFAULT_MIN


# ───────── замок: один сторож на один .env ─────────
def _pid_alive(pid):
    if not pid:
        return False
    try:
        if int(pid) == os.getpid():
            return True
    except ValueError:
        return False
    if os.name == "nt":
        try:
            # без CREATE_NO_WINDOW фоновый процесс (pythonw) мигал бы окном консоли раз в минуту;
            # вывод tasklist — в кодировке консоли (cp866), а не UTF-8
            out = subprocess.run(["tasklist", "/FI", f"PID eq {int(pid)}", "/NH"],
                                 capture_output=True, text=True, timeout=10, encoding="oem",
                                 errors="replace", creationflags=0x08000000).stdout
            # Windows быстро выдаёт номера повторно: чужая программа с pid старого сторожа
            # не должна считаться сторожем, иначе новый не запустится
            return str(int(pid)) in out and "python" in out.lower()
        except (OSError, subprocess.SubprocessError, ValueError, LookupError):
            return True        # не узнать — считаем живым: лучше не сторожить вдвоём
    try:
        os.kill(int(pid), 0)
        return True
    except (OSError, ValueError):
        return False


def lock_holder():
    """{"pid", "t", "mode"} живого сторожа или None."""
    try:
        with open(LOCK_PATH, encoding="utf-8") as f:
            d = json.load(f)
    except (OSError, ValueError):
        return None
    if time.time() - float(d.get("t") or 0) > LOCK_STALE:
        return None
    if not _pid_alive(d.get("pid")):
        return None
    return d


def _take_lock(mode):
    """Взять или обновить замок. False — сторожит другой процесс."""
    h = lock_holder()
    if h and int(h.get("pid") or 0) != os.getpid():
        return False
    tmp = LOCK_PATH + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"pid": os.getpid(), "t": time.time(), "mode": mode}, f)
        os.replace(tmp, LOCK_PATH)
    except OSError:
        return False
    return True


def _drop_lock():
    h = lock_holder()
    if h and int(h.get("pid") or 0) == os.getpid():
        try:
            os.remove(LOCK_PATH)
        except OSError:
            pass


# ───────── состояние между проверками ─────────
def _load_state():
    try:
        with open(STATE_PATH, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_state(st):
    tmp = STATE_PATH + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(st, f, ensure_ascii=False, indent=1)
        os.replace(tmp, STATE_PATH)
    except OSError:
        pass


# ───────── метрики движка ─────────
_METRIC_RE = re.compile(r"^([a-zA-Z_:][\w:]*)(?:\{[^}]*\})?\s+([-+0-9.eE]+|NaN)\s*$")
TOKEN_COUNTERS = ("llamacpp:prompt_tokens_total", "llamacpp:tokens_predicted_total",
                  "vllm:prompt_tokens_total", "vllm:generation_tokens_total")
BUSY_GAUGES = ("llamacpp:requests_processing", "llamacpp:requests_deferred",
               "vllm:num_requests_running", "vllm:num_requests_waiting")


def _parse_prom(text):
    tokens = busy = 0.0
    seen = False
    for line in text.splitlines():
        m = _METRIC_RE.match(line.strip())
        if not m:
            continue
        name, val = m.group(1), m.group(2)
        try:
            v = float(val)
        except ValueError:
            continue
        if name in TOKEN_COUNTERS:
            tokens += v
            seen = True
        elif name in BUSY_GAUGES:
            busy += v
    return {"tokens": tokens, "busy": busy} if seen else None


def metrics(api_url, key, timeout=10):
    """
    {"tokens": сумма счётчиков токенов, "busy": запросов в работе} или None — метрик нет.
    Отдельно отличаем «сервер не отвечает вовсе» ({"dead": True}) от «ответил, но метрик
    не отдаёт» (None): первое для правила 3, второе — просто не сторожим.
    llama.cpp и vLLM отдают Prometheus на /metrics; Strata там отдаёт JSON, а Prometheus с
    именами как у vLLM — на /metrics/prometheus.
    """
    base = (api_url or "").rstrip("/")
    if base.endswith("/v1"):
        base = base[:-3]
    if not base:
        return None
    for path in ("/metrics", "/metrics/prometheus"):
        req = urllib.request.Request(base + path, headers={"Authorization": f"Bearer {key}"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                text = r.read(2_000_000).decode("utf-8", "replace")
        except urllib.error.HTTPError:
            continue                     # сервер жив, но метрик по этому адресу нет
        except Exception:  # noqa — соединение не установилось: сервер не отвечает
            return {"dead": True}
        got = _parse_prom(text)
        if got:
            return got
    return None


def deploy_alive():
    """Идёт ли сейчас деплой (UI или deploy.bat): у него свежий пульс."""
    try:
        return time.time() - os.path.getmtime(deploy.DEPLOY_PULSE) < PULSE_FRESH
    except OSError:
        return False


# ───────── какие заказы сторожим ─────────
def _provider_ok(env, prov):
    """Площадка подключена и у неё есть ключ — иначе ни сверить, ни отменить."""
    try:
        return prov in deploy.PROVIDERS and bool(deploy.provider_key(env, prov))
    except (Exception, SystemExit):  # noqa
        return False


def watched(env):
    """Наши открытые заказы: {order: {provider, api_url, ready, t_rent, gpu, price_usd}}."""
    out = {}
    for o in history.open_ready():
        prov = o.get("provider") or deploy.DEFAULT_PROVIDER
        if not _provider_ok(env, prov):
            continue      # расширение площадки удалено или нет ключа — сторожить нечем
        out[str(o["order"])] = {
            "provider": prov,
            # адрес — только у поднявшегося: пока заказ поднимается, адреса в журнале нет
            "api_url": o.get("api_url") if o.get("t_ready") else None,
            "ready": bool(o.get("t_ready")),
            "t_rent": o.get("t_rent"), "gpu": o.get("gpu"), "gpu_count": o.get("gpu_count"),
            "price_usd": o.get("price_usd"), "repo": o.get("repo")}
    cur = str(env.get("ORDER") or "").strip()
    prov = env.get("PROVIDER") or deploy.DEFAULT_PROVIDER
    # Заказ из .env, которого нет в журнале (взят до появления журнала), — рабочий: туда он
    # попадает после подъёма. Заказ из журнала по .env НЕ дополняем: пока деплой поднимает
    # новый заказ, в .env ещё лежит адрес прошлого, и простой считался бы по чужим счётчикам
    if cur and env.get("API_URL") and cur not in out and _provider_ok(env, prov) \
            and not history.orders().get(cur):
        out[cur] = {"provider": prov, "api_url": env["API_URL"], "ready": True, "t_rent": None}
    return out


def _cancel(env, oid, w, how, why, logf, s=None):
    """Отменить заказ. s — состояние заказа: неудачная отмена откладывает следующую попытку."""
    if s is not None and time.time() - (s.get("cancel_failed_at") or 0) < CANCEL_RETRY:
        return False
    cli = deploy.client(env, provider=w["provider"])
    err = deploy.cancel_order_safe(cli, int(oid), None, logf=lambda m: _log(m, logf),
                                   attempts=3, pause=10, how=how)
    if err is not None:
        if s is not None:
            s["cancel_failed_at"] = time.time()
        _log(f"⛔ сторож: заказ {oid} отменить не удалось ({err}) — он продолжает оплачиваться; "
             f"повторю через {CANCEL_RETRY // 60} мин", logf)
        deploy.tg(env, f"⛔ Сторож простоя: заказ {oid} отменить не удалось ({err}). "
                       f"Отмените его вручную — он оплачивается")
        return False
    fresh = deploy.load_env()
    if str(fresh.get("ORDER") or "") == str(oid):
        deploy.save_env_keys({"ORDER": "", "SERVER": "", "API_URL": "", "SSH": ""})
    race = [x for x in (fresh.get("RACE_ORDERS") or "").split(",") if x.strip()]
    if str(oid) in race:
        deploy.save_env_keys({"RACE_ORDERS": ",".join(x for x in race if x != str(oid))})
    o = history.orders().get(str(oid)) or {}
    spent = history.cost(o) if o else 0
    what = deploy.short_gpu(w.get("gpu") or "", w.get("gpu_count") or 1) or "сервер"
    msg = (f"💤 {what}: {why} — заказ {oid} отменён, чтобы не тратить деньги"
           + (f" (аренда обошлась ≈${spent:.2f})" if spent else "")
           + ". Модель снова поднимет deploy.bat или кнопка «Развернуть»")
    _log(msg, logf)
    deploy.tg(env, msg)
    return True


def tick(env=None, logf=None, now=None, state=None, active_ids=None, active_ts=None):
    """
    Одна проверка всех наших заказов. Возвращает число заказов под наблюдением.
    active_ids: {provider: {id: адрес API}} — список заказов площадки, прочитанный в эту проверку
    (None — не сверялись); active_ts — когда он прочитан.

    Правила 2 и 3 (не поднялся, умер) срабатывают только на проверке, где площадка ответила
    и назвала заказ активным: значит, сеть у ПК есть, и молчит именно сервер. Перерыв в
    наблюдении (ПК спал, UI был закрыт) обнуляет отсчёт «молчит с…»: за время, пока никто
    не смотрел, сервер мог и отвечать.
    """
    env = env or deploy.load_env()
    now, t0 = now or time.time(), time.time()
    st = state if state is not None else _load_state()
    limit = idle_limit_min(env)
    key = env.get("API_KEY") or ""
    ws = watched(env)
    view = {}
    for oid, w in ws.items():
        s = st.setdefault(oid, {})
        gap = now - (s.get("last_tick") or now)
        s["last_tick"] = now
        if gap > 3 * TICK:
            s.pop("dead_since", None)
        prov_active = (active_ids or {}).get(w["provider"])
        confirmed = prov_active is not None and int(oid) in prov_active
        if prov_active is not None and not confirmed \
                and (w.get("t_rent") or 0) < (active_ts or now) - 60:
            # заказа уже нет на площадке (отменили на сайте, истёк срок) — закрываем в
            # журнале временем, когда видели его живым, иначе его «стоимость» росла бы вечно.
            # Заказ моложе самого списка в нём ещё мог не появиться — его не трогаем
            # Один пустой ответ площадки — ещё не «заказа нет»: закрытие в журнале необратимо, и
            # сторож навсегда бросал заказ, который продолжал оплачиваться
            s["missing"] = s.get("missing", 0) + 1
            if s["missing"] >= GONE_CHECKS:
                history.record("end", order=oid, how="gone", at=s.get("seen") or now)
                st.pop(oid, None)
                continue
        if confirmed:
            s["seen"] = now
            s.pop("missing", None)
        info = {"gpu": w.get("gpu"), "repo": w.get("repo")}
        if not limit:
            # сторож выключен: только смотрим, ничего не отменяем
            info["watch"] = "off"
            view[oid] = info
            continue
        if confirmed and not w["ready"] and not deploy_alive() and gap <= 3 * TICK:
            # Окно деплоя закрыли посреди установки, а сервер доустановился сам. Без этой
            # проверки он через 3 часа отменялся как «не поднявшийся» — прямо во время работы
            url = prov_active.get(int(oid)) if isinstance(prov_active, dict) else None
            if url and deploy.api_alive(url, key):
                history.record("ready", order=oid, api_url=url)
                w = {**w, "ready": True, "api_url": url}
        m = metrics(w.get("api_url"), key) if w.get("api_url") else None
        if m and not m.get("dead"):
            s.pop("dead_since", None)
            s["answered"] = True
            if s.get("tokens") != m["tokens"] or m["busy"] > 0 or "active_at" not in s:
                s["tokens"] = m["tokens"]
                s["active_at"] = now
                s.pop("warned", None)
            idle_min = (now - s["active_at"]) / 60
            info.update(idle_min=round(idle_min), watch="metrics",
                        stop_in_min=max(0, round(limit - idle_min)))
            if idle_min >= limit:
                again = metrics(w["api_url"], key)    # последняя сверка перед отменой
                if again and not again.get("dead") and again["tokens"] == s["tokens"] \
                        and again["busy"] == 0:
                    if _cancel(env, oid, w, "idle", f"простаивал {round(idle_min)} мин", logf, s):
                        st.pop(oid, None)
                        continue
            elif idle_min >= limit - WARN_BEFORE_MIN and limit > 2 * WARN_BEFORE_MIN \
                    and not s.get("warned"):
                s["warned"] = True
                what = deploy.short_gpu(w.get("gpu") or "", w.get("gpu_count") or 1) or "сервер"
                msg = (f"💤 {what} (заказ {oid}) простаивает {round(idle_min)} мин — через "
                       f"{round(limit - idle_min)} мин отменю, если к модели никто не обратится")
                _log(msg, logf)
                deploy.tg(env, msg)
        elif m and m.get("dead"):
            s.setdefault("dead_since", now)
            dead_h = (now - s["dead_since"]) / 3600
            info.update(watch="dead", dead_min=round(dead_h * 60))
            ever = s.get("answered") or w.get("ready")
            if dead_h >= NEVER_READY_H and confirmed and not deploy_alive():
                again = metrics(w["api_url"], key)
                if again and again.get("dead"):
                    why = (f"не отвечает уже {dead_h:.1f} ч" if ever
                           else f"за {NEVER_READY_H} ч так и не поднялся")
                    if _cancel(env, oid, w, "dead" if ever else "never-ready", why, logf, s):
                        st.pop(oid, None)
                        continue
        else:
            # адреса нет (заказ ещё поднимается) или метрик нет — по простою не судим
            info["watch"] = "no-metrics" if w.get("api_url") else "starting"
            age_h = (now - (w.get("t_rent") or now)) / 3600
            if not w.get("api_url") and not w.get("ready") and age_h >= NEVER_READY_H \
                    and confirmed and gap <= 3 * TICK and not deploy_alive():
                if _cancel(env, oid, w, "never-ready", f"за {NEVER_READY_H} ч так и не поднялся",
                           logf, s):
                    st.pop(oid, None)
                    continue
        view[oid] = info
        # для status(): когда сторожит фоновый процесс, UI узнаёт всё из этого файла
        s["watch"], s["dead_min"] = info.get("watch"), info.get("dead_min")
    for oid in list(st):
        if oid not in ws:
            st.pop(oid, None)
        else:
            st[oid]["last_tick"] = now + max(0.0, time.time() - t0)   # долгая отмена — не перерыв
    if state is None:
        _save_state(st)
    with _STATUS_LOCK:
        STATUS["orders"] = view
        STATUS["enabled"] = bool(limit)
        STATUS["limit_min"] = limit
    return len(ws)


def _order_url(o):
    acc = order_access(o)
    port = acc["ports"].get(deploy.API_PORT)
    return f"http://{acc['host']}:{port}/v1" if acc["host"] and port else None


def _active_ids(env, ws):
    """Свежий список активных заказов по каждой площадке, где у нас есть заказы."""
    out = {}
    for prov in {w["provider"] for w in ws.values()}:
        try:
            if not _provider_ok(env, prov):
                continue
            cli = deploy.client(env, provider=prov)
            out[prov] = {int(o.get("id", -1)): _order_url(o)
                         for o in cli.my_orders() if not o.get("expired")}
        except (Exception, SystemExit):  # noqa — площадка не ответила: в этот раз не сверяемся
            pass
    return out


def _mark_daemon(on):
    try:
        if on:
            with open(DAEMON_PATH, "w", encoding="utf-8") as f:
                f.write(str(os.getpid()))
        else:
            with open(DAEMON_PATH, encoding="utf-8") as f:
                mine = f.read().strip() == str(os.getpid())
            if mine:
                os.remove(DAEMON_PATH)
    except (OSError, ValueError):
        pass


def daemon_alive():
    """Жив ли фоновый сторож — и когда сторожит, и когда ждёт, пока UI отпустит замок."""
    try:
        with open(DAEMON_PATH, encoding="utf-8") as f:
            pid = int(f.read().strip() or 0)
    except (OSError, ValueError):
        return False
    return pid != os.getpid() and _pid_alive(pid)


def run(stop=None, daemon=True, logf=None):
    """
    Цикл сторожа. stop — threading.Event (поток UI). daemon — фоновый процесс: пока UI
    держит замок, он ждёт (UI закроют — подхватит сам) и выходит, только когда сторожить
    нечего DAEMON_IDLE_EXIT подряд.
    """
    mode = "daemon" if daemon else "ui"
    last_orders = 0.0
    empty_since = None
    if daemon:
        _mark_daemon(True)
    try:
        while not (stop and stop.is_set()):
            n = 1
            try:
                env = deploy.load_env()
                ws = watched(env)
                n = len(ws)
                if _take_lock(mode):
                    with _STATUS_LOCK:
                        STATUS["owner"] = mode
                    active, active_ts = None, None
                    if ws and time.time() - last_orders >= ORDERS_EVERY:
                        active_ts = time.time()
                        active = _active_ids(env, ws)
                        last_orders = time.time()
                    n = tick(env, logf=logf, active_ids=active, active_ts=active_ts)
                else:
                    with _STATUS_LOCK:
                        STATUS["owner"] = (lock_holder() or {}).get("mode")
            except (Exception, SystemExit) as e:  # noqa — сторож не должен умирать от сбоя
                _log(f"сторож: проверка не удалась ({e})", logf)
            if daemon:
                if n:
                    empty_since = None
                else:
                    empty_since = empty_since or time.time()
                    if time.time() - empty_since >= DAEMON_IDLE_EXIT:
                        break
            (stop.wait(TICK) if stop else time.sleep(TICK))
    finally:
        _drop_lock()
        if daemon:
            _mark_daemon(False)
    return 0


def ensure_running(logf=None):
    """После деплоя: если сторожа нет (UI закрыт), запустить его фоновым процессом."""
    env = deploy.load_env()
    if not idle_limit_min(env):
        (logf or deploy.log)("сторож простоя выключен (IDLE_STOP_MIN=0) — сервер оплачивается, "
                             "пока вы его не отмените")
        return False
    # Фоновый процесс нужен и при открытом UI: закроют UI — сторожить будет он
    h = lock_holder()
    if daemon_alive() or (h and h.get("mode") == "daemon"):
        (logf or deploy.log)(f"сторож простоя работает: отменит сервер после "
                             f"{idle_limit_min(env)} мин без запросов (IDLE_STOP_MIN в .env)")
        return True
    global _SPAWNED_AT
    with _STATUS_LOCK:
        # в гонке аренды идут параллельно: один запуск на всех, а не по процессу на сервер
        if time.time() - _SPAWNED_AT < 120:
            return True
        _SPAWNED_AT = time.time()
    exe = sys.executable
    kw = {"cwd": HERE, "stdin": subprocess.DEVNULL, "close_fds": True}
    if os.name == "nt":
        pyw = os.path.join(os.path.dirname(exe), "pythonw.exe")
        if os.path.isfile(pyw):
            exe = pyw
        kw["creationflags"] = 0x00000008 | 0x00000200   # DETACHED_PROCESS | NEW_PROCESS_GROUP
    else:
        kw["start_new_session"] = True
    try:
        out = open(LOG_PATH, "a", encoding="utf-8")
    except OSError:
        out = subprocess.DEVNULL
    subprocess.Popen([exe, "-X", "utf8", os.path.join(HERE, "idlewatch.py")],
                     stdout=out, stderr=subprocess.STDOUT, **kw)
    (logf or deploy.log)(f"сторож простоя запущен в фоне: отменит сервер после "
                         f"{idle_limit_min(env)} мин без запросов (IDLE_STOP_MIN в .env, "
                         f"0 — выключить; журнал — idlewatch.log)")
    return True


def status():
    with _STATUS_LOCK:
        d = {k: (dict(v) if isinstance(v, dict) else list(v) if isinstance(v, list) else v)
             for k, v in STATUS.items()}
    h = lock_holder()
    d["running"] = bool(h)
    d["owner"] = (h or {}).get("mode")
    if d["owner"] != "ui" and h:
        # сторожит фоновый процесс — его наблюдения в файле состояния
        st = _load_state()
        env = deploy.load_env()
        limit = idle_limit_min(env)
        now = time.time()
        d["orders"] = {}
        for oid, s in st.items():
            watch = s.get("watch") or ("metrics" if s.get("active_at") else None)
            if watch == "metrics" and s.get("active_at"):
                idle = (now - s["active_at"]) / 60
                d["orders"][oid] = {"watch": watch, "idle_min": round(idle),
                                    "stop_in_min": max(0, round(limit - idle)) if limit else None}
            elif watch:
                d["orders"][oid] = {"watch": watch, "dead_min": s.get("dead_min")}
        d["limit_min"] = limit
        d["enabled"] = bool(limit)
    return d


def main():
    once = "--once" in sys.argv
    for _stream in (sys.stdout, sys.stderr):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    if once:
        n = tick()
        print(json.dumps(STATUS, ensure_ascii=False, indent=1))
        return 0 if n >= 0 else 1
    _log("сторож простоя запущен")
    return run(daemon=True)


if __name__ == "__main__":
    sys.exit(main())
