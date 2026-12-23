# -*- coding: utf-8 -*-
"""
Журнал аренд: что обещал прогноз и что вышло на деле, сколько стоила каждая аренда.

Файл history.jsonl рядом с программой (не уходит в git): по строке на событие.
  rent   — заказ создан: сервер, модель, прогноз контекста и скорости, цена в час
  ready  — модель поднялась: фактический контекст, скорость генерации и обработки промпта,
           вызов инструментов, адрес API (по нему сторож простоя читает /metrics)
  fail   — сервер не поднялся: причина
  end    — заказ больше не оплачивается: кто и почему его закрыл, сколько он стоил

Зачем:
* «Измерено» в списке серверов: для уже знакомой пары «карта + модель» UI показывает
  настоящие контекст и скорость, а не оценку.
* Сколько денег ушло на серверы, которые так и не заработали. На площадке независимых
  хостов таких немало, и «цена рабочего сервера» — это все траты, делённые на удачные.
* Калибровка оценок: каждая строка — готовая точка «прогноз против факта».

Стоимость — оценка: часы между арендой и закрытием × цена в час при аренде. Если площадка
сообщила, сколько списано по заказу (Clore — поле spend), берём это число.
"""
import contextlib
import json
import os
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
HISTORY_PATH = os.environ.get("UNCENSORED_HISTORY") or os.path.join(HERE, "history.jsonl")
_LOCK = threading.Lock()
# сколько хранить: дальше файл только растёт, а старые цены и хосты уже ничего не говорят
KEEP_DAYS = 180


@contextlib.contextmanager
def _file_lock(limit=5.0):
    """
    Журнал дописывают сразу несколько процессов: UI, deploy.bat, сторож, stop.py. На Windows
    одновременная дозапись затирает чужие строки, а потерянное «поднялся» — это сервер,
    который сторож сочтёт мёртвым. Не дождались замка — пишем без него: событие важнее.
    """
    path, fd, t0 = HISTORY_PATH + ".lock", None, time.monotonic()
    while time.monotonic() - t0 < limit:
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            break
        except FileExistsError:
            try:
                if time.time() - os.path.getmtime(path) > 10:     # замок упавшего процесса
                    os.remove(path)
                    continue
            except OSError:
                pass
            time.sleep(0.02)
        except PermissionError:       # Windows: замок в этот миг удаляют
            time.sleep(0.02)
        except OSError:
            break
    try:
        yield
    finally:
        if fd is not None:
            os.close(fd)
            try:
                os.remove(path)
            except OSError:
                pass


def record(event, at=None, **fields):
    """Дописать событие (at — когда оно случилось, если не сейчас). Сбой записи журнала
    никогда не ломает деплой."""
    row = {"t": round(at or time.time(), 1), "event": event}
    row.update({k: v for k, v in fields.items() if v is not None})
    try:
        with _LOCK, _file_lock():
            with open(HISTORY_PATH, "a", encoding="utf-8") as f:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
    except OSError:
        pass
    return row


