# -*- coding: utf-8 -*-
"""
app.py — локальный веб-UI: выбор uncensored-модели с Hugging Face (из списка или по ссылке),
ключ API Clore.ai, подбор и аренда GPU-сервера, статус и отмена заказа.

Запуск: ui.bat  (или python app.py [--port 8765] [--no-browser])
Слушает только 127.0.0.1 — ключи из .env наружу не уходят.
"""
import argparse
import json
import os
import sys
import threading
import time
import traceback
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import deploy
import hfmodels
import history
import idlewatch
import localpc
import localrun
from clore import MARKET_TTL, PRICE_PERIOD_HOURS, Clore, CloreError, blocked_for, order_access, server_brief

HERE = os.path.dirname(os.path.abspath(__file__))
STATIC = os.path.join(HERE, "static")

for _stream in (sys.stdout, sys.stderr):  # консоль Windows по умолчанию cp1252
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

# ключи .env, которыми управляет UI: имя -> секретный ли
SETTING_KEYS = {
    "CLORE_API_KEY": True,
    "API_KEY": True,
    "HF_TOKEN": True,
    "HF_TOKEN_WRITE": True,
    "TG_BOT_TOKEN": True,
    "TG_CHAT_ID": False,
    "EXCLUDE_HOSTS": False,
    # сторож простоя: минут без запросов до отмены сервера (пусто = 60, 0 = выключен)
    "IDLE_STOP_MIN": False,
    # спекулятивное декодирование MTP для моделей с такими головами (1 — включить)
    "SPEC_MTP": False,
    # черновик из повторов ngram-mod (пусто — включён, 0 — выключить)
    "SPEC_NGRAM": False,
    # движок для моделей, которые умеет Strata: пусто — Strata, llamacpp — всегда llama.cpp
    "ENGINE_PREF": False,
    # режим «Мой ПК»: ручная поправка, если железо определилось неверно (пусто = как есть)
    "PC_VRAM_GB": False,
    "PC_RAM_GB": False,
    # куда класть llama.cpp и модели для своего ПК (пусто = профиль пользователя)
    "LOCAL_DIR": False,
}


def setting_keys():
    """Ключи, которыми управляет UI, вместе с ключами подключённых площадок: ошибка «не задан
    API-ключ» отправляет на вкладку «Настройки», значит, и поле там должно быть."""
    return {**SETTING_KEYS, **{p["key"]: True for p in deploy.PROVIDERS.values()}}


# Деплоев бывает несколько сразу: пока одна модель ставится, можно запустить вторую. У каждого
# свой журнал, итог и своя кнопка «Стоп».
JOBS = {}                            # номер -> задача
JOB_LOCK = threading.Lock()
MAX_JOBS = 4                         # больше — уже скорее ошибка, чем намерение
KEEP_JOBS = 8                        # сколько последних задач помним вместе с журналами


def new_job(title="", race=False):
    """Под JOB_LOCK. stop поднимается кнопкой «Стоп» или отменой заказа этого деплоя: поток
    видит флаг и останавливается, а не арендует следующий сервер вместо «неподнявшегося»."""
    jid = max(JOBS, default=0) + 1
    JOBS[jid] = {"id": jid, "running": False, "log": [], "result": None, "error": None, "ended": None,
                 "started": None, "title": title, "race": race, "stop": threading.Event()}
    for old in [k for k in sorted(JOBS) if not JOBS[k]["running"] and k != jid][:-KEEP_JOBS + 1]:
        del JOBS[old]
    return JOBS[jid]


def running_jobs():
    with JOB_LOCK:
        return [j for j in JOBS.values() if j["running"]]


def pick_job(jid=None):
    """Под JOB_LOCK. Задача по номеру; без номера — последняя идущая, иначе последняя."""
    if jid and int(jid) in JOBS:
        return JOBS[int(jid)]
    live = [j for j in JOBS.values() if j["running"]]
    return (live or list(JOBS.values()) or [None])[-1]


IDLE_STOP = threading.Event()        # останавливает поток сторожа простоя при выходе

# Имена, под которыми UI открывают законно. Запрос с любым другим Host — это чужая
# страница, дотянувшаяся до локального порта (DNS rebinding), а не наш интерфейс.
LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}
ALLOWED_HOSTS = set(LOCAL_HOSTS)
OPEN_BIND = False     # слушаем все интерфейсы: имя хоста заранее неизвестно


# ---------- фоновая задача деплоя ----------
def job_log(msg, jid=None):
    line = f"{time.strftime('%H:%M:%S')} {msg}"
    with JOB_LOCK:
        job = pick_job(jid) or new_job()
        job["log"].append(line)
        job["log"][:] = job["log"][-500:]
        many = sum(j["running"] for j in JOBS.values()) > 1
        tag = f"[{(job['title'] or '').split('/')[-1][:24]}] " if many and job["title"] else ""
    print(tag + line, flush=True)


def run_deploy(cfg):
    with JOB_LOCK:
        if sum(j["running"] for j in JOBS.values()) >= MAX_JOBS:
            raise RuntimeError(f"уже идут {MAX_JOBS} деплоя — дождитесь одного из них")
        job = new_job(cfg.get("model"), bool(cfg.get("race")))
        job.update(running=True, started=time.time())
    jid = job["id"]
    cfg = {**cfg, "stop": job["stop"].is_set, "job": jid}

    def logf(msg):
        job_log(msg, jid)

    def worker():
        try:
            res = deploy.deploy(cfg, logf=logf)
            with JOB_LOCK:
                job["result"] = res
            logf("задача завершена: " + str(res.get("status")))
        except deploy.DeployStopped:
            # не ошибка: заказ отменил сам пользователь, и деплой послушно встал
            with JOB_LOCK:
                job["result"] = {"status": "stopped"}
            logf("⏹ деплой остановлен. Очередь серверов дальше не идёт")
        except BaseException as e:  # noqa
            with JOB_LOCK:
                job["error"] = str(e) or e.__class__.__name__
            logf(f"⛔ {e}")
            if not isinstance(e, (SystemExit, CloreError, RuntimeError)):
                logf(traceback.format_exc(limit=3))
        finally:
            with JOB_LOCK:
                job["running"], job["ended"] = False, time.time()

    threading.Thread(target=worker, daemon=True).start()
    return jid


# ---------- запуск на своём ПК ----------
# Отдельная задача, а не JOB: аренда на Clore и локальный запуск друг другу не мешают,
# и лог одного не должен затирать лог другого.
LJOB = {"running": False, "log": [], "result": None, "error": None, "started": None, "title": None}
LJOB_LOCK = threading.Lock()
LJOB_STOP = threading.Event()


def ljob_log(msg):
    line = time.strftime("%H:%M:%S ") + str(msg)
    print("[мой ПК] " + line, flush=True)
    with LJOB_LOCK:
        LJOB["log"].append(line)
        del LJOB["log"][:-400]


def run_local(env, body, token):
    """Скачать llama.cpp и модель, проверить, запустить — в фоне, с логом для UI."""
    ref = (body.get("ref") or "").strip()
    if not ref:
        raise ValueError("не выбрана модель")
    isolation = body.get("isolation") or "native"
    if isolation not in ("native", "docker"):
        raise ValueError("неизвестный режим изоляции")
    with LJOB_LOCK:
        if LJOB["running"]:
            raise RuntimeError("уже идёт установка — дождитесь или остановите её")
        LJOB.update(running=True, log=[], result=None, error=None, started=time.time(), title=ref)
        LJOB_STOP.clear()

    def worker():
        try:
            ctx = int(body["ctx"]) if body.get("ctx") else None
            info = localpc.model_info_cached(ref, ctx=ctx, token=token)
            if info["engine"] != hfmodels.ENGINE_LLAMACPP:
                raise localrun.LocalError("на своём ПК запускаются только GGUF-сборки")
            pc = localpc.pc(env)
            fit = localpc.fit(info, pc)
            want = body.get("gguf_file") or (fit.get("best") or {}).get("path")
            row = next((r for r in fit.get("options", []) if r["path"] == want), None)
            if not row or not row.get("mode"):
                raise localrun.LocalError("этот квант на этот ПК не влезает — выберите другой")
            ljob_log(f"{row['label']}: {localpc.MODE_TEXT[row['mode']][0]}, контекст {row['ctx']}")
            exe = None
            if isolation == "native":
                exe, meta = localrun.install_llama(env, pc["backend"], logf=ljob_log,
                                                   stop=LJOB_STOP.is_set)
                ljob_log(f"llama.cpp {meta['tag']} ({meta['variant']}) готов")
            path = localrun.download_model(env, info["repo_id"], row["path"], token=token,
                                           logf=ljob_log, stop=LJOB_STOP.is_set)
            st = localrun.start(env, info["repo_id"], path, row["ctx"], row, isolation,
                                pc["backend"], exe=exe, logf=ljob_log, stop=LJOB_STOP.is_set)
            ljob_log(f"✅ модель отвечает: {st['url']}")
            with LJOB_LOCK:
                LJOB["result"] = {"status": "ready", "url": st["url"]}
        except localrun.Stopped as e:
            ljob_log(f"⏹ {e}")
            with LJOB_LOCK:
                LJOB["result"] = {"status": "stopped"}
        except BaseException as e:  # noqa
            ljob_log(f"⛔ {e}")
            if not isinstance(e, (RuntimeError, ValueError, OSError)):
                ljob_log(traceback.format_exc(limit=3))
            with LJOB_LOCK:
                LJOB["error"] = str(e) or e.__class__.__name__
        finally:
            with LJOB_LOCK:
                LJOB["running"] = False

    threading.Thread(target=worker, daemon=True).start()


def local_status(env):
    st = localrun.status(env)
    exe = st.get("exe")
    return {
        "run": st,
        "docker": localrun.docker_available(),
        "firewall": localrun.firewall_rule_present(exe) if exe else None,
        "models": localrun.list_models(env),
        "dir": localrun.data_dir(env),
        "windows": os.name == "nt",
    }


# ---------- обработчики API ----------
def current_rent(order):
    """Во что обходится текущий заказ — по журналу аренд, без запроса к площадке."""
    if not order:
        return None
    o = next((o for o in history.recent(200) if str(o["order"]) == str(order)), None)
    return {k: o.get(k) for k in ("price_usd", "cost", "t_rent")} if o else None


def env_state():
    env = deploy.load_env()
    settings = {}
    for k, secret in setting_keys().items():
        val = env.get(k) or ""
        # secret нужен и UI: у секретов пустое поле означает «не менять» (показать их
        # нечем), у обычных пустота — это значение, и его надо уметь сохранить
        settings[k] = {"set": bool(val), "secret": secret,
                       "value": "" if secret and val else val,
                       "hint": (val[:4] + "…" + val[-4:]) if secret and len(val) > 10 else ""}
    api_url = env.get("API_URL") or ""
    live = deploy.live_orders()        # заказы идущих деплоев — не забытые
    alive = bool(api_url and env.get("API_KEY") and deploy.api_alive(api_url, env["API_KEY"], timeout=4))
    return {
        "settings": settings,
        # сколько секунд ещё не стучимся в Clore после блокировки (0 — всё в порядке).
        # Считается локально, без запроса в сеть
        "clore_blocked": blocked_for(env.get("CLORE_API_KEY")),
        # площадки аренды: Clore и подключённые из extensions/. ready — ключ задан
        "providers": [{"id": p["id"], "title": p["title"], "key": p["key"], "ready": bool(env.get(p["key"]))}
                      for p in deploy.PROVIDERS.values()],
        # где взят текущий заказ. Площадку могли отключить (убрали её модуль) — страница
        # всё равно обязана открыться
        "provider": env.get("PROVIDER") or deploy.DEFAULT_PROVIDER,
        "current": {
            "order": env.get("ORDER") or "",
            "server": env.get("SERVER") or "",
            "api_url": api_url,
            "ssh": env.get("SSH") or "",
            "model_repo": env.get("MODEL_REPO") or "",
            "model_name": env.get("MODEL_NAME") or deploy.MODEL_NAME,
            "engine": env.get("ENGINE") or "",
            "ctx": env.get("CTX") or "",
            "alive": alive,
            "rent": current_rent(env.get("ORDER")),
            # заказы прерванной гонки: остаются, только если деплой упал посреди неё
            "race_orders": [x for x in deploy.env_list(env, "RACE_ORDERS")
                            if not (x.isdigit() and int(x) in live)],
            # деплой оборвался между запросом на аренду и получением номера заказа
            "pending_server": ", ".join(x.split("@")[0] for x in deploy.env_list(env, "PENDING_SERVER")
                                        if not (x.split("@")[0].isdigit()
                                                and int(x.split("@")[0]) in deploy.live_servers())),
        },
        "defaults": {"ctx": deploy.DEFAULT_CTX, "images": deploy.IMAGES,
                     "api_port": deploy.API_PORT},
    }


def _num(v, name="значение"):
    """Число из поля формы. Запятую принимаем: «0,5» человек пишет чаще, чем «0.5»."""
    if v is None or str(v).strip() in ("", "null"):
        return None
    try:
        return float(str(v).strip().replace(",", "."))
    except ValueError:
        raise ValueError(f"«{v}» — не число ({name})") from None