def load():
    rows = []
    try:
        # errors: строка, оборванная посреди русской буквы, не должна ронять весь журнал, а с
        # ним и сторожа простоя
        with open(HISTORY_PATH, encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if isinstance(r, dict) and r.get("event"):
                    rows.append(r)
    except OSError:
        pass
    return rows


def orders(rows=None):
    """События, сведённые по заказам: {order: {...поля всех событий..., "t_rent", "t_end"}}."""
    out = {}
    for r in rows if rows is not None else load():
        oid = str(r.get("order") or "")
        if not oid:
            continue
        o = out.setdefault(oid, {"order": oid})
        ev = r["event"]
        if ev == "rent":
            o.update({k: v for k, v in r.items() if k not in ("event", "t")})
            o["t_rent"] = r["t"]
        elif ev == "ready":
            o.update({k: v for k, v in r.items() if k not in ("event", "t")})
            # «поднялся» пишется дважды: сразу и потом с замерами — время берём первое
            o.setdefault("t_ready", r["t"])
            o["outcome"] = "ready"
        elif ev == "fail":
            o["fail_reason"] = r.get("reason") or r.get("why")
            o["fail_why"] = r.get("why")
            if o.get("outcome") != "ready":
                o["outcome"] = "fail"
        elif ev == "end":
            # первое закрытие — настоящее; повторная отмена уже закрытого ничего не меняет
            if "t_end" not in o:
                o["t_end"] = r["t"]
                o["end_how"] = r.get("how")
            # сумму списания площадка может назвать и отдельным событием, позже отмены
            if r.get("spend_usd") is not None and o.get("spend_usd") is None:
                o["spend_usd"] = r["spend_usd"]
        elif ev == "seen":
            o["t_seen"] = max(o.get("t_seen") or 0, r["t"])
    return out


def cost(o, now=None):
    """Сколько стоила аренда, $. Открытый заказ считается до последнего признака жизни."""
    if o.get("spend_usd") is not None:
        return float(o["spend_usd"])
    price = o.get("price_usd") or 0
    start = o.get("t_rent")
    if not price or not start:
        return 0.0
    end = o.get("t_end") or o.get("t_seen") or now or time.time()
    return max(0.0, (end - start) / 3600 * price)


def is_open(o):
    return not o.get("t_end")


def summary(now=None):
    """Итоги для UI: сколько аренд, сколько поднялось, сколько денег ушло впустую."""
    now = now or time.time()
    os_ = orders()
    s = {"rented": 0, "ready": 0, "failed": 0, "open": 0, "spent": 0.0, "wasted": 0.0,
         "per_working": None, "median_ready_min": None}
    waits = []
    for o in os_.values():
        if not o.get("t_rent"):
            continue
        s["rented"] += 1
        c = cost(o, now)
        s["spent"] += c
        if o.get("outcome") == "ready":
            s["ready"] += 1
            if o.get("t_ready"):
                waits.append((o["t_ready"] - o["t_rent"]) / 60)
        elif is_open(o):
            # ещё поднимается — не считаем ни удачей, ни потерей
            s["open"] += 1
        else:
            s["failed"] += 1
            s["wasted"] += c
    if s["ready"]:
        s["per_working"] = round(s["spent"] / s["ready"], 3)
    if waits:
        waits.sort()
        s["median_ready_min"] = round(waits[len(waits) // 2], 1)
    s["spent"] = round(s["spent"], 3)
    s["wasted"] = round(s["wasted"], 3)
    return s


def recent(limit=50, now=None):
    """Последние заказы для таблицы в UI, новые сверху."""
    now = now or time.time()
    rows = [o for o in orders().values() if o.get("t_rent")]
    rows.sort(key=lambda o: o["t_rent"], reverse=True)
    out = []
    for o in rows[:limit]:
        item = {k: o.get(k) for k in (
            "order", "provider", "server", "gpu", "gpu_count", "vram_gb", "repo", "gguf",
            "engine", "price_usd", "ctx_pred", "ctx_real", "tps_est", "tps", "pp_tps",
            "tool_call", "tool_detail", "offload", "outcome", "fail_reason", "end_how",
            "t_rent", "t_ready", "t_end", "n_cpu_moe")}
        item["cost"] = round(cost(o, now), 3)
        item["open"] = is_open(o)
        out.append(item)
    return out


def _norm_gpu(name):
    return " ".join(str(name or "").lower().replace("nvidia", "").replace("geforce", "").split())


def measured(gpu, gpu_count, repo, gguf=None, vram_gb=None, ctx_model=None, cpu_moe=None,
             engine=None):
    """
    Последний удачный замер для той же карты (и их числа) и той же модели (и кванта), при
    том же запрошенном контексте и том же режиме «эксперты в RAM» — иначе это другой запуск.
    VRAM сверяем грубо (±5%): «RTX 4090» на 24 и 48 ГБ — разные карты под одним именем.
    """
    best = None
    g, n = _norm_gpu(gpu), int(gpu_count or 1)
    for o in orders().values():
        if o.get("outcome") != "ready" or not o.get("ctx_real"):
            continue
        if _norm_gpu(o.get("gpu")) != g or int(o.get("gpu_count") or 1) != n:
            continue
        if (o.get("repo") or "").lower() != (repo or "").lower():
            continue
        if gguf and o.get("gguf") and o["gguf"] != gguf:
            continue
        if vram_gb and o.get("vram_gb") and abs(o["vram_gb"] - vram_gb) > 0.05 * vram_gb:
            continue
        if ctx_model and o.get("ctx_model") and int(o["ctx_model"]) != int(ctx_model):
            continue
        if cpu_moe is not None and bool(o.get("n_cpu_moe")) != bool(cpu_moe):
            continue
        if engine and o.get("engine") and o["engine"] != engine:
            continue
        if best is None or (o.get("t_ready") or 0) > (best.get("t_ready") or 0):
            best = o
    if not best:
        return None
    return {"ctx": best.get("ctx_real"), "tps": best.get("tps"), "pp_tps": best.get("pp_tps"),
            "tool_call": best.get("tool_call"), "at": best.get("t_ready"),
            "n_cpu_moe": best.get("n_cpu_moe")}


NET_DAYS = 14             # сколько верим замеру скорости: каналы меняются


def site_speeds(now=None):
    """
    {точка подключения: Мбит/с} — с какой скоростью веса качались оттуда на деле (медиана за
    NET_DAYS). Площадка показывает замер до ближайшего узла: 2026-12-22 у серверов в Китае
    стояло 1700 Мбит/с, а с Hugging Face шло от 1 до 70.
    """
    now = now or time.time()
    seen = {}
    for r in load():
        if r.get("event") == "net" and r.get("site") and now - (r.get("t") or 0) < NET_DAYS * 86400:
            seen.setdefault(str(r["site"]), []).append(float(r.get("mbps") or 0))
    return {k: sorted(v)[len(v) // 2] for k, v in seen.items()}


def open_ready(provider=None):
    """Наши поднявшиеся и ещё не закрытые заказы — их сторожит idlewatch."""
    return [o for o in orders().values()
            if is_open(o) and o.get("t_rent")
            and (provider is None or (o.get("provider") or "clore") == provider)]


def prune(now=None):
    """Убрать события старше KEEP_DAYS, кроме относящихся к ещё открытым заказам."""
    now = now or time.time()
    rows = load()
    keep_orders = {oid for oid, o in orders(rows).items() if is_open(o)}
    fresh = [r for r in rows if now - (r.get("t") or 0) < KEEP_DAYS * 86400
             or str(r.get("order") or "") in keep_orders]
    if len(fresh) == len(rows):
        return 0
    tmp = HISTORY_PATH + ".tmp"
    with _LOCK:
        with open(tmp, "w", encoding="utf-8") as f:
            for r in fresh:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
        os.replace(tmp, HISTORY_PATH)
    return len(rows) - len(fresh)