# Когда UI последний раз что-то спрашивал: пока страница открыта, она опрашивает /api/job
UI_SEEN = {"t": time.time()}


def _market_warmer():
    """
    Держит список серверов Clore скачанным заранее. Маркетплейс весит мегабайты и
    качается 15–20 с — раньше это ожидание приходилось на «Найти серверы». Теперь список
    качается при запуске и обновляется раз в ~1.5 мин, пока UI открыт. Это один запрос в
    полторы минуты — в десятки раз реже лимита Clore (1 запрос/с). Не трогаем Clore, пока
    он на паузе после сбоя связи, идёт деплой (его запросы важнее) или UI закрыт.
    """
    while True:
        try:
            env = deploy.load_env()
            idle = time.time() - UI_SEEN["t"] > 180
            for pid in list(deploy.PROVIDERS):
                key = deploy.provider_key(env, pid)
                if not key or idle or running_jobs() or blocked_for(key):
                    continue
                try:
                    clore = deploy.client(env, provider=pid)
                    age = clore.market_age()
                    if age is None or age > MARKET_TTL - 30:
                        clore.marketplace(fresh="if-old")
                except Exception:   # noqa — подогрев необязателен: не вышло, скачаем по кнопке
                    pass
        except Exception:   # noqa
            pass
        time.sleep(5)


def model_access(info, token):
    """
    Пустит ли Hugging Face скачать закрытую модель с HF_TOKEN из настроек. Проверяется
    при каждом выборе модели, без кэша: человек мог только что принять условия на сайте.
    None — модель открытая, проверять нечего.
    """
    if not info.get("gated"):
        return None
    out = {"mode": info.get("gated_mode") or "", "url": info.get("url"), "ok": False,
           "reason": "no_token", "why": ""}
    if token:
        probe = info.get("gguf_file") or "config.json"
        ok, why = hfmodels.can_download(info["repo_id"], probe, token)
        out.update(ok=ok, why=why,
                   reason="" if ok else ("bad_token" if why == "HTTP 401" else ("terms" if ok is False else "")))
    return out


def cli(env, src=None, provider=None):
    """Клиент площадки из запроса UI (поле provider), иначе — площадки текущего заказа."""
    v = (src or {}).get("provider")
    if isinstance(v, list):
        v = v[0] if v else None
    return deploy.client(env, provider=provider or v or None)


def api_get(path, q):
    UI_SEEN["t"] = time.time()
    env = deploy.load_env()
    token = env.get("HF_TOKEN") or None

    if path == "/api/state":
        return env_state()

    if path == "/api/preset":
        return {"preset": deploy.load_preset(), "path": deploy.PRESET_PATH}

    if path == "/api/models":
        return hfmodels.search(
            query=(q.get("q") or [""])[0].strip() or None,
            period=(q.get("period") or [hfmodels.DEFAULT_PERIOD])[0],
            fmt=(q.get("fmt") or [""])[0] or None,
            limit=int((q.get("limit") or ["40"])[0]),
            token=token)

    if path == "/api/top":
        # kind: 'uncensored' — подборка максимально расцензуренных, 'top' — кодеры,
        # 'eco' — небольшие модели для домашнего ПК по классам видеопамяти
        return hfmodels.top_coding(fmt=(q.get("fmt") or [""])[0] or None,
                                   kind=(q.get("kind") or [""])[0] or hfmodels.DEFAULT_TOP,
                                   token=token)

    if path == "/api/model":
        ref = (q.get("ref") or [""])[0]
        ctx = (q.get("ctx") or [""])[0]
        info = localpc.model_info_cached(ref, ctx=int(ctx) if ctx else None, token=token)
        extra = {}
        if info.get("strata"):
            # требования Strata к серверу — для модели и для каждого кванта: UI переключает
            # движок и квант без нового запроса
            extra["strata_needs"] = hfmodels.strata_needs(info)
            extra["strata_ctx"] = min(info.get("ctx") or hfmodels.STRATA_CTX, hfmodels.STRATA_CTX)
            # квант, который Strata не примет, — False: UI для него оставит llama.cpp
            extra["gguf_options"] = [{**o, "strata": hfmodels.strata_needs(info, o["weights_gib"])
                                      if hfmodels.strata_quant_ok(o["path"]) else False}
                                     for o in info.get("gguf_options") or []]
        # оценка «на моём ПК» едет вместе с карточкой: железо опрошено и закешировано
        return {"model": {**info, **extra, "local": localpc.fit(info, localpc.pc(env)),
                          "access": model_access(info, token)}}

    if path == "/api/local/pc":
        return {"pc": localpc.pc(env, refresh=(q.get("refresh") or [""])[0] == "1")}

    if path == "/api/local/status":
        return local_status(env)

    if path == "/api/local/job":
        with LJOB_LOCK:
            return {"running": LJOB["running"], "log": list(LJOB["log"]), "result": LJOB["result"],
                    "error": LJOB["error"], "title": LJOB["title"],
                    "elapsed": int(time.time() - LJOB["started"]) if LJOB["started"] else 0}

    if path == "/api/local/fit":
        # одна модель за запрос: UI проверяет список по несколько штук параллельно,
        # и отметки появляются по мере готовности, а не после самой медленной
        ref = (q.get("ref") or [""])[0]
        ctx = (q.get("ctx") or [""])[0]
        p = localpc.pc(env)
        try:
            # список «для домашнего ПК» — без чтения заголовков файлов: моделей там десятки
            info = localpc.model_info_cached(ref, ctx=int(ctx) if ctx else None, token=token,
                                             measure=False)
        except (RuntimeError, ValueError) as e:
            return {"ref": ref, "fit": {"status": "unknown", "text": str(e)}}
        return {"ref": ref, "fit": localpc.fit(info, p)}

    if path == "/api/wallets":
        clore = cli(env, q)
        rates = clore.currency_rates()
        out = []
        for w in clore.wallets():
            name = w.get("name") or ""
            try:
                amount = float(w.get("balance") or 0)
            except (TypeError, ValueError):
                amount = 0.0
            rate = rates.get(name)
            out.append({**w, "balance": amount, "rate_usd": rate,
                        "balance_usd": round(amount * rate, 2) if rate else None})
        return {"wallets": out, "total_usd": round(sum(w["balance_usd"] or 0 for w in out), 2)}

    if path == "/api/orders":
        clore = cli(env, q)
        servers = {int(s.get("id") or -1): s for s in clore.marketplace()}
        rates = clore.currency_rates(list(servers.values()))
        out = []
        for o in clore.my_orders():
            acc = order_access(o)
            sid = int(o.get("si") or -1)
            # сервер заказа: из маркетплейса, а у площадок, где арендованный сервер из
            # него пропадает, — из самого заказа
            srv = servers.get(sid) or o.get("server")
            brief = server_brief(srv, rates) if srv else {}
            rate = rates.get(o.get("currency") or "")
            as_usd = lambda v: (round(float(v) * rate, 3) if rate and isinstance(v, (int, float)) else None)  # noqa: E731
            price_day = as_usd(o.get("price"))   # цена заказа у Clore — за сутки
            out.append({
                "id": o.get("id"), "server": sid, "image": o.get("image"),
                "price_usd": round(price_day / PRICE_PERIOD_HOURS, 3) if price_day else None,
                "spend_usd": as_usd(o.get("spend")),
                "price": o.get("price"), "currency": o.get("currency"), "spend": o.get("spend"),
                "spot": bool(o.get("spot")), "created": o.get("ct"), "expired": bool(o.get("expired")),
                "host": acc["host"], "ports": acc["ports"], "http_url": acc["http_url"],
                "gpu": brief.get("gpu"), "gpu_count": brief.get("gpu_count"),
                "vram_gb": brief.get("vram_gb"),
                "api_url": (f"http://{acc['host']}:{acc['ports'][deploy.API_PORT]}/v1"
                            if acc["host"] and acc["ports"].get(deploy.API_PORT) else None),
            })
        out.sort(key=lambda x: x.get("created") or 0, reverse=True)
        return {"orders": out}

    if path == "/api/offers":
        clore = cli(env, q)
        num = lambda k, d=None: (_num(q[k][0], k) if q.get(k) and q[k][0] not in ("", "null") else d)  # noqa: E731
        # Оплата идёт по часам (проверено на живом заказе), поэтому баланс ограничивает
        # не цену сервера, а время его работы. Отдаём баланс как есть, чтобы в карточке
        # было видно, на сколько часов хватит денег.
        servers = clore.marketplace()
        rates = clore.currency_rates(servers)
        bal_usd = sum(a * rates.get(c, 0) for c, a in deploy.wallet_balances(clore).items())
        hidden = {}   # сколько серверов отсеял каждый фильтр — показываем под списком
        cpu_moe = (q.get("cpu_moe") or [""])[0] == "1"
        # «Только полный контекст»: снять потолки Strata и «экспертов в RAM» (131k) и скрыть
        # серверы, на которые весь контекст модели не влезает
        full_ctx = (q.get("full_ctx") or [""])[0] == "1"
        # Модель (из кэша карточки): по ней считаются контекст на каждом сервере и то,
        # какая часть экспертов при выгрузке останется на картах
        ref, info = (q.get("model") or [""])[0], None
        if ref:
            try:
                mctx = int(num("mctx", 0) or 0) or None
                info = localpc.model_info_cached(ref, ctx=mctx, token=token)
                gguf = (q.get("gguf") or [""])[0]
                opt = next((o for o in info.get("gguf_options") or [] if o["path"] == gguf), None)
                if opt:
                    info = {**info, "weights_gib": opt["weights_gib"], "vram_gib": opt["vram_gib"]}
            except Exception as e:  # noqa — оценки справочные, список серверов важнее
                print(f"  модель для оценок не прочиталась: {e}", flush=True)
                info = None
        # то, от чего зависят оценки: одинаково для списка и для серверов из очереди
        same = dict(
            servers=servers,
            order_type=(q.get("type") or ["on-demand"])[0],
            download_gib=num("weights", 0),
            # движок и квант нужны, чтобы не предлагать карты, на которых они не заведутся
            engine=(q.get("engine") or [""])[0] or None,
            quant=(q.get("quant") or [""])[0] or None,
            # эксперты в оперативке: меняет не фильтр, а сортировку — сервер с восемью
            # каналами памяти выигрывает у вдвое более дешёвого двухканального
            cpu_moe=cpu_moe,
            read_gpu_gib=num("read_gpu", 0), read_ram_gib=num("read_ram", 0),
            moe_fit=(hfmodels.moe_fit(info, info["weights_gib"],
                                      info["ctx"] if full_ctx else min(info["ctx"], hfmodels.MOE_CTX))
                     if cpu_moe and info else None))
        offers = deploy.find_offers(
            clore, **same,
            need_vram=num("vram", 0),
            need_disk=num("disk", 0),
            max_price_usd=num("max_price"),
            gpu_filter=(q.get("gpu") or [""])[0] or None,
            min_net=num("min_net", deploy.MIN_NET_DOWN_MBPS),
            need_ram=num("ram", 0),
            allow_old_gpu=(q.get("old_gpu") or [""])[0] == "1",
            allow_slow_region=(q.get("slow_region") or [""])[0] == "1",
            sort=(q.get("sort") or ["value"])[0] if (q.get("sort") or [""])[0] in ("value", "price") else "value",
            balance_usd=bal_usd or None,
            hidden=hidden,
            limit=int(num("limit", 30)))
        # Серверы из очереди аренды: сменили квант или контекст — они могли не пройти новые
        # фильтры и выпасть из списка, а оценка в очереди оставалась от прежнего кванта. Так
        # под Q8 с полным контекстом уходили карты, выбранные под Q4, и деплой отвергал все
        # уже после запуска. Считаем их отдельно, без фильтров
        want = {int(x) for x in (q.get("picked") or [""])[0].split(",") if x.strip().isdigit()}
        by_id = {int(o["id"]): o for o in offers}
        picked = [by_id[i] for i in want if i in by_id]
        if want - set(by_id):
            picked += [o for o in deploy.find_offers(clore, **same, need_vram=0, need_disk=0, min_net=0,
                                                     allow_old_gpu=True, blacklist=(), min_reliability=0,
                                                     allow_slow_region=True,
                                                     check_driver=False, limit=100_000)
                       if int(o["id"]) in want - set(by_id)]
        # Какой контекст модель получит на каждом сервере — та же оценка, что у деплоя.
        # Без неё в карточке модели «контекст 262k», а после аренды карты на 32 ГБ с Q8
        # в OpenCode оказывалось 110k, и узнавали об этом уже по ошибке переполнения.
        strata = (q.get("engine") or [""])[0] == hfmodels.ENGINE_STRATA
        if info:
            for o in offers + [o for o in picked if int(o["id"]) not in by_id]:
                # Strata держит длинный контекст почти бесплатно (KV после 32k — в RAM)
                if strata:
                    # Strata работает на одной карте: меньше требования — модель не поднимется
                    card = (o.get("vram_gb") or 0) / max(o.get("gpu_count") or 1, 1)
                    need = hfmodels.strata_needs(info)["vram_gib"]
                    o["ctx_est"] = hfmodels.strata_ctx(info, full_ctx) if card >= need else 0
                else:
                    o["ctx_est"] = hfmodels.server_ctx(info, o.get("vram_gb") or 0,
                                                       o.get("gpu_count") or 1, cpu_moe,
                                                       full=full_ctx)["ctx"]
                # та же карта (и их число) с той же моделью уже арендовалась — показываем
                # не оценку, а замер из журнала аренд
                m = history.measured(o.get("gpu"), o.get("gpu_count"), info.get("repo_id"),
                                     (q.get("gguf") or [""])[0] or None, o.get("vram_gb"),
                                     ctx_model=None if strata else info.get("ctx"),
                                     cpu_moe=None if strata else cpu_moe,
                                     engine=hfmodels.ENGINE_STRATA if strata else info.get("engine"))
                # замер прошлой аренды с урезанным контекстом про полный ничего не говорит
                if m and not (full_ctx and (m.get("ctx") or 0) < (info.get("ctx") or 0)):
                    o["measured"] = m
            if full_ctx and info.get("ctx"):
                keep = [o for o in offers if (o.get("ctx_est") or 0) >= info["ctx"]]
                if len(keep) < len(offers):
                    hidden["полный контекст не влезает"] = len(offers) - len(keep)
                offers = keep
        return {"balance_usd": round(bal_usd, 2),
                "max_hourly_usd": round(bal_usd, 2) if bal_usd else 0,
                "hidden": hidden,
                # эхом возвращаем режим: по нему UI понимает, что сортировка учитывала
                # каналы памяти, и показывает их в карточке сервера
                "cpu_moe": cpu_moe,
                # чего из очереди тут нет — того нет и на площадке: заняли или сняли
                "picked": picked,
                "offers": offers}

    if path == "/api/blacklist":
        return {"servers": deploy.blacklist_load()}

    if path == "/api/history":
        return {"summary": history.summary(), "orders": history.recent(60)}

    if path == "/api/idle":
        return idlewatch.status()

    if path == "/api/job":
        with JOB_LOCK:
            job = pick_job((q.get("id") or [""])[0])
            brief = lambda j: {  # noqa: E731
                "id": j["id"], "title": j["title"], "running": j["running"], "error": j["error"],
                "race": j["race"], "stopping": j["running"] and j["stop"].is_set(),
                "status": (j["result"] or {}).get("status"),
                "orders": [str(o) for o in deploy.live_orders(j["id"])],
                "elapsed": int((j["ended"] or time.time()) - j["started"]) if j["started"] else 0}
            jobs = [brief(j) for j in JOBS.values() if j["started"]]
            if not job:
                return {"id": 0, "running": False, "stopping": False, "log": [], "result": None,
                        "error": None, "title": None, "elapsed": 0, "jobs": jobs}
            return {**brief(job), "log": list(job["log"]), "result": job["result"], "jobs": jobs}

    raise FileNotFoundError(path)


def api_post(path, body, local=True):
    """local — запрос пришёл с этого же компьютера."""
    if not isinstance(body, dict):
        raise ValueError("ожидался JSON-объект")
    env = deploy.load_env()

    if path == "/api/settings":
        known = setting_keys()
        updates = {k: str(v).strip() for k, v in (body or {}).items() if k in known}
        # перевод строки внутри значения дописал бы в .env посторонний ключ
        bad = sorted(k for k, v in updates.items() if "\n" in v or "\r" in v)
        if bad:
            raise ValueError("значение должно быть одной строкой: " + ", ".join(bad))
        if updates:
            deploy.save_env_keys(updates)
        return {"ok": True, "saved": sorted(updates)}

    if path == "/api/key":
        # ключ к развёрнутой модели — вставить в сторонний клиент. Раньше за ним лезли в .env.
        # Только с этого компьютера: UI, открытый в сеть (--host), ключи не раздаёт
        if not local:
            raise ValueError("ключ показывается только на компьютере, где запущена программа")
        if not env.get("API_KEY"):
            raise ValueError("ключ вашего API не задан (вкладка «Настройки»)")
        return {"key": env["API_KEY"]}

    if path == "/api/local/run":
        run_local(env, body or {}, env.get("HF_TOKEN") or None)
        return {"ok": True}

    if path == "/api/local/stop":
        # останавливаем и установку (если идёт), и запущенный сервер
        LJOB_STOP.set()
        return {"ok": True, "stopped": localrun.stop_running(env, logf=ljob_log)}

    if path == "/api/local/delete":
        with LJOB_LOCK:
            if LJOB["running"]:
                raise ValueError("идёт установка — удалять модели можно после неё "
                                 "(или остановите её кнопкой «Остановить»)")
        localrun.delete_model(env, str((body or {}).get("repo") or ""))
        return {"ok": True}

    if path == "/api/local/firewall":
        exe = localrun.load_state(env).get("exe")
        if not exe:
            raise ValueError("сначала запустите модель в обычном режиме — правило ставится на её llama-server")
        localrun.firewall_block(exe)
        return {"ok": True}

    if path == "/api/local/opencode":
        st = localrun.load_state(env)
        if not st or not localrun.status(env).get("running"):
            raise ValueError("на этом ПК модель не запущена")
        ok = deploy.update_opencode(st["url"], st["key"], st["repo"].split("/")[-1],
                                    logf=ljob_log, ctx=int(st["ctx"]), engine="llamacpp",
                                    origin="мой ПК")
        return {"ok": ok, "paths": list(deploy.OPENCODE_CFG_USED)}

    if path == "/api/claude/desktop-off":
        return {"ok": True, "removed": deploy.remove_claude_desktop()}

    if path == "/api/claude":
        # куда прописать Claude: target = cli | desktop, where = local | clore
        b = body or {}
        if b.get("where") == "local":
            st = localrun.load_state(env)
            if not st or not localrun.status(env).get("running"):
                raise ValueError("на этом ПК модель не запущена")
            url, key, ctx = st["url"], st["key"], int(st["ctx"])
            title, origin, engine = st["repo"].split("/")[-1], "мой ПК", "llamacpp"
        else:
            current = deploy.load_env()
            if not current.get("API_URL"):
                raise ValueError("нет развёрнутой модели — сначала разверните её")
            url, key = current["API_URL"], current.get("API_KEY", "")
            ctx = int(current.get("CTX") or deploy.DEFAULT_CTX)
            title = (current.get("MODEL_REPO") or "").split("/")[-1]
            origin = (deploy.PROVIDERS.get(current.get("PROVIDER") or deploy.DEFAULT_PROVIDER) or {}).get("title", "Clore")
            engine = current.get("ENGINE")
        if b.get("target") == "desktop":
            return {"ok": True, **deploy.write_claude_desktop(url, key, title, origin, engine,
                                                               logf=ljob_log if b.get("where") == "local" else job_log)}
        return {"ok": True, **deploy.write_claude_launcher(url, key, ctx, title, origin, engine,
                                                            logf=ljob_log if b.get("where") == "local" else job_log)}

    if path == "/api/local/bench":
        st = localrun.load_state(env)
        if not st:
            raise ValueError("на этом ПК модель не запущена")
        speed = deploy.bench(st["url"], st["key"], localrun.MODEL_NAME)
        return {"ok": bool(speed), "tokens_per_sec": speed}

    if path == "/api/opencode":
        # Отдельная кнопка: деплой мог пройти до установки OpenCode, и тогда провайдера
        # прописывать было некуда. Заодно показывает точный путь — именно его ищут,
        # когда «модели нет в списке».
        current = deploy.load_env()
        if not current.get("API_URL"):
            raise ValueError("нет развёрнутой модели — сначала разверните её")
        ok = deploy.update_opencode(current["API_URL"], current.get("API_KEY", ""),
                                    (current.get("MODEL_REPO") or "").split("/")[-1],
                                    logf=job_log,
                                    ctx=int(current.get("CTX") or deploy.DEFAULT_CTX),
                                    engine=current.get("ENGINE"),
                                    # у Strata нет /props: что модель рассуждает, говорим сами
                                    reasoning=True if current.get("ENGINE") == hfmodels.ENGINE_STRATA else None)
        return {"ok": ok, "paths": list(deploy.OPENCODE_CFG_USED)}

    if path == "/api/theme":
        # Оформление живёт отдельным файлом поверх style.css: так базовые стили остаются
        # нетронутыми, а выбранная тема — это несколько переопределённых переменных,
        # которые можно снять одной кнопкой.
        css = str((body or {}).get("css") or "")
        if (body or {}).get("reset"):
            css = ""
        if len(css) > 8000 or "</" in css:
            raise ValueError("слишком большая или подозрительная тема")
        name = (body or {}).get("name") or "исходное оформление"
        with open(os.path.join(STATIC, "theme.css"), "w", encoding="utf-8") as f:
            f.write("/* %s */\n%s" % (name, css))
        return {"ok": True, "name": (body or {}).get("name") or ""}

    if path == "/api/blacklist":
        # сервер мог попасть в список по разовой причине (упал Hugging Face, а не хост),
        # поэтому список обязан быть управляемым, а не только пополняемым
        if (body or {}).get("clear"):
            deploy._bl_write({})
        elif (body or {}).get("remove") is not None:
            deploy.blacklist_remove(body["remove"])
        return {"ok": True, "servers": deploy.blacklist_load()}

    if path == "/api/preset":
        b = body or {}
        bad = sorted(k for k in deploy.PRESET_FIELDS
                     if isinstance(b.get(k), str) and ("\n" in b[k] or "\r" in b[k]))
        if bad:
            raise ValueError("значение должно быть одной строкой: " + ", ".join(bad))
        if b.get("model"):
            _num(b.get("max_price"), "цена")      # проверка: «abc» в цене не сохраняем
        return {"ok": True, "preset": deploy.save_preset(b)}

    if path == "/api/preset/deploy":
        # тот же путь, что у кнопки «Арендовать и развернуть», только поля — из пресета
        preset = deploy.load_preset()
        if not preset.get("model"):
            raise ValueError("пресет по умолчанию не задан")
        body = {**preset, "force": bool((body or {}).get("force")), "parallel": bool((body or {}).get("parallel")),
                "dry_run": bool((body or {}).get("dry_run"))}
        path = "/api/deploy"

    if path == "/api/deploy":
        cfg = {
            "model": (body.get("model") or "").strip(),
            "ctx": int(body["ctx"]) if body.get("ctx") else None,
            "max_price_usd": _num(body.get("max_price"), "цена"),
            # фильтры вкладки «Сервер» — автоподбор деплоя должен искать по ним же
            "min_vram": _num(body.get("min_vram"), "VRAM"),
            "min_disk": _num(body.get("min_disk"), "диск"),
            "min_net": _num(body.get("min_net"), "сеть"),
            "min_ram": _num(body.get("min_ram"), "RAM"),
            "allow_old_gpu": bool(body.get("old_gpu")),
            "slow_region": bool(body.get("slow_region")),     # не скрывать серверы в Китае
            "currency": body.get("currency") or "auto",   # валюта списания; USD — только отображение
            "order_type": body.get("order_type") or "on-demand",
            # очередь серверов из UI: не поднялся первый — деплой идёт ко второму.
            # Одиночный server_id остаётся ради старых вызовов API
            "server_ids": deploy.picked_servers(body),
            "gpu_filter": (body.get("gpu_filter") or "").strip() or None,
            "image": (body.get("image") or "").strip() or None,
            "gguf_file": (body.get("gguf_file") or "").strip() or None,
            # движок для моделей, которые умеет Strata: strata / llamacpp (иначе — авто)
            "engine": body.get("engine") if body.get("engine") in ("strata", "llamacpp") else None,
            # эксперты MoE в оперативке: дешевле сервер ценой части скорости
            "cpu_moe": bool(body.get("cpu_moe")),
            # «только полный контекст»: без потолка 131k и только серверы, куда он влезает
            "full_ctx": bool(body.get("full_ctx")),
            # параллельная установка на всех выбранных серверах: остаётся самый быстрый
            "race": bool(body.get("race")),
            # порядок автоподбора — тот же, что в списке серверов
            "sort": body.get("sort") if body.get("sort") in ("value", "price") else "value",
            "ssh_password": (body.get("ssh_password") or "").strip() or None,
            "force": bool(body.get("force")),
            "dry_run": bool(body.get("dry_run")),
        }
        if not cfg["model"]:
            raise ValueError("не выбрана модель")
        cfg["provider"] = deploy.provider_of(env, body.get("provider") or None)
        if not deploy.provider_key(env, cfg["provider"]):
            title = deploy.PROVIDERS[cfg["provider"]]["title"]
            raise ValueError(f"не задан API-ключ {title} (вкладка «Настройки»)")
        if not env.get("API_KEY"):
            raise ValueError("не задан ключ вашего API (вкладка «Настройки»)")
        busy = running_jobs()
        if busy and not cfg["dry_run"] and not body.get("parallel"):
            raise ValueError("деплой уже идёт — дождитесь его, остановите или запустите второй "
                             "параллельно (кнопка на вкладке «Деплой»)")
        if busy:
            cfg["force"] = True          # второй сервер — это и есть «ещё один»
        # Раньше «деплой запущен» показывался и тогда, когда модель уже работала: задача
        # тихо завершалась статусом already-running, и было непонятно, что произошло
        if (not cfg["force"] and not cfg["dry_run"] and env.get("ORDER") and env.get("API_URL")
                and deploy.api_alive(env["API_URL"], env.get("API_KEY") or "", timeout=5)):
            raise ValueError(f"заказ {env['ORDER']} уже работает ({env['API_URL']}). Нужен ещё "
                             f"один сервер — поставьте галочку «арендовать ещё один сервер»")
        return {"ok": True, "job": run_deploy(cfg)}

    if path == "/api/deploy/stop":
        with JOB_LOCK:
            job = pick_job(body.get("id"))
            if not job or not job["running"]:
                raise ValueError("деплой не идёт")
            job["stop"].set()
        job_log("⏹ остановка по кнопке", job["id"])
        # Заказы отменяет сам поток деплоя — те, что он арендовал. Отсюда их трогать
        # нельзя: по номеру из .env можно было отменить чужой работающий сервер, а заказ,
        # который создаётся в эту секунду, в .env ещё не записан.
        return {"ok": True}

    if path == "/api/cancel":
        oid = body.get("order") or env.get("ORDER")
        if not oid:
            raise ValueError("не указан заказ")
        # Заказ мог погаснуть сам (Clore гасит его, когда контейнер завершился). Тогда
        # cancel_order отвечает ошибкой, и раньше на этом всё заканчивалось: карточка
        # «Текущий сервер» продолжала показывать мёртвый заказ, и убрать её было нечем.
        # Теперь «уже неактивен» считается тем же исходом, что и успешная отмена.
        err = deploy.cancel_order_safe(cli(env, body), int(oid),
                                       body.get("issue"), logf=job_log, attempts=2, pause=3,
                                       how="user")
        if err is not None:
            raise RuntimeError(f"заказ {oid} отменить не удалось — он продолжает "
                               f"оплачиваться: {err}")
        # .env читаем заново: пока шла отмена, деплой мог записать туда новый заказ
        fresh = deploy.load_env()
        # Чей это заказ, спрашиваем до чистки списков. Единственный заказ идущего деплоя — значит,
        # останавливаем и его: иначе поток примет отменённый сервер за неподнявшийся и арендует
        # следующий. Один из нескольких в гонке — она продолжится без него
        owner = deploy.live_job(oid)
        alone = owner is not None and len(deploy.live_orders(owner)) <= 1
        deploy.env_list_edit("RACE_ORDERS", drop=[oid])
        deploy.forget_live(oid)
        if alone:
            with JOB_LOCK:
                job = JOBS.get(owner)
                if job:
                    job["stop"].set()
            if job:
                job_log(f"заказ {oid} отменён вручную — останавливаю деплой", owner)
        current = str(fresh.get("ORDER") or "")
        if str(oid) == current:
            deploy.save_env_keys({"ORDER": "", "SERVER": "", "API_URL": "", "SSH": ""})
        return {"ok": True, "cancelled": oid}

    if path == "/api/bench":
        url = body.get("api_url") or env.get("API_URL")
        if not url:
            raise ValueError("нет API_URL")
        speed = deploy.bench(url, env.get("API_KEY") or "", body.get("model") or deploy.MODEL_NAME)
        return {"ok": bool(speed), "tokens_per_sec": speed}

    if path == "/api/use":
        """Переключить .env и OpenCode на уже существующий заказ Clore. Идущему деплою это не
        мешает: его заказы ведутся отдельно, текущим он станет, когда модель ответит."""
        oid = int(body["order"])
        clore = cli(env, body)
        order = clore.order(oid)
        if not order:
            raise ValueError(f"заказ {oid} не найден")
        acc = order_access(order)
        if not (acc["host"] and acc["ports"].get(deploy.API_PORT)):
            raise ValueError("у заказа ещё нет проброшенного порта API")
        url = f"http://{acc['host']}:{acc['ports'][deploy.API_PORT]}/v1"
        ssh = f"ssh -p {acc['ports'].get(22, 22)} root@{acc['host']}"
        key = env.get("API_KEY") or ""
        # Модель, контекст и движок — с самого сервера: иначе карточка, OpenCode и Claude
        # остались бы с моделью прошлого деплоя
        same = str(oid) == str(env.get("ORDER") or "")
        m = deploy.order_model(acc["host"], acc["ports"], url, key)
        repo = m["repo"] or (env.get("MODEL_REPO") if same else "") or ""
        ctx = m["ctx"] or (int(env.get("CTX") or 0) if same else 0) or deploy.DEFAULT_CTX
        engine = m["engine"] or (env.get("ENGINE") if same else "") or ""
        deploy.save_env_keys({"PROVIDER": deploy.provider_of(env, body.get("provider") or None),
                              "ORDER": str(oid), "SERVER": str(order.get("si")),
                              "API_URL": url, "SSH": ssh, "MODEL_REPO": repo,
                              "CTX": str(ctx), "ENGINE": engine})
        deploy.update_opencode(url, key, repo.split("/")[-1] or None, logf=job_log,
                               ctx=ctx, engine=engine or None,
                               # у Strata нет /props: что модель рассуждает, говорим сами
                               reasoning=True if engine == hfmodels.ENGINE_STRATA else None)
        warn = None
        if not m["repo"] and not same:
            warn = ("сервер не сообщил, какая на нём модель (заказ старой версии) — "
                    f"контекст {'взят у движка' if m['ctx'] else 'по умолчанию'}: {ctx}")
        return {"ok": True, "api_url": url, "ssh": ssh, "model": repo, "ctx": ctx,
                "engine": engine, "warning": warn}

    raise FileNotFoundError(path)


# ---------- HTTP ----------
CONTENT_TYPES = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
                 ".css": "text/css; charset=utf-8", ".svg": "image/svg+xml",
                 ".ico": "image/x-icon", ".json": "application/json; charset=utf-8"}


class Handler(BaseHTTPRequestHandler):
    server_version = "UncensoredAI-UI"

    def log_message(self, fmt, *args):  # тише в консоли
        if "/api/job" not in (self.path or ""):
            print(f"  {self.command} {self.path}", flush=True)

    def _send(self, code, payload=None, raw=None, ctype="application/json; charset=utf-8"):
        data = raw if raw is not None else json.dumps(payload, ensure_ascii=False).encode()
        try:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)
        except (ConnectionError, OSError):
            # клиент отвалился (браузер отменил запрос) — писать некуда, молчим
            self.close_connection = True

    def _static(self, path):
        rel = "index.html" if path in ("/", "") else path.lstrip("/")
        full = os.path.normpath(os.path.join(STATIC, rel))
        # sep обязателен: без него прошёл бы любой каталог-сосед с таким же префиксом
        if not full.startswith(STATIC + os.sep) or not os.path.isfile(full):
            return self._send(404, {"error": "not found"})
        with open(full, "rb") as f:
            data = f.read()
        ext = os.path.splitext(full)[1].lower()
        self._send(200, raw=data, ctype=CONTENT_TYPES.get(ext, "application/octet-stream"))

    def _foreign(self, post=False):
        """
        Причина, по которой запрос пришёл не от нашего UI, либо None.

        Сервер слушает локальный порт, но браузер пускает к нему любую открытую страницу:
        без этих проверок посторонний сайт мог запустить аренду, отменить заказ или
        переписать ключи в .env, а через DNS rebinding — ещё и прочитать лог деплоя.
          * Host — отсекает rebinding: чужой домен, указывающий на 127.0.0.1;
          * Origin / Sec-Fetch-Site — отсекают запросы со страниц других сайтов;
          * Content-Type — JSON с чужой страницы требует preflight, который мы не
            разрешаем; «простой» text/plain прошёл бы без него.
        """
        host = (self.headers.get("Host") or "").strip().lower()
        name = urllib.parse.urlsplit("//" + host).hostname or ""
        if not OPEN_BIND and name not in ALLOWED_HOSTS:
            return f"недопустимый Host: {host or 'пусто'}"
        if not post and not self.path.startswith("/api/"):
            # статика: переход по ссылке с другого сайта — обычное дело, а секретов в ней нет
            return None
        origin = (self.headers.get("Origin") or "").strip().lower()
        if origin and urllib.parse.urlsplit(origin).netloc != host:
            return "запрос с другого сайта"
        if (self.headers.get("Sec-Fetch-Site") or "").lower() in ("cross-site", "same-site"):
            return "запрос с другого сайта"
        if post:
            ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if ctype != "application/json":
                return "ожидался Content-Type: application/json"
        return None

    def do_GET(self):
        why = self._foreign()
        if why:
            return self._send(403, {"error": why})
        parsed = urllib.parse.urlparse(self.path)
        if not parsed.path.startswith("/api/"):
            return self._static(parsed.path)
        try:
            self._send(200, api_get(parsed.path, urllib.parse.parse_qs(parsed.query)))
        except FileNotFoundError:
            self._send(404, {"error": "неизвестный эндпоинт"})
        except (CloreError, RuntimeError, ValueError, SystemExit) as e:
            # SystemExit — так deploy сообщает о негодных настройках (площадка не подключена,
            # пресет не читается). Без него страница получала обрыв связи вместо текста ошибки
            self._send(400, {"error": str(e)})
        except ConnectionError:
            self.close_connection = True
        except Exception as e:  # noqa
            traceback.print_exc()
            self._send(500, {"error": f"{e.__class__.__name__}: {e}"})

    def do_POST(self):
        why = self._foreign(post=True)
        if why:
            return self._send(403, {"error": why})
        parsed = urllib.parse.urlparse(self.path)
        try:
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(max(length, 0)).decode() or "{}")
        except ValueError:
            return self._send(400, {"error": "ожидался JSON"})
        except ConnectionError:
            self.close_connection = True
            return
        try:
            local = self.client_address[0] in ("127.0.0.1", "::1", "::ffff:127.0.0.1")
            self._send(200, api_post(parsed.path, body, local))
        except FileNotFoundError:
            self._send(404, {"error": "неизвестный эндпоинт"})
        except (CloreError, RuntimeError, ValueError, KeyError, SystemExit) as e:
            self._send(400, {"error": str(e)})
        except ConnectionError:
            self.close_connection = True
        except Exception as e:  # noqa
            traceback.print_exc()
            self._send(500, {"error": f"{e.__class__.__name__}: {e}"})


class Server(ThreadingHTTPServer):
    # По умолчанию в очереди ждут 5 соединений, а страница при загрузке открывает больше: на
    # лишние Windows отвечает отказом, и UI показывал ошибку при работающей программе
    request_queue_size = 128
    daemon_threads = True


def _stop_job_on_exit():
    """
    UI закрывают посреди деплоя. Поток деплоя — фоновый и умрёт вместе с процессом, не
    отменив ничего. В гонке это десяток оплачиваемых серверов, поэтому её останавливаем
    и ждём отмены заказов. Обычный деплой не трогаем: сервер доустановится сам, но о том,
    что он оплачивается, говорим.
    """
    jobs = running_jobs()
    races = [j for j in jobs if j["race"]]
    if any(not j["race"] for j in jobs):
        print("⚠️ деплой шёл и прерван: арендованный сервер продолжает оплачиваться. "
              "Отменить заказ: python stop.py", flush=True)
    if not races:
        return
    print("идёт параллельная установка — отменяю её заказы, не закрывайте окно…", flush=True)
    for j in races:
        j["stop"].set()
    t0 = time.time()
    try:
        while time.time() - t0 < 300:
            if not any(j["running"] for j in races):
                print("заказы гонки отменены", flush=True)
                return
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    print("⛔ не дождался отмены заказов гонки — запустите python stop.py", flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--no-browser", action="store_true")
    args = ap.parse_args()

    global OPEN_BIND
    bind = args.host.strip("[]").lower()
    if bind in ("0.0.0.0", "::", ""):
        # имя, под которым придут из сети, заранее неизвестно — Host проверить нечем;
        # проверки Origin и Content-Type остаются
        OPEN_BIND = True
        print("⚠️ UI слушает все интерфейсы: он доступен из сети без пароля, "
              "а в нём ключи и аренда за деньги", flush=True)
    else:
        ALLOWED_HOSTS.add(bind)

    url = f"http://{args.host}:{args.port}/"
    srv = Server((args.host, args.port), Handler)
    threading.Thread(target=_market_warmer, daemon=True).start()
    # Сторож простоя: отменяет наш сервер, к которому час никто не обращался. Если он уже
    # работает фоновым процессом (после deploy.bat), поток ждёт и подхватит, когда тот выйдет
    threading.Thread(target=idlewatch.run, kwargs={"stop": IDLE_STOP, "daemon": False},
                     daemon=True).start()
    print(f"UncensoredAI UI: {url}  (Ctrl+C чтобы остановить)", flush=True)
    if not args.no_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nостановлено")
        _stop_job_on_exit()
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()
