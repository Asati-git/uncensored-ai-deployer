# -*- coding: utf-8 -*-
"""
hfmodels.py — поиск актуальных uncensored-моделей на Hugging Face, разбор произвольной
ссылки на репозиторий и определение формата квантования -> какой движок поднимать.

Всё на stdlib, HF-токен не обязателен (нужен только для gated-репозиториев).
"""
import concurrent.futures
import datetime
import http.client
import json
import os
import re
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

HF_API = "https://huggingface.co/api"

# По каким словам ищем «расцензуренные» модели. Порядок = приоритет в сводном списке.
UNCENSORED_TERMS = [
    "uncensored", "abliterated", "unfiltered", "amoral",
    "heretic", "josiefied", "dolphin", "tiger-gemma",
    # Линейки 2026 года: dealignai зовёт свой метод «de-align/CRACK», no-refusal —
    # обычное имя для LoRA поверх refusal-direction. Без этих слов они в сводку не попадали.
    "dealign", "no-refusal",
]
# Слова, по которым модель считается uncensored при проверке произвольной ссылки.
_UNCENSORED_RE = re.compile(
    r"uncensor|abliterat|unfilter|amoral|heretic|josiefied|dolphin|tiger-gemma|"
    r"no[-_]?refusal|decensor|orthogonal|neural[-_]?daredevil|lewd|unalign|"
    r"dealign|obliteratus",
    re.I,
)

# Движки: во что превращается формат весов
ENGINE_TABBY = "tabby"        # ExLlamaV3/V2 (.exl3/.exl2) -> TabbyAPI
ENGINE_LLAMACPP = "llamacpp"  # GGUF -> llama.cpp server
ENGINE_VLLM = "vllm"          # safetensors fp16/awq/gptq/fp8 -> vLLM
ENGINE_STRATA = "strata"      # GGUF избранных MoE -> Strata (горячие эксперты в VRAM)

# ───────── Strata ─────────
# Strata (github.com/Niko1221/Strata, MIT) — движок для больших MoE: все эксперты лежат в
# оперативке, самые частые из них кэшируются в видеопамяти, промах считает CPU параллельно с
# GPU, плюс спекуляция MTP. Замер 2026-11-29 на одних и тех же весах (Qwen3.8-Flash-Next
# IQ3_S): RTX 5090 — 165–204 ток/с против 44–45 у llama.cpp с экспертами в RAM, промпт
# 7000–8800 ток/с против 520–560; RTX 4090 — 131–162 против 39–40. Качество на наших
# задачах то же (7/7 на коде и агентная задача).
#
# Поднимает он не всё: только архитектуры, под которые в нём есть свой граф. Ключ — имя
# архитектуры из заголовка GGUF; чужие сборки этих архитектур (расцензуренные в том числе)
# он принимает как «свою сборку» (strata launch --model-path … --custom-label …).
STRATA_RELEASE = "v0.2.23"
STRATA_INSTALL_SHA256 = "d67f9fb21904dad2f19909452e67b79ba7f0fc93454b9447c3a02b91fc0002e4"
STRATA_MIN_CUDA = 12.9        # готовые движки: CUDA 12.9 (драйвер 575.51+) и 13.0 (580.65+)
STRATA_MIN_CC = 7.5           # общее для обоих пакетов движка: sm_75 и новее
STRATA_MIN_VRAM_GIB = 11.0    # плотная часть + KV первых 32k + буферы; остальное — кэш экспертов
STRATA_CTX = 131072           # KV после первых 32k уходит в RAM, длинный контекст почти бесплатен
STRATA_ARCHS = {
    "qwen4exp": {
        "title": "Qwen3.8-Flash-Next",
        # Ту же архитектуру GGUF носят и другие модели, а Strata знает только этот размер.
        # 2026-12-22: Qwen4-35B (2048 и 256 экспертов) ушла на Strata по одному имени
        # архитектуры — 4 сервера скачали по 56 ГиБ и упали с «this is not a model size
        # Strata knows»
        "hidden": 2560, "experts": 512,
        # Голова MTP для спекуляции — готовый пак Strata из репозитория SC117. Это стоковая
        # голова Qwen (не расцензуренная), годится любой сборке Flash-Next: каждый
        # предложенный ею токен всё равно проверяет основная модель. Закреплена ревизией.
        "mtp_repo": "SC117/Qwen3.8-Flash-Next-GSQ-RCO-abliterated-GGUF",
        "mtp_rev": "90a3350cd800ec1fe0d1660a38414ad9e985782f",
        "mtp_files": ["strata/rt/dense.bin", "strata/rt/dense.txt", "strata/rt/experts.bin",
                      "strata/rt/draft_vocab.bin"],
        "drafting": "mtp",
        # чем быстрее модель на Strata, чем на llama.cpp с экспертами в RAM (замер выше)
        "speedup": 4.0,
    },
}


def strata_recipe(arch, hidden, experts):
    """
    Что нужно Strata для этой модели, или None — Strata её не поднимает. Одной архитектуры
    мало: сверяем ширину и число экспертов. Размер неизвестен — тоже None: llama.cpp такую
    модель запустит, а ошибка здесь стоит аренды.
    """
    r = STRATA_ARCHS.get(str(arch or "").lower())
    return r if r and (int(hidden or 0), int(experts or 0)) == (r["hidden"], r["experts"]) else None


# Кванты Flash-Next, которые Strata не принимает (сверено по коду его упаковщика и ядер и
# заголовкам файлов): эксперты в Q2_K/Q3_K_S смешаны с Q4_0 так, что не совпадают ни с одной
# раскладкой каталога; IQ1_S, BF16/F16 — нет ядер; варианты «-MTP» orcarouter — другое число
# тензоров; AD-IQ4_XS AtomicChat и «-noPLE» — раскладка не та. Такие кванты идут на llama.cpp.
# AtomicChat (AD-…bpw): n-gram таблица в Q4_1, а Strata берёт её только в IQ4_NL/Q4_0/Q5_0/
# Q5_1/Q8_0/BF16/NVFP4 — проверено вживую: «per_layer_token_embd.weight is Q4_1».
_STRATA_BAD_QUANT = re.compile(r"(?<![a-z0-9])(q2_k(?:_[sl])?|q3_k_s|iq1_s|bf16|f16)(?![a-z0-9_])|"
                               r"[-_.]mtp\b|nople|-ad-\d+(?:\.\d+)?bpw|gyro-l", re.I)


def strata_quant_ok(gguf_path):
    """Примет ли Strata этот файл кванта (по имени; None/пусто — да)."""
    return not _STRATA_BAD_QUANT.search(str(gguf_path or ""))


def strata_needs(info, weights_gib=None):
    """
    Память сервера под Strata: {"vram_gib", "ram_gb", "ram_good_gb"}. Эксперты целиком лежат в
    закреплённой RAM; n-gram таблица (host-тензоры) — на диске, а в RAM, если её хватает (так
    быстрее промпт). На карте — плотная часть, KV первых 32k и кэш горячих экспертов на весь
    остаток видеопамяти: больше карта — быстрее, но меньшей ей не бывает.
    """
    w = float(weights_gib or info.get("weights_gib") or 0)
    moe = info.get("moe") or {}
    experts = w * float(moe.get("expert_share") or 0.6)
    host = w * host_share(moe)
    dense = max(w - experts - host, 0.5)
    return {"vram_gib": round(max(STRATA_MIN_VRAM_GIB, dense + 4.0), 1),
            "ram_gb": int(experts * 1.1 + 10),
            "ram_good_gb": int(experts * 1.1 + host + 14)}


def strata_ctx(info, full=False):
    """Контекст под Strata: STRATA_CTX, а с «только полный контекст» — весь контекст модели."""
    ctx = info.get("ctx") or STRATA_CTX
    return ctx if full else min(ctx, STRATA_CTX)


def use_strata(info, full=False):
    """Перевести модель на Strata: движок, требования к серверу, контекст. Изменяет info."""
    need = strata_needs(info)
    info.update(engine=ENGINE_STRATA, vram_gib=need["vram_gib"], strata_ram_gb=need["ram_gb"],
                strata_ram_good_gb=need["ram_good_gb"], ctx=strata_ctx(info, full),
                cpu_moe=None)
    return info

GIB = 1024 ** 3

# Контекст по умолчанию — нативный из конфига модели, если его KV-кэш не дороже
# KV_BUDGET_GIB. Раньше стоял жёсткий потолок 131k, и агенту (OpenCode) его не хватало:
# сессия постоянно сжималась, хотя у Qwen3.8 нативно 262k, а у GLM-5.3 и DeepSeek V4 — 1M.
# Причём у свежих гибридных и MLA-моделей полный контекст почти бесплатен: Qwen3.8-27B
# на 262k — +4 ГиБ к 131k, GLM-5.3 Flash на 1M — 5.5 ГиБ всего. Дорогой KV (плотные
# модели со старым вниманием) урезаем вдвое, пока не впишется, но не ниже CTX_CAP.
# Под конкретный сервер контекст потом ещё подгоняет ctx_for_vram. Вручную — поле
# «контекст» в UI или --ctx в CLI, любое значение до ctx_max.
DEFAULT_CTX = 32768
CTX_CAP = 131072
KV_BUDGET_GIB = 16


# ---------- HTTP ----------
class _SameHostAuth(urllib.request.HTTPRedirectHandler):
    """HF перенаправляет веса на свой CDN, и urllib нёс туда же заголовок с HF_TOKEN. Токен
    нужен только самому huggingface.co: на другом хосте ссылка уже подписана."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new and urllib.parse.urlsplit(newurl).netloc != urllib.parse.urlsplit(req.full_url).netloc:
            new.headers.pop("Authorization", None)
            new.unredirected_hdrs.pop("Authorization", None)
        return new


_OPENER = urllib.request.build_opener(_SameHostAuth)


def hf_open(req, timeout):
    """urlopen, который не отдаёт HF_TOKEN чужому хосту при редиректе."""
    return _OPENER.open(req, timeout=timeout)


def _get(path, token=None, timeout=25):
    headers = {"User-Agent": "UncensoredAI/1.0"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(f"{HF_API}/{path}", headers=headers)
    try:
        with hf_open(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        if e.code in (401, 403, 404):
            raise RuntimeError("репозиторий не найден, приватный или gated — проверьте ссылку "
                               "и задайте HF_TOKEN в настройках")
        try:
            text = e.read().decode(errors="replace")[:200]
        except (OSError, http.client.HTTPException):
            text = ""
        raise RuntimeError(f"Hugging Face HTTP {e.code}: {text}")
    except (OSError, http.client.HTTPException, ValueError) as e:
        # сюда же — оборванный ответ: раньше он летел мимо RuntimeError и ронял всю подборку
        raise RuntimeError(f"Hugging Face недоступен: {e}")


# ---------- ссылки ----------
_REPO_RE = re.compile(r"[A-Za-z0-9][\w.-]*/[A-Za-z0-9_][\w.-]*", re.ASCII)


def normalize_ref(value):
    """
    Принимает что угодно и возвращает repo_id 'owner/name':
      https://huggingface.co/owner/name/tree/main  -> owner/name
      hf.co/owner/name                             -> owner/name
      owner/name                                  -> owner/name
    """
    s = (value or "").strip()
    if not s:
        raise ValueError("пустая ссылка на модель")
    if "://" in s or re.match(r"(www\.)?(hf\.co|huggingface\.co)/", s, re.I):
        if "://" not in s:
            s = "https://" + s
        url = urllib.parse.urlparse(s)
        host = (url.hostname or "").removeprefix("www.")
        if host not in ("huggingface.co", "hf.co"):
            raise ValueError(f"нужна ссылка на huggingface.co, а это {host or value}")
        parts = [p for p in url.path.split("/") if p]
        if parts and parts[0] in ("datasets", "spaces"):
            raise ValueError(f"это ссылка на {'датасет' if parts[0] == 'datasets' else 'Space'}, а не на модель")
        if parts and parts[0] == "models":
            parts = parts[1:]
        if len(parts) < 2:
            raise ValueError(f"не похоже на репозиторий модели: {value}")
        s = "/".join(parts[:2])
    # «owner/name:Q4_K_M» — так модель записывают для ollama и llama.cpp: квант выбирают ниже
    s = s.strip("/").split(":")[0]
    if not _REPO_RE.fullmatch(s):
        raise ValueError(f"ожидался формат owner/name, получено: {value}")
    return s


# ---------- поиск ----------
# Периоды популярности. HF отдаёт только два точных счётчика: downloads (за 30 дней)
# и downloadsAllTime; недельных и дневных нет, поэтому неделя/день — это trendingScore
# (рейтинг HF «что популярно прямо сейчас») среди моделей, обновлённых за N дней.
PERIODS = {
    "all":   {"hf_sort": "downloads",     "key": "downloads_all", "fresh_days": None, "exact": True},
    "month": {"hf_sort": "downloads",     "key": "downloads",     "fresh_days": None, "exact": True},
    "week":  {"hf_sort": "trendingScore", "key": "trending",      "fresh_days": 7,    "exact": False},
    "day":   {"hf_sort": "trendingScore", "key": "trending",      "fresh_days": 2,    "exact": False},
    "new":   {"hf_sort": "lastModified",  "key": "updated",       "fresh_days": None, "exact": True},
}
DEFAULT_PERIOD = "month"


def _search_raw(term, sort="downloads", limit=30, token=None):
    q = urllib.parse.urlencode([
        ("search", term), ("sort", sort), ("direction", -1), ("limit", limit),
        # Фильтра по pipeline_tag здесь нет намеренно: у множества GGUF-репозиториев
        # (в том числе у DavidAU и других авторов расцензуренных сборок) тег не выставлен,
        # и с filter=text-generation они просто не находились — в выдаче оставались чужие
        # зеркала с нулём скачиваний. Лишнее отсекаем на своей стороне по _NON_LLM_RE.
        # без expand HF не отдаёт lastModified, счётчик за всё время, тренд и gated
        ("expand[]", "lastModified"), ("expand[]", "downloads"),
        ("expand[]", "downloadsAllTime"), ("expand[]", "trendingScore"),
        ("expand[]", "createdAt"), ("expand[]", "likes"),
        ("expand[]", "tags"), ("expand[]", "gated"),
    ])
    try:
        return _get(f"models?{q}", token)
    except RuntimeError:
        return []


# Чем HF отвечает на те же ключевые слова помимо языковых моделей: картиночные
# «uncensored»-чекпойнты, эмбеддеры, распознавание речи. Такое в список не нужно.
_NON_LLM_RE = re.compile(
    r"^(text-to-image|image-to-image|text-to-video|image-to-video|diffusers|stable-diffusion|"
    r"sentence-similarity|feature-extraction|automatic-speech-recognition|text-to-speech|"
    r"text-classification|token-classification|fill-mask|image-classification|"
    r"audio-classification|object-detection|controlnet|"
    r"image-generation|video-generation|comfyui|comfyui-gguf|flux|sdxl)$",
    re.I,
)


def _is_llm(tags):
    """
    Тег «lora» сам по себе ничего не значит: его носят и готовые сборки, влитые из адаптера
    (из-за него пропадали модели с миллионами скачиваний). Адаптер выдаёт base_model:adapter.
    """
    return not any(_NON_LLM_RE.match(t) or t.startswith("base_model:adapter:") for t in tags)


def _card(item):
    repo = item.get("id") or item.get("modelId") or ""
    tags = [str(t) for t in (item.get("tags") or [])]
    return {
        "repo_id": repo,
        "url": f"https://huggingface.co/{repo}",
        "downloads": int(item.get("downloads") or 0),            # за последние 30 дней
        "downloads_all": int(item.get("downloadsAllTime") or 0),  # за всё время
        "trending": int(item.get("trendingScore") or 0),          # тренд HF «сейчас»
        "likes": int(item.get("likes") or 0),
        "updated": (item.get("lastModified") or "")[:10],
        "created": (item.get("createdAt") or "")[:10],
        "format": detect_format(repo, tags),
        "bpw": detect_bpw(repo),
        "params_b": detect_params(repo),
        "gated": bool(item.get("gated")),
        "llm": _is_llm(tags),         # по всем тегам: ниже остаются только первые восемь
        "tags": [t for t in tags if not t.startswith(("license:", "region:", "arxiv:"))][:8],
    }


def search(query=None, period=DEFAULT_PERIOD, limit=40, fmt=None, token=None):
    """
    Без query — сводный список актуальных uncensored-моделей по всем ключевым словам.
    С query — обычный поиск по HF (строка идёт в HF как есть).
    period: ключ из PERIODS — all / month / week / day / new.
    fmt: None | 'exl3' | 'exl2' | 'gguf' | 'safetensors' — фильтр по формату весов.
    Возвращает dict: models + как именно посчитан период.
    """
    cfg = PERIODS.get(period) or PERIODS[DEFAULT_PERIOD]
    terms = [query] if query else UNCENSORED_TERMS
    per_term = max(10, limit // max(len(terms), 1) + 5)
    # «за всё время» и фильтр по формату сортируют/отсеивают на нашей стороне — берём выборку шире
    if cfg["key"] == "downloads_all" or fmt or cfg["fresh_days"]:
        per_term = min(100, per_term * 3)

    seen, out = set(), []
    for term in terms:
        for item in _search_raw(term, sort=cfg["hf_sort"], limit=per_term, token=token):
            card = _card(item)
            repo = card["repo_id"]
            if not repo or repo in seen:
                continue
            if not query and not _UNCENSORED_RE.search(repo):
                continue
            if not card["llm"]:
                continue
            if fmt and card["format"] != fmt:
                continue
            seen.add(repo)
            card["match"] = term
            out.append(card)

    relaxed = False
    if cfg["fresh_days"]:
        cutoff = (datetime.date.today() - datetime.timedelta(days=cfg["fresh_days"])).isoformat()
        fresh = [c for c in out if c["updated"] >= cutoff]
        if fresh:
            out = fresh
        else:  # за такой короткий срок ничего не обновлялось — показываем тренд без ограничения
            relaxed = True

    out.sort(key=lambda c: (c[cfg["key"]], c["downloads"]), reverse=True)
    return {"models": out[:limit], "period": period if cfg is PERIODS.get(period) else DEFAULT_PERIOD,
            "metric": cfg["key"], "exact": cfg["exact"], "relaxed": relaxed,
            "fresh_days": cfg["fresh_days"]}


# ---------- топ моделей для кодинга ----------
# Отобранный вручную список: расцензуренные модели, которые реально годятся писать код,
# а не просто болтать. Порядок = наша рекомендация. Живые счётчики подтягиваются с HF,
# мёртвые/переименованные репозитории выпадают сами.
#
# Карточка = семейство, внутри — его модели. Если модель выложили и в safetensors (vLLM),
# и в GGUF (llama.cpp) — это варианты одной записи, а не два пункта списка: сначала
# выбирают модель, формат — уже под конкретный сервер.
#
# Исключение — группа «Лучшие модели» в самом верху: там оригиналы от лабораторий, с
# цензурой на месте. Они тут не как рабочий вариант для этого проекта, а как точка
# отсчёта: с них снимают отказы все сборки ниже, и по ним видно, сколько стоит потолок.
# Во всех остальных группах — только расцензуренное, даже если рядом есть популярнее.
TOP_CODING = [
    {
        "family": "Лучшие модели",
        "tier": "с цензурой",
        "why": "Оригиналы от самих лабораторий: качество потолочное, но отказы никто не "
               "снимал — модель откажет там же, где откажет облачный сервис. Берите, "
               "если расцензуривание не нужно, а нужны официальные веса и максимум "
               "качества. Нужно без цензуры — ищите ту же базу в группах ниже.",
        "models": [
            {
                "title": "Qwen3.8-Flash-Next",
                "tier": "эталон качества",
                "base": "Qwen3.8-Flash-Next (Qwen), MoE 125B/6B актив., база от 2026-08",
                "why": "Самая востребованная база в подборке (6.6k лайков, 4.2M скачиваний "
                       "за месяц) — из неё сделаны почти все свежие расцензуренные сборки. "
                       "6B активных параметров из 125B: отсюда и отклик, и цена. Контекст "
                       "262k нативно, до 1M с YaRN.\n"
                       "Формат решает всё. Официальные веса — BF16, 335 ГиБ: это 8 карт "
                       "по 48 ГБ под vLLM, потому что vLLM держит всех 512 экспертов в "
                       "VRAM (разреженность MoE экономит вычисления, а не память). "
                       "GGUF от unsloth — те же веса без абляции, но квантованные: "
                       "UD-IQ4_XS 87 ГиБ, UD-Q4_K_XL 104 ГиБ, и к ним применима выгрузка "
                       "экспертов в оперативку — на карте остаётся 5–6 ГиБ при 108–127 ГБ "
                       "RAM. Берите GGUF, если нет восьми больших карт.",
                "variants": ["Qwen/Qwen3.8-Flash-Next",
                             "unsloth/Qwen3.8-Flash-Next-GGUF"],
            },
        ],
    },
    {
        "family": "Qwen",
        "tier": "основной выбор",
        "why": "Главное семейство открытых кодеров: в нём и самая свежая база, и самые "
               "удобные размеры, и больше всего готовых расцензуренных сборок. "
               "Если нет особых причин — берите отсюда.",
        "models": [
            {
                "title": "Qwen3.8-Flash-Next abliterated",
                "tier": "рекомендуем",
                "base": "Qwen3.8-Flash-Next, MoE 125B/6B актив., база от 2026-08",
                "why": "Та же база, что в «Лучших моделях», но с вырезанными отказами — "
                       "и лучшее соотношение качества к цене во всей подборке. Причина в "
                       "MoE: 97.6% веса приходится на экспертов, они уезжают в "
                       "оперативку, и на карте остаётся 5–6 ГиБ. UD-IQ4_XS — 87 ГиБ "
                       "весов (108 ГБ RAM), UD-Q4_K_XL — 104 ГиБ (127 ГБ RAM). То есть "
                       "модель уровня 125B поднимается на самой дешёвой карте, если в "
                       "заказе много памяти. Деплой ставит её на движок Strata: самые частые "
                       "эксперты он держит в видеопамяти — замер UD-Q4_K_XL на RTX 5090: "
                       "100–128 ток/с и ~6900 ток/с на промпте (на llama.cpp с экспертами "
                       "в RAM было бы ~40 и ~500). "
                       "Версия v2 (с 2026-10) — по словам huihui, изменён акцент абляции и "
                       "эксперты не тронуты: лучше для кода и текста. Кванты от IQ4_XS до "
                       "Q8_0 (175 ГиБ); первая версия оставлена для сравнения.",
                "variants": ["huihui-ai/Huihui-Qwen3.8-Flash-Next-abliterated-v2-GGUF",
                             "huihui-ai/Huihui-Qwen3.8-Flash-Next-abliterated-GGUF"],
            },
            {
                "title": "Qwen3.8-27B NEO-CODER-MAX",
                "tier": "всё в VRAM",
                "base": "Qwen3.8-27B, плотная 27B, база от 2026-08",
                "why": "Плотная модель, а значит целиком считается на карте: Q4_K_M — "
                       "16.8 ГиБ, Q6_K — 22 ГиБ, влезает в одну 24-гиговую. В отличие от "
                       "Flash-Next выше, скорость тут не зависит от оперативки — берите, "
                       "если важен ровный отклик, а не максимум качества. База свежая "
                       "(2026-08), сборка самая массовая из uncensored. Есть размышление "
                       "и вызовы инструментов. Бенчмарки в карточке автора — его "
                       "собственные замеры.",
                "variants": ["DavidAU/Qwen3.8-27B-TURBO-Fable-Cold-Fusion-735-882-"
                             "Heretic-Uncensored-NEO-CODER-MAX-MTP-GGUF"],
            },
            {
                "title": "Ternary Bonsai 2.5 27B",
                "tier": "самая лёгкая 27B, с цензурой",
                "base": "Qwen3.8-27B в тернарных весах (Prism ML), плотная 27.4B, выпуск от 2026-11",
                "why": "Тот же Qwen3.8-27B, но веса сжаты до трёх значений: файл 7.1 ГиБ "
                       "против 16.8 у Q4_K_M, хватает самой дешёвой карты на 12 ГБ. "
                       "Вызовы инструментов по независимому тесту предыдущей версии не "
                       "хуже оригинала, на трудных задачах — около 87% его результата: "
                       "берите ради цены и скорости, а не ради качества. Не "
                       "расцензурена. Версии 2.5 несколько дней, её цифры — заявления "
                       "авторов.",
                "variants": ["prism-ml/Ternary-Bonsai-2.5-27B-GGUF"],
            },
            {
                "title": "Qwen3-Coder-Next",
                "tier": "потолок качества",
                "base": "Qwen3-Coder-Next, MoE 80B/3B актив., база от 2026-01",
                "why": "Профильный кодер от самой Qwen, выше всех на агентных задачах "
                       "(>70% SWE-bench Verified). Но Q4_K_M весит 45 ГиБ, а при нехватке "
                       "VRAM скорость падает в разы. Режима размышления нет.",
                "variants": ["gueraf/Huihui-Qwen3-Coder-Next-abliterated-fp8",
                             "bartowski/huihui-ai_Qwen3-Coder-Next-abliterated-GGUF",
                             "huihui-ai/Huihui-Qwen3-Coder-Next-abliterated"],
            },
            {
                "title": "Qwen3.8-27B Coder390 EfficientThink",
                "tier": "reasoning",
                "base": "Qwen3.8-27B, плотная 27B, база от 2026-08",
                "why": "Та же свежая база, дотюнена под размышление с экономным бюджетом "
                       "токенов — сильнее на алгоритмах и отладке чужого кода. GGUF берите "
                       "от mradermacher: у huihui в репозитории только IQ3, для кода мало.",
                "variants": ["alpha2beta/Huihui-Qwen3.8-27B-Coder390-EfficientThink-"
                             "abliterated-GPTQ-Int4-sym-G128-MTP-BF16",
                             "mradermacher/Huihui-Qwen3.8-27B-Coder390-"
                             "EfficientThink-abliterated-GGUF",
                             "huihui-ai/Huihui-Qwen3.8-27B-Coder390-EfficientThink-abliterated"],
            },
            {
                "title": "Qwen3-Coder-30B-A3B",
                "tier": "быстрая и дешёвая",
                "base": "Qwen3-Coder-30B-A3B, MoE 30B/3B актив., база от 2025-07",
                "why": "Самая старая база в списке, но 3B активных параметров дают отклик, "
                       "которого нет ни у кого выше. Q4_K_M — 17.3 ГиБ.",
                "variants": ["jeffrog/Qwen3-Coder-30B-A3B-abliterated-FP8",
                             "Thaurock-z/Qwen3-Coder-30B-A3B-Instruct-abliterated-GGUF",
                             "huihui-ai/Huihui-Qwen3-Coder-30B-A3B-Instruct-abliterated"],
            },
            {
                "title": "Qwen2.5-Coder-14B",
                "tier": "дешёвый вход",
                "base": "Qwen2.5-Coder-14B, плотная 14B, база от 2024-11",
                "why": "Q4_K_M — 8.4 ГиБ: влезает даже в 12-гиговую карту, а значит и в "
                       "самый дешёвый заказ. Поколение старое, но для правок и мелких "
                       "задач хватает с запасом.",
                "variants": ["bartowski/Qwen2.5-Coder-14B-Instruct-abliterated-GGUF"],
            },
            {
                "title": "Qwen2.5-Coder-32B",
                "tier": "классика",
                "base": "Qwen2.5-Coder-32B, плотная 32B, база от 2024-11",
                "why": "Прошлое поколение, но до сих пор одна из самых надёжных: меньше "
                       "срывов формата, много квантов, предсказуемое поведение.",
                "variants": ["bartowski/Qwen2.5-Coder-32B-Instruct-abliterated-GGUF"],
            },
        ],
    },
    {
        "family": "GLM",
        "tier": "универсал",
        "why": "Не кодер по профилю, но пишет код на уровне топовых и лучше держит "
               "длинный диалог — когда модель нужна и для кода, и для всего остального.",
        "models": [
            {
                "title": "GLM-5.3 Flash",
                "tier": "одна карта + много RAM",
                "base": "GLM-5.3 Flash (Zhipu), MoE 288 экспертов, база от 2026-08",
                "why": "Самая залайканная abliterated-сборка GLM (337). Кванты крупные — "
                       "UD-IQ4_XS 146 ГиБ, UD-Q4_K_XL 186, UD-Q5_K_XL 224 — но 98.1% "
                       "веса это эксперты, и с выгрузкой в оперативку на карте остаётся "
                       "4.9-6.5 ГиБ. То есть четыре карты по 48 ГБ не нужны: хватит "
                       "одной дешёвой и 177-269 ГБ RAM. Платите скоростью — генерацию "
                       "считает CPU.",
                "variants": ["huihui-ai/Huihui-GLM-5.3-Flash-abliterated-GGUF"],
            },
        ],
    },
    {
        "family": "Mistral / Devstral",
        "tier": "агентный",
        "why": "Альтернатива Qwen: плотные модели без MoE — ведут себя предсказуемее "
               "на длинных правках.",
        "models": [
            {
                "title": "Devstral Small 2 24B",
                "tier": "агентный",
                "base": "Devstral Small 2 (Mistral), плотная 24B, база от 2025-11",
                "why": "Сделана под агентов в коде: 65.8% SWE-bench Verified при 24B — "
                       "лучший результат на гигабайт в списке.",
                "variants": ["AliBilge/Huihui-Devstral-Small-2-24B-Instruct-2512-abliterated"],
            },
        ],
    },
    {
        "family": "DeepSeek",
        "tier": "самое дорогое",
        "why": "Качество топовое, но расцензуренные сборки гигантские — это самое "
               "дорогое семейство в подборке. Обе модели MoE, так что выгрузка "
               "экспертов работает и тут, только упор переезжает с карт на объём "
               "оперативки, а такие хосты редки. Считайте стоимость заказа заранее.",
        "models": [
            {
                "title": "DeepSeek V4.1 Flash",
                "tier": "предел возможного",
                "base": "DeepSeek V4.1 Flash 1017, MoE 384 эксперта, база от 2026-10",
                "why": "Самая свежая и сильная, но и самая тяжёлая: FP8 — 475 ГиБ, то есть "
                       "8 карт по 80 ГБ. GGUF-сборки со снятыми отказами пока записаны "
                       "форками llama.cpp, и обычный llama.cpp их не открывает — поэтому "
                       "здесь только FP8 под vLLM. Квантов меньше Q4 полно, но для кода "
                       "они бесполезны — IQ1/IQ2 тут не вариант.",
                "variants": ["dealignai/DeepSeek-V4.1-Flash-1017-UNCENSORED-FP8"],
            },
            {
                "title": "DeepSeek V4 Flash 0731",
                "tier": "подъёмный DeepSeek",
                "base": "DeepSeek V4 Flash, MoE 256 экспертов, база от 2026-07",
                "why": "Прошлая версия, зато влезает в разумный заказ: Q4_K — 153 ГиБ, "
                       "4 карты по 48 ГБ, либо 14.4 ГиБ VRAM и 181 ГБ RAM с выгрузкой "
                       "экспертов. Если нужен именно DeepSeek, а не рекорд по "
                       "качеству — брать стоит эту.",
                "variants": ["huihui-ai/Huihui-DeepSeek-V4-Flash-0731-abliterated-GGUF",
                             "apetersson/DeepSeek-V4-Flash-0731-Abliterated-FP8"],
            },
        ],
    },
]


# Отдельная подборка: тут не «кодеры, с которых сняли отказы», а модели, где цензуру
# сносили агрессивнее всего — дообучением или хирургией по весам, с публичными замерами
# доли отказов. Код они тоже пишут, но выбирают их не за это.
TOP_UNCENSORED = [
    {
        "family": "Хирургия по весам",
        "tier": "максимум расцензуривания",
        "why": "Отказы вырезают прямо из весов, без дообучения. Показатели по отказам "
               "тут самые высокие из всего, что есть на Hugging Face, и сборки выходят "
               "на свежих базах быстрее, чем успевают дообучить. Расплата — модель "
               "неизбежно немного глупеет и может срываться в повторы: если поймали "
               "зацикливание, поднимите квант или возьмите модель из «Топ для кодинга».",
        "models": [
            {
                "title": "Qwen3.8-27B UNCENSORED (dealign)",
                "tier": "рекомендуем",
                "base": "Qwen3.8-27B, плотная 27B, база от 2026-08",
                "why": "Автор заявляет 99.7% на HarmBench — самый высокий показатель "
                       "из найденного. База та же, что у кодеров Qwen, Q4-квант "
                       "15.8 ГиБ — влезает в одну 24-гиговую карту. В файлах есть голова "
                       "MTP, и деплой включает угадывание токенов: замер Q8 на RTX 5090 — "
                       "92–128 ток/с вместо 51, промпт ~3500 ток/с, контекст 86k "
                       "(136k с KV q4_0).",
                "variants": ["dealignai/Qwen3.8-27B-UNCENSORED-GGUF"],
            },
            {
                "title": "Qwen3.8-Flash-Next UNCENSORED (orcarouter)",
                "tier": "лучший баланс",
                "base": "Qwen3.8-Flash-Next, MoE 125B/6B актив., база от 2026-08",
                "why": "Самая залайканная расцензуренная сборка этой базы — 1.2k лайков, "
                       "втрое больше ближайшей. Полная линейка квантов: "
                       "IQ4_XS 91 ГиБ, Q4_K_M 111, Q5_K_M 125, Q6_K 156, Q8_0 175. "
                       "Открытая альтернатива с такой же линейкой до Q8_0 — huihui v2 в "
                       "«Топе для кодинга». "
                       "97.6% веса — эксперты, поэтому с выгрузкой в оперативку хватает "
                       "5-6 ГиБ VRAM при 112-211 ГБ RAM: модель уровня 125B поднимается "
                       "на одной дешёвой карте. Деплой ставит её на движок Strata — в разы "
                       "быстрее llama.cpp (см. «⚡ Strata» вверху). Репозиторий закрытый: один раз "
                       "откройте его страницу на Hugging Face тем же аккаунтом, что и "
                       "HF_TOKEN, и нажмите «Agree and access repository» — доступ "
                       "выдаётся сразу. Деплой проверяет это до аренды.",
                "variants": ["orcarouter/Qwen3.8-Flash-Next-Uncensored-GGUF"],
            },
            {
                "title": "GLM-5.3 Flash UNCENSORED",
                "tier": "тяжёлая, но подъёмная",
                "base": "GLM-5.3 Flash (Zhipu), MoE 288 экспертов, база от 2026-08",
                "why": "Максимум качества без отказов. Формат решает цену сервера. "
                       "FP8 идёт на vLLM и быстрее, но весит 306 ГиБ — это 8 карт по "
                       "48 ГБ. GGUF — две сборки: huihui (Q4_K_XL 186 ГиБ, Q6_K_XL 272) "
                       "и GCSA-AiLab (Q4 128, Q6 219 и Q8_0 310 ГиБ — единственная "
                       "совместимая с Q8). Почти весь вес приходится на экспертов — с выгрузкой в "
                       "оперативку на карте остаются единицы ГиБ, зато нужно 220+ ГБ "
                       "RAM. Контекст до 1M. Если RAM на хосте много, GGUF выходит в "
                       "разы дешевле FP8 — но генерацию считает CPU, берите хост "
                       "на EPYC или Xeon Scalable. GGUF от orcarouter убран: он сделан "
                       "под экспериментальную ветку llama.cpp (архитектура «glm5next») "
                       "и на обычном llama.cpp не запускается.",
                "variants": ["dealignai/GLM-5.3-Flash-UNCENSORED-FP8",
                             "huihui-ai/Huihui-GLM-5.3-Flash-abliterated-GGUF",
                             "GCSA-AiLab/GLM-5.3-Flash-Uncensored-RCO-GSQ-GGUF-Original-Archive"],
            },
            {
                "title": "Inkling-2-Mini Uncensored (AtomicChat)",
                "tier": "свежая, лёгкая",
                "base": "Inkling-2-Mini (Thinking Machines), MoE 26.4B, выпуск от 2026-11",
                "why": "Самая быстрорастущая расцензуренная сборка ноября: 760k скачиваний "
                       "и почти 1k лайков за неделю. Веса небольшие — Q4_K 15.4 ГиБ, "
                       "Q8_0 26 ГиБ, контекст до 1M. Кэш контекста крупный: на 262k "
                       "нужно ~30 ГиБ VRAM, на карте 24 ГБ приложение само уменьшит "
                       "контекст. Шаблон чата совпадает с оригиналом. Модели неделя — "
                       "независимых замеров пока нет.",
                "variants": ["AtomicChat/Inkling-2-Mini-Uncensored-GGUF"],
            },
            {
                "title": "Gemma 4 31B ARA heretic",
                "tier": "плотная, в одну карту",
                "base": "Gemma-4-31B-it (Google), плотная 31.3B, выпуск от 2026-11",
                "why": "Старшая Gemma 4 со снятыми отказами (heretic): 260k скачиваний за "
                       "месяц. Q4_K_M 17.4 ГиБ, Q6_K 23.5, Q8_0 30.4 — Q4 помещается в "
                       "карту на 24 ГБ с урезанным контекстом. Шаблон чата — официальный "
                       "Gemma 4 с исправлениями вызова инструментов.",
                "variants": ["mradermacher/gemma-4-31B-it-ARA-heretic-GGUF"],
            },
            {
                "title": "DeepSeek-V4-Pro → Qwen3.5-9B heretic",
                "tier": "для слабой карты",
                "base": "DeepSeek-V4-Pro-Qwen3.5-9B (xtools-at), плотная 9B, выпуск от 2026-11",
                "why": "Дистилляция DeepSeek-V4-Pro в Qwen3.5-9B со снятыми отказами — "
                       "1.2M скачиваний за две недели. Q4_K_M 5.4 ГиБ, Q8_0 9.1 — "
                       "влезает в карту на 8 ГБ. Чудес от 9B не ждите: для правок и "
                       "вопросов, не для работы со всем репозиторием.",
                "variants": ["mradermacher/DeepSeek-V4-Pro-Qwen3.5-9B-UNCENSORED-heretic-GGUF"],
            },
        ],
    },
]

# ---------- экономные модели для домашнего ПК ----------
# Подборка по объёму видеопамяти: что реально поставить на свою машину. В отличие от двух
# других списков, здесь рядом с расцензуренной сборкой стоит и обычная — от лаборатории или
# проверенного квантователя. Причина практическая: на маленьких моделях абляция заметнее
# бьёт по связности, и в независимом сравнении расцензуренные сборки зацикливались на
# порядки чаще исходной. Иметь под рукой оригинал для кода — здравая страховка.
#
# Каждый репозиторий проверен 17.11.2026: существует, открыт, содержит обычные кванты, и
# наш разбор (model_info) выбирает в нём настоящий файл весов. Оценки «для чего годится» —
# сводка свежих руководств и обсуждений; цифры бенчмарков в карточках — заявления авторов.
#
# 18.11.2026 список сокращён до Qwen и моделей крупных лабораторий, по которым нашлись
# независимые отзывы (HN, обсуждения на HF, issues llama.cpp и OpenCode). Малоизвестные
# дообучения и модели без отзывов убраны. Перед добавлением расцензуренной сборки сравните
# её шаблон чата с шаблоном оригинала (поле gguf.chat_template в API Hugging Face): в
# сборках встречается зашитый в шаблон системный промпт.
TOP_ECONOMY = [
    {
        "family": "До 4 ГБ видеопамяти и без видеокарты",
        "tier": "правки и подсказки",
        "why": "Модели на 2–4 миллиарда параметров: квант весит 1–3 ГиБ и работает даже на "
               "ноутбуке без видеокарты. Это помощник уровня автодополнения — объяснить "
               "функцию, поправить кусок кода, ответить на вопрос. Для длинных агентных "
               "задач они малы: теряют нить через несколько шагов. Берите OpenCode, а не "
               "Claude Code — у второго один системный промпт занимает около 30 тысяч "
               "токенов.",
        "models": [
            {
                "title": "Qwen3.5-4B",
                "tier": "выбор по умолчанию",
                "base": "Qwen3.5-4B (Qwen), плотная 4.7B, база от 2026-02",
                "why": "Её чаще всего называют для карт до 6 ГБ и для работы на процессоре. "
                       "Q4_K_M — 2.6 ГиБ, Q8_0 — 4.2 ГиБ и всё ещё помещается в 6 ГБ. Умеет "
                       "вызывать инструменты, родной контекст 262k.",
                "variants": ["unsloth/Qwen3.5-4B-GGUF",
                             "HauhauCS/Qwen3.5-4B-Uncensored-HauhauCS-Aggressive"],
            },
            {
                "title": "Qwen3.5-2B",
                "tier": "для совсем слабого железа",
                "base": "Qwen3.5-2B (Qwen), плотная 2.3B, база от 2026-02",
                "why": "1.2 ГиБ в Q4_K_M — запустится где угодно. Быстрый собеседник и "
                       "подсказчик, но не агент: сложную задачу не удержит.",
                "variants": ["unsloth/Qwen3.5-2B-GGUF",
                             "HauhauCS/Qwen3.5-2B-Uncensored-HauhauCS-Aggressive"],
            },
        ],
    },
    {
        "family": "6–8 ГБ видеопамяти",
        "tier": "лёгкие агентные задачи",
        "why": "Класс 8–9 миллиардов параметров: квант Q4 весит около 5 ГиБ и целиком "
               "помещается в карту на 8 ГБ. С ними уже можно работать агентом в OpenCode — "
               "небольшие правки в нескольких файлах, вызовы инструментов. Многошаговые "
               "задачи на весь репозиторий им не по силам. Контекст на такой карте — "
               "около 32k.",
        "models": [
            {
                "title": "Qwen3.5-9B",
                "tier": "надёжная база",
                "base": "Qwen3.5-9B (Qwen), плотная 9.7B, база от 2026-02",
                "why": "Официальная модель, на которой построена половина этого класса; её "
                       "называют чаще всех для карт на 8 ГБ. Полная линейка квантов у "
                       "unsloth, расцензуренная сборка HauhauCS — самая залайканная "
                       "(2.5k); отказы она снимает надёжно, но по независимым замерам "
                       "отвечает на вопросы чуть менее точно, чем оригинал. "
                       "Q4_K_M — 5.3 ГиБ.",
                "variants": ["unsloth/Qwen3.5-9B-GGUF",
                             "HauhauCS/Qwen3.5-9B-Uncensored-HauhauCS-Aggressive"],
            },
            {
                "title": "MiMo V2.6 9B",
                "tier": "кодер от Xiaomi, с цензурой",
                "base": "MiMo-V2.6-Distill-Qwen-9B (Xiaomi), плотная 9.4B, база от 2026-09",
                "why": "Официальное дообучение Qwen3.5-9B под агентный код: по карточке "
                       "Xiaomi результат на SWE Pro вырос с 32.0 до 44.6. В OpenCode "
                       "хорошо планирует и выполняет явные шаги, но требует присмотра: "
                       "может бросить задачу на полпути. Если вызовы инструментов не "
                       "срабатывают — обновите llama.cpp: разбор её формата исправили "
                       "осенью 2026. Расцензуренной сборки с обычными квантами нет. "
                       "Q4_K_M — 5.4 ГиБ.",
                "variants": ["bartowski/MiMo-V2.6-Distill-Qwen-9B-GGUF"],
            },
            {
                "title": "DeepSeek-V4-Pro → Qwen3.5-9B",
                "tier": "без цензуры",
                "base": "DeepSeek-V4-Pro-Qwen3.5-9B (xtools-at), плотная 9B, выпуск от 2026-11",
                "why": "Дистилляция DeepSeek-V4-Pro в Qwen3.5-9B со снятыми отказами "
                       "(heretic), 1.2M скачиваний. Q4_K_M — 5.4 ГиБ. Независимых замеров "
                       "пока нет; для кода надёжнее Qwen3.5-9B выше.",
                "variants": ["mradermacher/DeepSeek-V4-Pro-Qwen3.5-9B-UNCENSORED-heretic-GGUF"],
            },
            {
                "title": "Gemma 4 E4B",
                "tier": "для чата и вопросов",
                "base": "Gemma-4-E4B-it (Google), плотная 8B, база от 2026-03",
                "why": "Сильная модель общего назначения от Google: берите для вопросов "
                       "и текста. Агентом её ставить не стоит — с вызовами инструментов "
                       "справляется заметно хуже Qwen. Q4_K_M — 4.6 ГиБ.",
                "variants": ["unsloth/gemma-4-E4B-it-GGUF",
                             "HauhauCS/Gemma-4-E4B-Uncensored-HauhauCS-Aggressive"],
            },
        ],
    },
    {
        "family": "12–16 ГБ видеопамяти",
        "tier": "уверенная работа с кодом",
        "why": "Сюда помещаются модели на 12–24 миллиарда параметров целиком, с запасом под "
               "контекст. Это уже рабочий инструмент для кода в OpenCode. Для тяжёлых "
               "агентных сценариев вроде Claude Code их всё ещё мало — если есть 32 ГБ "
               "оперативки, посмотрите и следующую группу: модель с экспертами в "
               "оперативке на той же карте окажется умнее.",
        "models": [
            {
                "title": "Ternary Bonsai 2.5 27B",
                "tier": "27B в карте на 12 ГБ, с цензурой",
                "base": "Qwen3.8-27B в тернарных весах (Prism ML), плотная 27.4B, выпуск от 2026-11",
                "why": "Qwen3.8-27B, сжатый до трёх значений на вес: файл 7.1 ГиБ вместо "
                       "15.4 у Q4_K_M, поэтому модель класса 24 ГБ целиком входит в карту "
                       "на 12 ГБ. Проверено на RTX с 12 ГБ: 7.7 ГиБ видеопамяти при "
                       "контексте 32k, 48 токенов в секунду, вызовы инструментов работают "
                       "на обычном llama.cpp. По независимому тесту предыдущей версии "
                       "вызовы инструментов не хуже обычного Qwen, а на трудных задачах "
                       "решает примерно 87% от его результата. Версии 2.5 несколько "
                       "дней, её собственные цифры — заявления авторов; долго размышляет. "
                       "Расцензуренной сборки нет.",
                "variants": ["prism-ml/Ternary-Bonsai-2.5-27B-GGUF"],
            },
            {
                "title": "Gemma 4 12B",
                "tier": "чат и лёгкие правки",
                "base": "Gemma-4-12B-it (Google), плотная 11.9B, база от 2026-05",
                "why": "«Безопасный выбор» для карты на 12 ГБ сразу в нескольких "
                       "руководствах: родные вызовы инструментов и очень лёгкий кэш "
                       "контекста — около гигабайта на 128k. Q4_K_M — 6.6 ГиБ, на 16 ГБ "
                       "берите Q8_0. По отзывам хороша в чате и на мелких правках, а на "
                       "записи больших файлов одним вызовом агент с ней срывается. "
                       "Шаблон чата Google чинил до июля 2026 — нужны свежие файлы.",
                "variants": ["unsloth/gemma-4-12b-it-GGUF",
                             "mradermacher/gemma-4-12B-it-uncensored-heretic-GGUF",
                             "HauhauCS/Gemma4-12B-QAT-Uncensored-HauhauCS-Balanced"],
            },
            {
                "title": "gpt-oss-20b",
                "tier": "только для OpenCode",
                "base": "gpt-oss-20b (OpenAI), MoE 20.9B, база от 2025-08",
                "why": "Открытая модель OpenAI: по тестам на написание кода держится "
                       "наравне с куда более крупными. Все кванты весят около 11 ГиБ — "
                       "в 12 ГБ впритык, в 16 ГБ свободно. Важно: её формат ответов "
                       "(Harmony) ломает вызовы инструментов в Cline и ненадёжен в "
                       "Claude Code — используйте с OpenCode и контекстом от 32k. "
                       "Сборка DavidAU — для чата: её вызовы инструментов никто не "
                       "проверял.",
                "variants": ["unsloth/gpt-oss-20b-GGUF",
                             "bartowski/huihui-ai_Huihui-gpt-oss-20b-BF16-abliterated-GGUF",
                             "DavidAU/OpenAi-GPT-oss-20b-HERETIC-uncensored-NEO-Imatrix-gguf"],
            },
            {
                "title": "Gemma 4 26B-A4B",
                "tier": "самая компактная с экспертами",
                "base": "Gemma-4-26B-A4B-it (Google), MoE 25.8B / ~4B актив., база от 2026-03",
                "why": "Квант IQ4_XS — 12.7 ГиБ и целиком помещается в 16 ГБ; на карте "
                       "8–12 ГБ работает с экспертами в оперативке (хватит 16–32 ГБ RAM). "
                       "Быстрая и мало «думает». Для кода уступает Qwen; в длинных "
                       "сессиях OpenCode, по отзывам, зацикливается — рассуждения лучше "
                       "выключить, задачи давать короткие.",
                "variants": ["unsloth/gemma-4-26B-A4B-it-GGUF",
                             "HauhauCS/Gemma4-26B-A4B-QAT-Uncensored-HauhauCS-Balanced-MTP"],
            },
            {
                "title": "Devstral Small 2 24B",
                "tier": "агентный кодер, с цензурой",
                "base": "Devstral-Small-2-24B-Instruct-2512 (Mistral), плотная 24B, база от 2025-11",
                "why": "Заточена под правки в нескольких файлах сразу. Q4_K_M — 13.3 ГиБ: "
                       "в 16 ГБ помещается с коротким контекстом, в 24 ГБ — свободно. "
                       "Модель годичной давности, в независимых тестах код пишет "
                       "средне. Если OpenCode получает ошибку «conversation roles must "
                       "alternate» — обновите llama.cpp. Расцензуренных сборок, "
                       "которыми пользуются, нет.",
                "variants": ["unsloth/Devstral-Small-2-24B-Instruct-2512-GGUF"],
            },
        ],
    },
    {
        "family": "8–16 ГБ видеопамяти и 32 ГБ оперативки",
        "tier": "эксперты в оперативке",
        "why": "Самый выгодный класс для обычного игрового ПК. Модели на 35 миллиардов "
               "параметров, у которых на каждый токен работает только три: внимание и кэш "
               "остаются в видеокарте, а эксперты лежат в оперативной памяти "
               "(llama.cpp --n-cpu-moe, приложение подбирает число слоёв само). Это "
               "единственный путь к настоящей агентной работе на карте 8–12 ГБ. Скорость "
               "средняя и зависит от процессора и памяти; оперативки нужно от 32 ГБ.",
        "models": [
            {
                "title": "Qwen3.6-35B-A3B",
                "tier": "рекомендуем",
                "base": "Qwen3.6-35B-A3B (Qwen), MoE 36B / ~3B актив., база от 2026-04",
                "why": "Фактический стандарт для схемы «мало видеопамяти, много "
                       "оперативки»: быстрая, со стабильными вызовами инструментов. На "
                       "длинных многошаговых задачах уступает плотной 27B. Q4_K_M — "
                       "20–21 ГиБ. Из расцензуренных для агента надёжнее huihui-ai: на "
                       "сборку HauhauCS есть жалобы на вызовы инструментов.",
                "variants": ["unsloth/Qwen3.6-35B-A3B-GGUF",
                             "huihui-ai/Huihui-Qwen3.6-35B-A3B-abliterated-MTP-GGUF",
                             "HauhauCS/Qwen3.6-35B-A3B-Uncensored-HauhauCS-Aggressive"],
            },
        ],
    },
    {
        "family": "24 ГБ видеопамяти",
        "tier": "настоящая агентная работа",
        "why": "Плотные модели на 27–30 миллиардов параметров, целиком в одной карте. С "
               "этого класса, по общему мнению, начинается агентная работа без оговорок — "
               "в том числе в Claude Code. На карте 16 ГБ они тоже запустятся, но часть "
               "слоёв уйдёт в оперативку, и скорость упадёт в разы: там лучше взять "
               "модель с экспертами из группы выше.",
        "models": [
            {
                "title": "Qwen3.8-27B",
                "tier": "рекомендуем",
                "base": "Qwen3.8-27B (Qwen), плотная 27.8B, база от 2026-08",
                "why": "Первое место почти во всех свежих руководствах для одной карты на "
                       "24 ГБ. Q4_K_M — 15.4 ГиБ. Особенности: кэш контекста у неё "
                       "крупный, 128k в 24 ГБ не помещается — приложение само уменьшит "
                       "контекст; много рассуждает. Расцензуренные сборки этой базы "
                       "зацикливаются гораздо чаще оригинала — держите обе.",
                "variants": ["unsloth/Qwen3.8-27B-GGUF",
                             "huihui-ai/Huihui-Qwen3.8-27B-abliterated-GGUF",
                             "dealignai/Qwen3.8-27B-UNCENSORED-GGUF"],
            },
            {
                "title": "Muse Glimmer 30B",
                "tier": "для длинного контекста",
                "base": "Muse-Glimmer-30B (Meta), плотная 29.8B, база от 2026-08",
                "why": "Новая база от Meta с очень лёгким кэшем контекста — в ту же "
                       "карту помещается в разы больше текста, чем у Qwen3.8. Хвалят как "
                       "исследователя кода с длинными цепочками вызовов инструментов; "
                       "сам код пишет слабее Qwen. Q4 — 14.8 ГиБ. Расцензуренную сборку "
                       "берём с родным шаблоном чата: в самой скачиваемой (The-freezer) "
                       "в шаблон зашит скрытый системный промпт.",
                "variants": ["unsloth/Muse-Glimmer-30B-GGUF",
                             "bartowski/darkc0de_Muse-Glimmer-30B-heretic-GGUF"],
            },
            {
                "title": "Gemma 4 31B",
                "tier": "плотная от Google",
                "base": "Gemma-4-31B-it (Google), плотная 31.3B, база от 2026-03",
                "why": "Старшая Gemma 4. Q4_K_M — 17.4 ГиБ, в 24 ГБ помещается с "
                       "урезанным контекстом (приложение подгонит само). Расцензуренная "
                       "сборка ARA heretic — с официальным шаблоном чата.",
                "variants": ["unsloth/gemma-4-31B-it-GGUF",
                             "mradermacher/gemma-4-31B-it-ARA-heretic-GGUF"],
            },
        ],
    },
]


# Какой список отдавать UI: ключ приходит из вкладки на странице модели.
# Самый верх обоих списков: расцензуренные сборки Qwen3.8-Flash-Next, которые деплой ставит
# на движок Strata. Все цифры — наши замеры 2026-11-29 на арендованных серверах (5090 и 4090
# со 126 ГБ RAM), одни и те же 7 задач на код со скрытыми тестами и агентная задача.
STRATA_TOP = {
    "family": "⚡ Strata — Flash-Next в 4 раза быстрее",
    "tier": "новый движок",
    "why": "Qwen3.8-Flash-Next (125B, 6B активных) на движке Strata: самые частые эксперты "
           "держатся в видеопамяти, остальные — в оперативке, плюс угадывание токенов (MTP). "
           "На тех же весах и том же сервере это в 4 раза быстрее llama.cpp на генерации и в "
           "10–15 раз — на чтении промпта, а для агента в OpenCode именно промпт решает. "
           "Деплой включает Strata сам; на сервере нужны RAM 64–96 ГБ, любая карта от 12 ГБ "
           "(чем больше, тем быстрее) и драйвер с CUDA 12.9+. В карточке модели движок "
           "можно переключить на llama.cpp.",
    "models": [
        {
            "title": "Qwen3.8-Flash-Next GSQ-RCO abliterated (SC117)",
            "tier": "рекомендуем",
            "base": "Qwen3.8-Flash-Next, MoE 125B/6B актив., база от 2026-08",
            "why": "Лучшее из проверенного: сборка ISTA-DASLab (GSQ-RCO, по их замерам IQ3_S "
                   "держит качество полной модели) с вырезанными отказами. Замер, IQ3_S: RTX 5090 — "
                   "165–204 ток/с, промпт 7000–8800 ток/с; RTX 4090 — 131–162 и 5200–6700. "
                   "Задачи на код 7/7, агентная задача пройдена. Весит 78 ГиБ, эксперты "
                   "занимают 47 ГиБ RAM; квант поменьше — IQ3_XXS, если RAM впритык.",
            "variants": ["SC117/Qwen3.8-Flash-Next-GSQ-RCO-abliterated-GGUF"],
        },
        {
            "title": "Qwen3.8-Flash-Next Uncensored (mradermacher)",
            "tier": "рекомендуем",
            "base": "Qwen3.8-Flash-Next, MoE 125B/6B актив., база от 2026-08",
            "why": "Открытая копия самой залайканной расцензуренной сборки (orcarouter, у "
                   "того репозиторий закрытый) — те же веса, без «Agree and access». Замер, "
                   "IQ4_XS: RTX 5090 — 158–171 ток/с, промпт 4900–8000 ток/с; задачи 7/7, "
                   "агентная пройдена, ответы короткие. Один файл 92 ГиБ, эксперты ~62 ГиБ "
                   "RAM — нужен сервер с ~96 ГБ. Кванты Q2_K и Q3_K_S Strata не берёт — "
                   "они пойдут на llama.cpp.",
            "variants": ["mradermacher/Qwen3.8-Flash-Next-Uncensored-GGUF"],
        },
        {
            "title": "Qwen3.8-Flash-Next abliterated v2 (huihui)",
            "tier": "качество",
            "base": "Qwen3.8-Flash-Next, MoE 125B/6B актив., база от 2026-08",
            "why": "Кванты unsloth с абляцией huihui (эксперты не тронуты). UD-Q4_K_XL — "
                   "крупнее и медленнее: 100–128 ток/с на RTX 5090, промпт ~6900 ток/с, задачи "
                   "7/7, агентная пройдена; эксперты 72 ГиБ, нужно ~96 ГБ RAM. Квант swift-IQ3_S "
                   "быстрее (157–220 ток/с), но на наших задачах писал код с синтаксическими "
                   "ошибками (4/7) — его не берите.",
            "variants": ["huihui-ai/Huihui-Qwen3.8-Flash-Next-abliterated-v2-GGUF"],
        },
    ],
}
TOP_CODING.insert(0, STRATA_TOP)
TOP_UNCENSORED.insert(0, STRATA_TOP)

# «Нишевые модели»: где узкая модель обгоняет фронтир или равна ему за 1/10–1/100 цены.
# Источник — ресерч 2026-12-01 по независимым лидербордам (CREF, TabArena, MTEB, Open ASR,
# Artificial Analysis, WMT26, OmniDocBench, ParseBench, Vals); часть цифр — самоотчёты
# авторов. Модель с полем «run» этим софтом не разворачивается (не чат): в карточке вместо
# кнопки — чем её запускают. Остальные — обычные чат-модели для llama.cpp/vLLM.
_RUN_EMB = ("Не чат-модель: нужен сервер эмбеддингов — vLLM с --task embed (score для "
            "реранкера), Text Embeddings Inference или sentence-transformers.")
_RUN_AUDIO = "Не чат-модель: запускается своим пакетом (ссылка на HF), на одной карте или CPU."
_RUN_PY = "Не чат-модель: Python-пакет из карточки на HF, запускается на одной карте или CPU."
TOP_NICHE = [
    {
        "family": "🌐 Перевод",
        "tier": "паритет, в разы дешевле",
        "why": "WMT26 (оценки людей): дообученные модели на ~9B по среднему рангу выше GPT 5.5, "
               "абсолютный лидер — системы на Gemini; Google Translate сильно отстаёт. Лучшая из "
               "WMT26 (Lumen) на Hugging Face не выложена — здесь Tencent Hy-MT3 той же весовой "
               "категории. Цифры Hy-MT3 — заявки самой Tencent.",
        "models": [
            {"title": "Hy-MT3 7B", "tier": "рекомендуем",
             "base": "Tencent, плотная 7B, 33 языка, 11.2026",
             "why": "Только перевод: «Translate to Russian: …». 4.8 ГиБ весов — одна карта от 12 ГБ "
                    "или домашний ПК. Для потока документов в разы дешевле фронтира. Контекст "
                    "ставим 32k: переводу больше не нужно, а карта выходит вдвое меньше.",
             "ctx": 32768,
             "variants": ["tencent/Hy-MT3-7B-GGUF"]},
            {"title": "Hy-MT3 30B-A3B", "tier": "качество",
             "base": "Tencent, MoE 30B/3B актив.",
             "why": "Крупнее и точнее 7B при той же скорости (активны 3B). 18 ГиБ весов — карта "
                    "от 24 ГБ или эксперты в RAM. Контекст 16k — чтобы хватило такой карты.",
             "ctx": 16384,
             "variants": ["tencent/Hy-MT3-30B-A3B-GGUF"]},
            {"title": "Hy-MT3 1.8B", "tier": "лёгкая",
             "base": "Tencent, плотная 1.8B",
             "why": "1.3 ГиБ — идёт на ноутбуке без видеокарты; качество ниже 7B.",
             "variants": ["tencent/Hy-MT3-1.8B-GGUF"]},
        ],
    },
    {
        "family": "📄 Печатные PDF и сканы → Markdown",
        "tier": "узкие лучше",
        "why": "OmniDocBench v1.6: PaddleOCR-VL-1.6 96.3, GLM-OCR 95.2 против Gemini 3 Pro 92.9 и "
               "GPT-5.2 86.6 (фронтир прошлого поколения) — модели на ~1B, меньше $1 за 1000 "
               "страниц на своей карте. Рукопись, извлечение полей и вопросы по документу "
               "фронтир делает лучше. Ставятся на vLLM, картинки — в запросе (image_url); "
               "на аренде этим софтом пока не проверялись.",
        "models": [
            {"title": "GLM-OCR", "tier": "рекомендуем", "base": "Z.ai, 0.9B, MIT",
             "why": "Самая скачиваемая OCR-модель (2.4 млн за месяц): таблицы, формулы, "
                    "многоколоночная вёрстка. Хватит карты на 12 ГБ.",
             "ctx": 32768,
             "variants": ["zai-org/GLM-OCR"]},
            {"title": "PaddleOCR-VL-1.6", "tier": "рекомендуем", "base": "Baidu, 0.9B, Apache-2.0",
             "why": "Лучше всех открытых на русском в MDPBench (75.1 — выше Claude Sonnet 4.6 и "
                    "GPT-5.2). Самая лёгкая: ~5 ГБ видеопамяти.",
             "variants": ["PaddlePaddle/PaddleOCR-VL-1.6"]},
            {"title": "OCRia-1", "tier": "корпоративные документы", "base": "LlamaIndex, 4B",
             "why": "ParseBench 2: 85.24 против Gemini 4 argon 85.33 — паритет на отчётах с "
                    "таблицами (бенчмарк и модель — оба от LlamaIndex).",
             "variants": ["llamaindex/OCRia-1"]},
        ],
    },
    {
        "family": "💰 Финансовый агент",
        "tier": "почти паритет за 1/100 цены",
        "why": "Vals Finance Agent v2: Ling-3.0-flash-Fin 54.9% против лидера Gemini 4 Argon "
               "65.4% — при цене задачи $0.04 против $4.38; базовая модель без дообучения — 30.3%. "
               "В аналитике, налогах и тональности новостей лидируют общие модели.",
        "models": [
            {"title": "Ling-3.0-flash-Fin", "tier": "рекомендуем",
             "base": "inclusionAI (Ant), MoE 124B/5.1B актив., MIT",
             "why": "72–77 ГиБ весов: одна карта 80–96 ГБ, несколько карт или эксперты в RAM "
                    "(дешевле, медленнее).",
             "variants": ["bartowski/Ling-3.0-flash-Fin-GGUF", "vultr/Ling-3.0-flash-Fin-GGUF"]},
        ],
    },
    {
        "family": "🩺 Медицина (текст и снимки)",
        "tier": "общие лучше — берите для локальности",
        "why": "По тексту лидируют Claude, Gemini и GPT (HealthBench, Vals MedScribe). MedGemma "
               "нужна, когда данные нельзя отдавать наружу: отчёт анализа → JSON (F1 91), снимки. "
               "Не для клиники без дообучения — так пишет сама Google. Репозитории закрытые: "
               "примите условия на странице модели и задайте HF_TOKEN.",
        "models": [
            {"title": "MedGemma 27B (текст)", "tier": "локально", "base": "Google, плотная 27B",
             "why": "50 ГиБ в bf16 — карта от 80 ГБ.",
             "variants": ["google/medgemma-27b-text-it"]},
            {"title": "MedGemma 1.5 4B", "tier": "лёгкая", "base": "Google, 4B, текст + снимки",
             "why": "Рентген, дерматология, гистология; 8 ГиБ — карта от 12 ГБ.",
             "variants": ["google/medgemma-1.5-4b-it"]},
        ],
    },
    {
        "family": "🛡 Кибербезопасность и модерация",
        "tier": "паритет, локально",
        "why": "Foundation-Sec-8B на задачах CTI — на уровне GPT-5-nano; Qwen3Guard — лучший "
               "открытый фильтр по F1 (0.756), но качество модерации сильно скачет от бенчмарка. "
               "Ценность — в локальности и цене на большом потоке.",
        "models": [
            {"title": "Foundation-Sec-8B Instruct", "tier": "рекомендуем",
             "base": "Cisco, Llama 3.1 8B, Apache-2.0",
             "why": "Разбор угроз, CVE, логов SOC. Карта от 24 ГБ (bf16, контекст 32k).",
             "ctx": 32768,
             "variants": ["fdtn-ai/Foundation-Sec-8B-Instruct"]},
            {"title": "Qwen3Guard-Gen-8B", "tier": "модерация", "base": "Qwen, 8B, Apache-2.0",
             "why": "Классифицирует запрос и ответ: безопасно / спорно / опасно, с категорией.",
             "variants": ["Qwen/Qwen3Guard-Gen-8B"]},
        ],
    },
    {
        "family": "∑ Формальная математика (Lean)",
        "tier": "единственная живая узкая",
        "why": "Неформальную математику узкие модели проиграли общим. В Lean жива одна: "
               "Leanstral 1.5 — 588 из 672 задач PutnamBench и 100% miniF2F. Общие модели в "
               "агентной обвязке закрыли PutnamBench целиком, но дороже.",
        "models": [
            {"title": "Leanstral 1.5", "tier": "рекомендуем",
             "base": "Mistral, MoE 119B/6B актив., Apache-2.0",
             "why": "67 ГиБ — карта от 96 ГБ.",
             "variants": ["GZGavinZhao/Leanstral-1.5-119B-A6B-GGUF"]},
        ],
    },
    {
        "family": "🔎 Поиск по своим документам (эмбеддинги и реранкеры)",
        "tier": "узкие лучше",
        "why": "MTEB: открытые модели на 0.3–0.6B ищут лучше OpenAI text-embedding-3-large "
               "(62–71 против 59.3); реранкеры не хуже LLM при задержке в 5–20 раз ниже. Для "
               "юристов и любой базы документов: фронтир + свой поиск — лучше узкой «юр-LLM».",
        "models": [
            {"title": "Qwen3-Embedding-0.6B", "tier": "эмбеддинги", "base": "Qwen, 0.6B, Apache-2.0",
             "why": "Многоязычный поиск, 5.7 млн скачиваний за месяц.",
             "variants": ["Qwen/Qwen3-Embedding-0.6B"], "run": _RUN_EMB},
            {"title": "harrier-oss-v1-0.6b", "tier": "эмбеддинги", "base": "Microsoft, 0.6B, MIT",
             "why": "MTEB Multilingual 69.0 — выше gemini-embedding-001 (68.4).",
             "variants": ["microsoft/harrier-oss-v1-0.6b"], "run": _RUN_EMB},
            {"title": "FRIDA и Giga-Embeddings (русский)", "tier": "русский",
             "base": "ai-forever / ai-sage, MIT",
             "why": "MTEB rus: Giga-Embeddings 75.0, FRIDA 71.0 — лучше многоязычных на русском.",
             "variants": ["ai-forever/FRIDA", "ai-sage/Giga-Embeddings-instruct"], "run": _RUN_EMB},
            {"title": "bge-m3", "tier": "проверенная", "base": "BAAI, 0.6B, MIT",
             "why": "Стандарт RAG: 37.6 млн скачиваний за месяц, плотный + разреженный поиск.",
             "variants": ["BAAI/bge-m3"], "run": _RUN_EMB},
            {"title": "Реранкеры: zerank-2, Qwen3-Reranker-4B, bge-reranker-v2-m3", "tier": "реранкеры",
             "base": "Apache-2.0",
             "why": "Переставляют найденное по смыслу: zerank-2 — ELO 1638 при 265 мс (Cohere 4 Pro — "
                    "1629 при 614 мс).",
             "variants": ["zeroentropy/zerank-2-reranker", "Qwen/Qwen3-Reranker-4B",
                          "BAAI/bge-reranker-v2-m3"], "run": _RUN_EMB},
        ],
    },
    {
        "family": "🎙 Речь: распознавание, синтез, кто говорит",
        "tier": "узкие лучше",
        "why": "Open ASR Leaderboard: Qwen3-ASR-1.7B — 6.15% ошибок против 6.80% у "
               "gpt-transcribe. На русском GigaAM примерно втрое точнее Whisper (таблицы Сбера). "
               "Синтез: Kokoro в 23 раза дешевле OpenAI TTS-1. Разделение говорящих и длинное "
               "аудио фронтир не тянет. Голосовые агенты (речь-в-речь) — наоборот, у общих.",
        "models": [
            {"title": "Qwen3-ASR-1.7B", "tier": "распознавание", "base": "Qwen, Apache-2.0",
             "why": "Лучшая открытая по Open ASR Leaderboard, 52 языка.",
             "variants": ["Qwen/Qwen3-ASR-1.7B"], "run": _RUN_AUDIO},
            {"title": "GigaAM и T-one (русский)", "tier": "русский", "base": "Сбер (MIT) / Т-Банк (Apache-2.0)",
             "why": "GigaAM: 6% ошибок на 9 русских наборах против 16% у Whisper large-v3; T-one — "
                    "колл-центры, 71M.",
             "variants": ["ai-sage/GigaAM-v3", "t-tech/T-one"], "run": _RUN_AUDIO},
            {"title": "Parakeet TDT 0.6B v3", "tier": "скорость", "base": "NVIDIA, CC-BY-4.0",
             "why": "Транскрибирует в тысячи раз быстрее реального времени, 25 языков.",
             "variants": ["nvidia/parakeet-tdt-0.6b-v3"], "run": _RUN_AUDIO},
            {"title": "Синтез: Kokoro, Chatterbox", "tier": "синтез", "base": "Apache-2.0 / MIT",
             "why": "Коммерчески свободные. Kokoro — 82M, 13.9 млн скачиваний; Chatterbox — клонирование голоса.",
             "variants": ["hexgrad/Kokoro-82M", "ResembleAI/chatterbox"], "run": _RUN_AUDIO},
            {"title": "pyannote community-1", "tier": "кто говорит",
             "base": "pyannote, диаризация",
             "why": "Делит запись по говорящим; 4.8 млн скачиваний за месяц.",
             "variants": ["pyannote/speaker-diarization-community-1"], "run": _RUN_AUDIO},
        ],
    },
    {
        "family": "📈 Прогноз временных рядов",
        "tier": "узкие лучше",
        "why": "CREF (живой лидерборд AWS, без утечек): даже худшая из моделей временных рядов "
               "(0.418) точнее лучшей связки с LLM (0.390); Chronos-2 — 0.530 против 0.368 у "
               "Claude Opus 4.6. Продажи, нагрузка, спрос — без обучения на своих данных.",
        "models": [
            {"title": "Chronos-2", "tier": "рекомендуем", "base": "Amazon, Apache-2.0",
             "why": "11 млн скачиваний за месяц, учитывает внешние признаки.",
             "variants": ["amazon/chronos-2"], "run": _RUN_PY},
            {"title": "TimesFM 2.5, Toto, TiRex", "tier": "альтернативы", "base": "Google / Datadog / NX-AI",
             "why": "На CREF 0.514–0.526 — рядом с Chronos-2.",
             "variants": ["google/timesfm-2.5-200m-pytorch", "Datadog/Toto-Open-Base-1.0", "NX-AI/TiRex"],
             "run": _RUN_PY},
        ],
    },
    {
        "family": "🧮 Табличные данные: скоринг, классификация",
        "tier": "узкие лучше",
        "why": "TabArena: табличные модели без настройки (Elo 1800–2070) обходят настроенный "
               "ансамбль CatBoost (1424) и обучаются ~в 1500 раз быстрее. LLM тут не участвуют.",
        "models": [
            {"title": "TabPFN-3.5", "tier": "точность", "base": "Prior Labs — некоммерческая лицензия",
             "why": "Elo 1903. Для бизнеса нужна платная лицензия.",
             "variants": ["Prior-Labs/tabpfn_3_5"], "run": _RUN_PY},
            {"title": "Mitra", "tier": "для бизнеса", "base": "Amazon, Apache-2.0",
             "why": "Коммерчески свободная, ставится через AutoGluon.",
             "variants": ["autogluon/mitra-classifier"], "run": _RUN_PY},
        ],
    },
    {
        "family": "👁 Компьютерное зрение",
        "tier": "узкие лучше в разы",
        "why": "SAM 3 выделяет объекты по описанию: 54.1 против 13.0 у Gemini 2.5. Глубина по фото: "
               "Depth Anything 3 — 0.88 против <0.4 у GPT-5. Детекторы с разметкой: ~60 AP за "
               "2–10 мс против 22–26 у Gemini 3 Pro.",
        "models": [
            {"title": "SAM 3", "tier": "сегментация", "base": "Meta",
             "why": "1.65 млн скачиваний за месяц; 3.1 — ~в 7 раз быстрее.",
             "variants": ["facebook/sam3"], "run": _RUN_PY},
            {"title": "Depth Anything 3", "tier": "глубина", "base": "некоммерческая лицензия (Large)",
             "why": "Карта глубины и 3D-геометрия по одному фото.",
             "variants": ["depth-anything/DA3-LARGE"], "run": _RUN_PY},
            {"title": "RF-DETR", "tier": "детекция", "base": "Roboflow, Apache-2.0",
             "why": "Дообучается на своей разметке; YOLO — под AGPL.",
             "variants": ["Roboflow/rf-detr-large"], "run": _RUN_PY},
        ],
    },
    {
        "family": "🎬 Видео и 3D",
        "tier": "узкие лучше",
        "why": "Artificial Analysis: открытая MiniMax H3 — 1165 Elo против 965 у Veo 3.1 и "
               "дешевле. Меши 3D общие модели не делают вовсе.",
        "models": [
            {"title": "MiniMax H3", "tier": "видео", "base": "MiniMax, открытые веса",
             "why": "Текст/картинка → видео; запускается через ComfyUI или diffusers.",
             "variants": ["MiniMaxAI/MiniMax-H3"], "run": _RUN_PY},
            {"title": "TRELLIS.2", "tier": "3D", "base": "Microsoft, 4B",
             "why": "Картинка → 3D-модель; 2.4 млн скачиваний за месяц.",
             "variants": ["microsoft/TRELLIS.2-4B"], "run": _RUN_PY},
        ],
    },
    {
        "family": "🔒 Персональные данные и классификаторы",
        "tier": "узкие лучше",
        "why": "Дообученный ModernBERT точнее GPT-5 без примеров (0.85 против 0.80) и в 20–90 раз "
               "быстрее. OpenAI сама выпустила узкий фильтр персональных данных.",
        "models": [
            {"title": "openai/privacy-filter", "tier": "PII", "base": "OpenAI, Apache-2.0",
             "why": "Находит и вычищает персональные данные, 50M активных параметров.",
             "variants": ["openai/privacy-filter"], "run": _RUN_PY},
            {"title": "GLiNER2", "tier": "извлечение", "base": "Fastino, Apache-2.0",
             "why": "Сущности и поля по списку меток без обучения.",
             "variants": ["fastino/gliner2-base-v1"], "run": _RUN_PY},
            {"title": "ModernBERT", "tier": "свой классификатор", "base": "Answer.AI, Apache-2.0",
             "why": "База для дообучения на своей разметке: спам, фишинг, тематики.",
             "variants": ["answerdotai/ModernBERT-base"], "run": _RUN_PY},
        ],
    },
    {
        "family": "🧬 Наука",
        "tier": "только узкие",
        "why": "Структуры белков, ML-потенциалы материалов, погода — LLM этих задач не решают. "
               "ИИ-прогнозы погоды в работе у NOAA и ECMWF. AlphaFold 3 и модели погоды на Hugging "
               "Face не выложены; Boltz-2 (MIT) ставится из GitHub.",
        "models": [
            {"title": "ESM-2 650M", "tier": "белки", "base": "Meta, MIT",
             "why": "Эмбеддинги и свойства белков по последовательности; 2.3 млн скачиваний за месяц.",
             "variants": ["biohub/esm2_t33_650M_UR50D"], "run": _RUN_PY},
        ],
    },
]

TOP_LISTS = {"top": TOP_CODING, "uncensored": TOP_UNCENSORED, "eco": TOP_ECONOMY, "niche": TOP_NICHE}
DEFAULT_TOP = "uncensored"


# Карточки подборок: в списке десятки репозиториев, и каждое переключение вкладки спрашивало
# их заново. Без токена Hugging Face даёт 500 запросов за 5 минут — на пятом-десятом
# переключении подборка пустела. Счётчики за десять минут не устаревают.
_CARD_MEMO = {}
CARD_TTL = 600


def _meta_card(repo_id, token=None):
    """Живая карточка одного репозитория — тот же формат, что у поиска."""
    key = (repo_id, token or "")
    hit = _CARD_MEMO.get(key)
    if hit and time.time() - hit[0] < CARD_TTL:
        return dict(hit[1])
    try:
        card = _fetch_card(repo_id, token)
    except RuntimeError:
        if hit:
            return dict(hit[1])        # HF не ответил — лучше карточка постарше, чем дыра в списке
        raise
    _CARD_MEMO[key] = (time.time(), card)
    return dict(card)


def _fetch_card(repo_id, token=None):
    q = urllib.parse.urlencode([
        ("expand[]", "lastModified"), ("expand[]", "downloads"),
        ("expand[]", "downloadsAllTime"), ("expand[]", "trendingScore"),
        ("expand[]", "createdAt"), ("expand[]", "likes"),
        ("expand[]", "tags"), ("expand[]", "gated"),
        # у GGUF Hugging Face сам читает контекст из файла — без отдельного запроса
        ("expand[]", "gguf"),
    ])
    item = _get(f"models/{urllib.parse.quote(repo_id)}?{q}", token)
    card = _card(item)
    card["ctx_max"] = int((item.get("gguf") or {}).get("context_length") or 0) or None
    if not card["ctx_max"] and card["format"] != "gguf":
        card["ctx_max"] = _ctx_from_config(repo_id, token)
    return card


_CTX_MEMO = {}


def _ctx_from_config(repo_id, token=None):
    """Нативный контекст safetensors-модели из её config.json. Он не меняется — запоминаем."""
    if repo_id not in _CTX_MEMO:
        try:
            cfg = _raw_config(repo_id, token)
        except RuntimeError:
            cfg = None          # контекст в карточке — справка: без него модель всё равно нужна
        if not cfg:
            return None         # сбой сети не запоминаем — спросим в следующий раз
        _CTX_MEMO[repo_id] = model_max_ctx(cfg)
    return _CTX_MEMO[repo_id]


def top_coding(fmt=None, token=None, limit=None, kind=DEFAULT_TOP):
    """
    Отобранный топ uncensored-моделей для кодинга с актуальными счётчиками HF.
    Карточка = семейство (Qwen, GLM, DeepSeek…), внутри — его модели, у каждой
    варианты весов (safetensors и/или GGUF).
    fmt — тот же фильтр по формату, что и в поиске: отсекает варианты; модели и
    семейства, у которых не осталось ни одного, выпадают целиком.
    """
    families = TOP_LISTS.get(kind) or TOP_LISTS[DEFAULT_TOP]
    repos = {r for fam in families for m in fam["models"] for r in m["variants"]}
    cards, err = {}, ""
    with concurrent.futures.ThreadPoolExecutor(max_workers=12) as pool:
        futures = {pool.submit(_meta_card, r, token): r for r in repos}
        for fut in concurrent.futures.as_completed(futures):
            try:
                cards[futures[fut]] = fut.result()
            except RuntimeError as e:
                err = str(e)  # репозиторий удалён/переименован/gated — пропускаем
    if repos and not cards:
        if "429" in err:
            raise RuntimeError("Hugging Face ограничил частоту запросов. Подождите пару минут; "
                               "с HF_TOKEN (вкладка «Настройки») лимит вдвое выше")
        raise RuntimeError("Hugging Face не отвечает — подборку не прочитать. Повторите через минуту")

    out = []
    for fam in families:
        models = []
        for entry in fam["models"]:
            variants = [cards[r] for r in entry["variants"] if r in cards]
            if fmt:
                variants = [v for v in variants if v["format"] == fmt]
            if not variants:
                continue
            # счётчики показываем по самому популярному варианту — он же идёт первым
            variants.sort(key=lambda v: v["downloads_all"], reverse=True)
            head = variants[0]
            models.append({
                "title": entry["title"], "tier": entry["tier"], "why": entry["why"],
                "base": entry.get("base", ""), "variants": variants,
                # не чат-модель: этим софтом не разворачивается, в UI — чем её запускать
                "run": entry.get("run"),
                # контекст, с которым её стоит ставить, если весь ей не нужен (перевод, OCR)
                "ctx": entry.get("ctx"),
                "repo_id": head["repo_id"], "url": head["url"],
                "downloads": head["downloads"], "downloads_all": head["downloads_all"],
                "likes": max(v["likes"] for v in variants),
                "updated": max(v["updated"] for v in variants),
                "params_b": next((v["params_b"] for v in variants if v["params_b"]), None),
                "trending": head["trending"], "format": head["format"],
                "bpw": head["bpw"], "gated": any(v["gated"] for v in variants),
                # нативный контекст: у вариантов одной модели он один, берём известный
                "ctx_max": max((v.get("ctx_max") or 0 for v in variants), default=0) or None,
            })
        if not models:
            continue
        out.append({"family": fam["family"], "tier": fam["tier"], "why": fam["why"],
                    "rank": len(out) + 1, "models": models})
        if limit and len(out) >= limit:
            break
    return {"families": out, "period": "top", "metric": "curated",
            "exact": True, "relaxed": False, "fresh_days": None}


# ---------- разбор формата ----------
def detect_format(repo_id, tags=(), files=()):
    """
    Формат весов. Если список файлов известен — верим ему, а не тегам: HF вешает тег
    «GGUF» и на репозитории, где лежат только safetensors (например, когда автор
    выложил GGUF отдельно). Без такой проверки модель уезжала бы на llama.cpp,
    который потом не нашёл бы ни одного .gguf.
    """
    blob = " ".join([repo_id.lower(), " ".join(t.lower() for t in tags)])
    names = [f.lower() for f in files]
    if any(n.endswith(".gguf") for n in names):
        return "gguf"
    if not names and "gguf" in blob:  # дерево файлов недоступно — остаётся верить тегу
        return "gguf"
    if "exl3" in blob or "exllamav3" in blob:
        return "exl3"
    if "exl2" in blob or "exllamav2" in blob:
        return "exl2"
    return "safetensors"


def engine_for(fmt):
    return {"exl3": ENGINE_TABBY, "exl2": ENGINE_TABBY,
            "gguf": ENGINE_LLAMACPP}.get(fmt, ENGINE_VLLM)


def detect_bpw(repo_id):
    m = re.search(r"(\d+(?:[._]\d+)?)\s*bpw", repo_id, re.I)
    if m:
        return float(m.group(1).replace("_", "."))
    m = re.search(r"\b(?:Q|IQ)(\d)(?:_[KSML0-9]+)?\b", repo_id, re.I)
    return float(m.group(1)) + 0.5 if m else None


def detect_params(repo_id):
    m = re.search(r"\b(\d+(?:\.\d+)?)\s*[bB]\b", repo_id.replace("-", " ").replace("_", " "))
    return float(m.group(1)) if m else None


# Какие парсеры включать в vLLM: (регулярка по имени репозитория, парсер вызовов
# инструментов, парсер рассуждений или None). Срабатывает первая подходящая строка —
# порядок важен. Форматы у семейств разные: с чужим парсером вызов инструмента уходит
# сырым текстом в content, и OpenCode его не видит. Без парсера рассуждений <think>…
# попадает прямо в ответ, а вызовы vLLM ищет только в content. hermes — запасной вариант.
#
# Сверено с chat_template.jinja моделей и рецептами vLLM (recipes.vllm.ai), ноябрь 2026:
# * Qwen3.5 / 3.6 / 3.8 вызывают инструменты тем же XML-форматом, что Qwen3-Coder
#   (<function=…><parameter=…>), и рассуждают — им qwen3_coder + qwen3. Дотюны наследуют
#   шаблон базы: «Qwen3.8-27B-…-CODER-MAX» — та же Qwen3.8, тот же XML.
# * Qwen3-Coder не рассуждает: парсер qwen3 ему вредит — он стартует «в рассуждении»
#   и без </think> уносит весь текстовый ответ в поле reasoning.
# * Старые Qwen3 (8B/32B/30B-A3B) — hermes-JSON + qwen3; Instruct-2507 — без рассуждений.
# * Kimi-K2-Instruct, Devstral, Mistral-Small-3.2 — без парсера рассуждений по той же причине.
# * gpt-oss парсер рассуждений vLLM ставит сам (openai_gptoss) — передавать не нужно.
_PARSERS = [
    (r"qwen3[-_.]?coder", "qwen3_coder", None),
    # «qwen3.8-27b», «qwen3_5», «qwen35» — но не «qwen3-8b» (старая гибридная Qwen3 на 8B)
    (r"qwen3[._]?[5-9](?![\db])", "qwen3_coder", "qwen3"),
    (r"qwq", "hermes", "deepseek_r1"),
    (r"qwen3.*(instruct[-_.]?2507|next.*instruct|vl.*instruct)", "hermes", None),
    (r"qwen3", "hermes", "qwen3"),
    (r"deepseek[-_.]?v4[-_.]?1", "deepseek_v41", "deepseek_v41"),
    (r"deepseek[-_.]?v4", "deepseek_v4", "deepseek_v4"),
    (r"deepseek[-_.]?v3[-_.]?2", "deepseek_v32", "deepseek_v3"),
    (r"deepseek[-_.]?v3[-_.]?1", "deepseek_v31", "deepseek_v3"),
    (r"deepseek[-_.]?r1", "deepseek_v3", "deepseek_r1"),
    (r"deepseek[-_.]?v3", "deepseek_v3", None),
    (r"glm[-_.]?(4[-_.]?[78]|5)", "glm47", "glm47"),
    (r"glm[-_.]?4[-_.]?[56]", "glm45", "glm45"),
    (r"kimi[-_.]?k3", "kimi_k3", "kimi_k3"),
    (r"kimi[-_.]?k2.*instruct", "kimi_k2", None),
    (r"kimi[-_.]?k2", "kimi_k2", "kimi_k2"),
    (r"gpt[-_.]?oss", "openai", None),
    (r"gemma[-_.]?4", "gemma4", "gemma4"),
    (r"magistral|mistral[-_.]?small[-_.]?4|mistral[-_.]?medium[-_.]?3[-_.]?5|ministral.*reasoning",
     "mistral", "mistral"),
    (r"devstral|ministral|mistral|codestral", "mistral", None),
    # раньше правила llama: Hermes-3-Llama-3.1 говорит форматом hermes, а не llama3_json
    (r"hermes", "hermes", None),
    (r"llama[-_.]?[34]", "llama3_json", None),
]
DEFAULT_TOOL_PARSER = "hermes"


def parsers_for(repo_id):
    """(парсер вызовов инструментов, парсер рассуждений или None) для vLLM."""
    low = (repo_id or "").lower()
    for pat, tool, reasoning in _PARSERS:
        if re.search(pat, low):
            return tool, reasoning
    return DEFAULT_TOOL_PARSER, None


def tool_parser_for(repo_id):
    return parsers_for(repo_id)[0]


def reasoning_parser_for(repo_id):
    return parsers_for(repo_id)[1]


def weight_precision(repo_id):
    """
    В каком низкоразрядном формате лежат веса — нужно, чтобы понять, потянет ли карта.
    Отличается от detect_quant_arg: там значение для флага vLLM, здесь — для проверки железа.
    """
    low = (repo_id or "").lower()
    for key in ("nvfp4", "mxfp4", "mxfp8", "fp8", "awq", "gptq"):
        if key in low:
            return key
    return None


def detect_quant_arg(cfg):
    """
    Значение для --quantization у vLLM. Берём строго из config.json: quant_method — это
    ровно то имя, которое понимает vLLM. По названию репозитория определять нельзя:
    у MXFP8-сборок в имени есть «fp8», а в конфиге лежит формат другого рантайма, и vLLM
    отказывается стартовать с «Quantization method specified in the model config (None)
    does not match the quantization method specified in the `quantization` argument».
    Нет quant_method — не передаём флаг вовсе, vLLM определит формат сам.
    """
    method = ((cfg or {}).get("quantization_config") or {}).get("quant_method")
    return str(method).lower() if method else None


# ---------- детальная информация и оценка железа ----------
def _tree(repo_id, token=None):
    try:
        return _get(f"models/{urllib.parse.quote(repo_id)}/tree/main?recursive=true", token)
    except RuntimeError:
        return []


def _weight_bytes(entries):
    exts = (".safetensors", ".gguf", ".bin", ".pt")
    total = 0
    for e in entries:
        if e.get("type") != "file":
            continue
        path = str(e.get("path") or "")
        if not path.lower().endswith(exts):
            continue
        size = (e.get("lfs") or {}).get("size") or e.get("size") or 0
        total += int(size)
    return total


def _loaded_bytes(entries):
    """
    Сколько весов движок загрузит в видеопамять. Официальные репозитории кладут рядом те же
    веса ещё раз — original/, metal/, consolidated*.safetensors, — и сумма всех файлов
    завышала память вдвое-втрое: gpt-oss-20b выходила 38 ГиБ вместо 13. Загружаются файлы из
    корня; если там ничего нет — считаем всё, как лежит.
    """
    main = [e for e in entries if re.fullmatch(r"(?!consolidated|adapter)[^/]+\.safetensors",
                                               str(e.get("path") or ""), re.I)]
    return _weight_bytes(main) or _weight_bytes(entries)


def _raw_config(repo_id, token=None):
    """
    config.json репозитория. HF в `models/<id>` отдаёт его урезанным — без числа слоёв
    и голов, а они нужны для KV-кэша, поэтому тянем файл напрямую.
    {} — файла нет или к нему нет доступа. Сбой связи — RuntimeError: по пустому конфигу
    карточка получалась с контекстом 32k вместо 262k и запоминалась на полчаса.
    """
    url = f"https://huggingface.co/{repo_id}/resolve/main/config.json"
    headers = {"User-Agent": "UncensoredAI/1.0"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    for attempt in range(3):
        try:
            with hf_open(urllib.request.Request(url, headers=headers), timeout=20) as r:
                raw = r.read()
            break
        except urllib.error.HTTPError as e:
            if e.code != 429 and e.code < 500:
                return {}
            err = f"HTTP {e.code}"
        except (OSError, http.client.HTTPException) as e:
            err = str(e)
        if attempt == 2:
            raise RuntimeError(f"Hugging Face не отдал config.json {repo_id} ({err}) — повторите через минуту")
        time.sleep(1.5 * (attempt + 1))
    try:
        cfg = json.loads(raw.decode())
    except ValueError:
        return {}
    if not isinstance(cfg, dict):
        return {}
    # у свежих мультимодальных архитектур параметры текстовой части лежат отдельно
    if not cfg.get("num_hidden_layers") and isinstance(cfg.get("text_config"), dict):
        merged = dict(cfg)
        merged.update(cfg["text_config"])
        return merged
    return cfg


def _base_repo(meta):
    """Исходная модель, из которой собран квант — у GGUF-репозиториев конфига своего нет."""
    base = (meta.get("cardData") or {}).get("base_model")
    if isinstance(base, list):
        base = base[0] if base else None
    # автор мог написать там что угодно («моя модель / v2») — такое в адрес не подставляем
    return base if isinstance(base, str) and _REPO_RE.fullmatch(base) else None


# Байт на элемент KV-кэша. llama.cpp мы запускаем с q8_0-кэшем, TabbyAPI — с Q8;
# vLLM оставляем в fp16, там квантование кэша упирается в поддержку конкретных карт.
KV_BYTES = {ENGINE_LLAMACPP: 1, ENGINE_VLLM: 2, ENGINE_TABBY: 1}


def kv_cache_gib(cfg, ctx, engine):
    """
    Размер KV-кэша под заданный контекст. Наивная формула «слои × головы × head_dim»
    годится только для классического внимания; современные архитектуры ломают её сразу
    в двух местах, и без этих поправок оценка завышается в разы:

    * MLA (kv_lora_rank) — в кэш едет сжатое латентное представление, а не полные K и V;
    * гибридные модели — часть слоёв линейные, у них состояние постоянное и от ctx не растёт.

    None — конфиг не дал нужных полей, выше берётся грубая оценка.
    """
    layers = cfg.get("num_hidden_layers") or cfg.get("n_layer")
    if not layers:
        return None
    types = cfg.get("layer_types")
    if isinstance(types, list) and types:
        # у линейных слоёв и Mamba состояние постоянное, с контекстом оно не растёт
        attn_layers = sum(1 for t in types if not re.search("linear|mamba", str(t), re.I))
    else:
        attn_layers = layers
    nbytes = KV_BYTES.get(engine, 2)

    lora = cfg.get("kv_lora_rank")
    if lora:
        per_token = int(lora) + int(cfg.get("qk_rope_head_dim") or 0)
    else:
        heads = cfg.get("num_attention_heads") or cfg.get("n_head")
        kv_heads = cfg.get("num_key_value_heads") or heads
        hidden = cfg.get("hidden_size") or cfg.get("n_embd")
        head_dim = cfg.get("head_dim") or (int(hidden / heads) if hidden and heads else None)
        if not (kv_heads and head_dim):
            return None
        per_token = 2 * int(kv_heads) * int(head_dim)   # K и V

    # Скользящее окно (Gemma 3/4 и родственные): большинство слоёв видит только последние
    # sliding_window токенов, и llama.cpp держит для них кэш размером с окно, а не с весь
    # контекст. Полный кэш нужен лишь слоям full_attention — у Gemma 4 это 8 из 48, причём
    # со своим, меньшим числом голов. Без поправки Gemma 4 12B получала 24 ГиБ кэша на
    # 128k вместо примерно одного — и помечалась как «не влезает» на карте, для которой
    # её советуют первой. vLLM размещает кэш иначе, поэтому поправка только для llama.cpp.
    window = cfg.get("sliding_window")
    if (engine == ENGINE_LLAMACPP and not lora and window and isinstance(types, list)
            and any("sliding" in str(t).lower() for t in types)):
        sliding = sum(1 for t in types if "sliding" in str(t).lower())
        full = attn_layers - sliding
        g_heads = cfg.get("num_global_key_value_heads") or kv_heads
        g_dim = cfg.get("global_head_dim") or head_dim
        full_token = 2 * int(g_heads) * int(g_dim)
        total = full * full_token * ctx + sliding * per_token * min(ctx, int(window))
        return round(total * nbytes / GIB, 1)
    return round(attn_layers * per_token * ctx * nbytes / GIB, 1)


def token_read_gib(weights_gib, moe=None, cpu_moe=False):
    """
    Сколько ГиБ весов читается на каждый сгенерированный токен: (с карт, из RAM).
    Плотная модель читает все веса. MoE — общую часть и только активных экспертов:
    у Qwen3.8-Flash-Next это ~3 ГиБ из 104. При выгрузке экспертов в оперативку их
    часть читается уже из RAM — и скорость определяет она.
    """
    w = float(weights_gib or 0)
    if not moe or not moe.get("experts") or not moe.get("active"):
        return w, 0.0
    share = float(moe.get("expert_share") or 0)
    experts = w * share * float(moe["active"]) / float(moe["experts"])
    shared = w * max(1 - share - host_share(moe), 0.0)
    return (round(shared, 3), round(experts, 3)) if cpu_moe else (round(shared + experts, 3), 0.0)


# Контекст в режиме «эксперты в RAM». Сам llama.cpp (--fit) урезал его до нижней границы
# подбора, чтобы оставить на карте побольше экспертов, — и OpenCode получал 32k, на которых
# работать нельзя. Замер (Qwen3.6-35B Q8, RTX 3090): 32k — 59 ток/с, 131k — 67, 262k — 53;
# скорость почти не зависит от контекста, а длинный контекст агенту нужен.
MOE_CTX = 131072


def moe_fit(info, weights_gib, ctx):
    """Что делит карту при выгрузке экспертов: {dense, experts, extra} в ГиБ, или None."""
    moe = info.get("moe") or {}
    if not moe.get("experts") or not moe.get("active") or not info.get("ctx"):
        return None
    share = float(moe.get("expert_share") or 0)
    vocab = int(info.get("vocab") or 0)
    logits = vocab * UBATCH * 4 / GIB if vocab else FALLBACK_LOGITS_GIB
    return {"dense": weights_gib * max(1 - share - host_share(moe), 0.0), "experts": weights_gib * share,
            "extra": (info.get("kv_gib") or 0) * ctx / info["ctx"] + logits}


def experts_on_gpu(fit, vram_gb, gpus=1):
    """
    Какая доля экспертов останется на картах, 0..1. llama.cpp (--fit) уводит в RAM только
    то, что не влезло: на RTX 3090 из 30 ГиБ экспертов Qwen3.6-35B Q8 на карте осталась
    половина, и скорость была 65 ток/с, а не 16, как при «все эксперты в RAM».
    """
    if not fit or not fit["experts"]:
        return 0.0
    gpus = max(int(gpus or 1), 1)
    room = (vram_gb * 0.995 - gpus * (FIT_TARGET_GIB + LLAMA_GPU_BASE_GIB)
            - (gpus - 1) * LLAMA_EXTRA_GPU_GIB - fit["dense"] - fit["extra"] * KV_REAL_MULT)
    return max(0.0, min(1.0, room / fit["experts"]))


def default_ctx(cfg, ctx_max, engine):
    """Контекст по умолчанию: нативный, если KV-кэш укладывается в KV_BUDGET_GIB (см. выше)."""
    if not ctx_max:
        return DEFAULT_CTX
    floor = min(ctx_max, CTX_CAP)
    ctx = ctx_max
    while ctx > floor:
        kv = kv_cache_gib(cfg, ctx, engine)
        if kv is None:          # устройство внимания неизвестно — по-старому, с потолком
            return floor
        if kv <= KV_BUDGET_GIB:
            break
        ctx //= 2
    return max(ctx, floor)


def model_max_ctx(cfg):
    """
    Нативный контекст модели — из её конфига.

    Раньше тут был отдельный запрос к HF API за полем
    `config.tokenizer_config.max_position_embeddings`, и он ВСЕГДА возвращал None:
    в блоке `config` Hugging Face отдаёт только `architectures`, `model_type`,
    `chat_template_jinja` и `tokenizer_config` с именами спецтокенов. Ни
    `max_position_embeddings`, ни `model_max_length` там нет ни у одного репозитория.
    Из-за этого каждый деплой молча уезжал на DEFAULT_CTX: llama.cpp получал
    `-c 32768` при нативных 262144 у Qwen3.8, и контекст приходилось поднимать руками.

    Конфиг сюда приходит уже разобранный (_raw_config разворачивает text_config,
    _config_with_base достаёт его у предка по base_model) — у GGUF-сборок своего нет.
    """
    for key in ("max_position_embeddings", "model_max_length", "n_positions"):
        val = cfg.get(key)
        if val:
            return int(val)
    return None


# Шард вида «-00001-of-00005.gguf» — часть одного кванта, а не отдельный файл.
_SHARD_RE = re.compile(r"-0*\d+-of-0*\d+\.gguf$", re.I)
# Служебные файлы в GGUF-репозиториях: проектор для картинок, матрицы важности,
# LoRA и «патчи» к чужим квантам — самостоятельной моделью ничего из этого не является.
# Отдельно: `mtp-` ИМЕННО В НАЧАЛЕ имени — это голова для спекулятивного декодирования,
# а не модель. В середине названия «-MTP-» встречается у полноценных сборок (DavidAU),
# поэтому блокировать подстроку целиком нельзя. Туда же вектор направления отказа:
# это несколько мегабайт служебных данных, которые проходили как «рабочий квант».
#
# Слово «draft» в имени — всегда черновая модель для спекулятивного декодирования, где
# бы оно ни стояло. Арифметика из _drop_drafts такие файлы не ловит: она считает число
# параметров как размер/bpw, а у «Qwen3.8-Flash-Next-Uncensored-MTP-draft.gguf» нет
# обозначения кванта вовсе, поэтому bpw=None и запись не попадает в сравнение. В итоге
# 3.9 ГиБ предлагались как рабочий квант рядом со 175-гигабайтным Q8_0: выбрав такой,
# пользователь поднял бы черновую модель вместо настоящей — без единой ошибки, просто
# с бессмысленными ответами.
#
# В репозиториях 2026 года прибавилось ещё несколько видов не-моделей с расширением .gguf:
# патчи поверх чужих квантов («…-patch-all-3.gguf», целая папка patch-*), головы для
# ускоренного декодирования (FastMTP, dflash) и тернарные упаковки PTQ1_0 / PQ2_0,
# которым нужен отдельный форк llama.cpp. На живой проверке подборки патч в 0.6 ГиБ
# выбирался как «лучший квант для этого ПК» у модели на 27B.
#
# Сами тернарные модели (Ternary-Bonsai) при этом не служебные: их упаковка Q2_0 — обычный
# тип llama.cpp и запускается штатной сборкой. Поэтому отсекаем по упаковке, а не по слову
# «ternary» в имени: иначе в репозитории, где тернарное всё, не остаётся ни одного файла.
_AUX_GGUF_RE = re.compile(
    r"(^|/)(.*[-_]dspark(?![a-z])|mmproj|mtp[-_]|.*imatrix|.*[-_]lora(?![a-z])|.*refusal[-_]direction|dflash|patch[-_][^/]*/)"
    r"|[-_]draft\b|[-_]patch\.gguf$|[-_]patch[-_][\w-]*\.gguf$|fastmtp|[-_]p(?:tq|q)\d[._]\d", re.I)
# Предпочтительный квант для кода: ниже Q4_K_M заметно сыпется генерация.
# Имена в репозиториях разнородные (Q4_K_M, Q4_K-0731, q4km), поэтому ищем регулярками.
_QUANT_RANK = [r"q4[._-]?k[._-]?m", r"q4[._-]?k", r"q5[._-]?k[._-]?m", r"q5[._-]?k",
               r"iq4", r"q6[._-]?k", r"q4", r"q8[._-]?0", r"bf16|f16"]

# Примерная «ширина» кванта в битах на вес — по ней отсекаем мусорные варианты.
_QUANT_BPW = [
    (r"iq1\w*", 1.8), (r"iq2\w*", 2.5), (r"q2[._-]?k\w*", 2.6), (r"q2[._-]0", 2.25), (r"q2", 2.6),
    (r"iq3\w*", 3.3), (r"q3[._-]?k\w*", 3.5), (r"q3", 3.5),
    (r"mxfp4", 4.25), (r"iq4[._-]?xs", 4.3), (r"iq4[._-]?nl", 4.5), (r"iq4", 4.3),
    (r"q4[._-]?0", 4.5), (r"q4[._-]?1", 5.0),
    (r"q4[._-]?k[._-]?s", 4.6), (r"q4[._-]?k[._-]?m", 4.85), (r"q4[._-]?k[._-]?l", 5.1),
    (r"q4[._-]?k", 4.85), (r"q4", 4.85),
    (r"q5[._-]?k[._-]?s", 5.5), (r"q5[._-]?k[._-]?m", 5.7), (r"q5[._-]?k[._-]?l", 5.9),
    (r"q5[._-]?k", 5.7), (r"q5", 5.6),
    (r"q6[._-]?k\w*", 6.6), (r"q6", 6.6), (r"q8[._-]?0", 8.5), (r"q8", 8.5),
    (r"fp8", 8.0), (r"bf16", 16.0), (r"fp16", 16.0), (r"f16", 16.0), (r"f32|fp32", 32.0),
]
# Порог = Q4_K_M. Всё, что ниже, для кода не годится и в список не попадает.
MIN_CODE_BPW = 4.85


def _quant_bpw(label):
    """
    Оценка бит на вес по имени файла. Из нескольких совпадений берём самое
    длинное: «q4_k_m» описывает файл точнее, чем «q4». None — не распознали.
    """
    low = label.lower()
    best, best_key = None, (-1, -1)
    for pat, bpw in _QUANT_BPW:
        m = None
        for m in re.finditer(pat, low):     # нас интересует самое правое совпадение
            pass
        if not m:
            continue
        # Имя кванта стоит в конце: «…-qat-q4_0-unquantized-abliterated-Q4_K.gguf» — это
        # Q4_K, а не q4_0. Поэтому сначала сравниваем позицию, и только потом длину.
        key = (m.start(), len(m.group(0)))
        if key > best_key:
            best, best_key = bpw, key
    return best


# ---------- MoE и выгрузка экспертов в оперативку ----------
# У MoE-модели почти весь вес — это эксперты, а на каждый токен работает лишь малая их
# часть. Поэтому их можно держать в обычной оперативке и считать на CPU: llama.cpp умеет
# это флагом --n-cpu-moe. Платим процентами скорости, а экономим в разы на VRAM —
# модель, под которую нужно четыре карты, влезает в одну плюс много RAM.
_EXPERT_KEYS = ("num_experts", "num_local_experts", "n_routed_experts", "moe_num_experts")
_TOPK_KEYS = ("num_experts_per_tok", "num_experts_per_token", "moe_topk", "top_k_experts", "top_k")
_SHARED_KEYS = ("n_shared_experts", "num_shared_experts", "moe_num_shared_experts")


def _scalar(v):
    """Число из поля конфига. У Hunyuan там список по слоям — берём наибольшее."""
    if isinstance(v, list):
        v = max((x for x in v if isinstance(x, (int, float))), default=0)
    return int(v or 0)


def _first(cfg, keys, default=0):
    for k in keys:
        v = _scalar(cfg.get(k))
        if v:
            return v
    return default


def _moe_layers(cfg, layers):
    """Сколько слоёв реально содержат экспертов: часть архитектур чередует их с плотными."""
    dense_head = int(cfg.get("first_k_dense_replace") or 0)      # DeepSeek: первые слои плотные
    n = max(layers - dense_head, 0)
    only = cfg.get("mlp_only_layers")
    if isinstance(only, list):
        n = max(n - len(only), 0)
    step = int(cfg.get("decoder_sparse_step") or 1)              # Qwen: MoE через каждые step
    if step > 1:
        n = n // step
    return n


def moe_profile(cfg):
    """
    Доля веса, которую занимают маршрутизируемые эксперты, и сколько слоёв их содержат.
    Считаем по конфигу в параметрах, а потом переносим долю на реальный размер файла —
    так оценка не зависит от того, в каком кванте скачан репозиторий.
    None — модель не MoE либо конфига не хватает.
    """
    experts = _first(cfg, _EXPERT_KEYS)
    layers = int(cfg.get("num_hidden_layers") or cfg.get("n_layer") or 0)
    hidden = int(cfg.get("hidden_size") or cfg.get("n_embd") or 0)
    if experts < 2 or not layers or not hidden:
        return None
    moe_inter = _scalar(cfg.get("moe_intermediate_size")) or _scalar(cfg.get("intermediate_size"))
    dense_inter = _scalar(cfg.get("intermediate_size")) or moe_inter
    if not moe_inter:
        return None
    moe_layers = _moe_layers(cfg, layers) or layers
    dense_layers = max(layers - moe_layers, 0)
    shared = _first(cfg, _SHARED_KEYS)

    # SwiGLU: три матрицы на эксперта (gate, up, down)
    per_expert = 3 * hidden * moe_inter
    routed = moe_layers * experts * per_expert          # это и уедет в оперативку
    rest = moe_layers * shared * per_expert + dense_layers * 3 * hidden * dense_inter

    heads = int(cfg.get("num_attention_heads") or cfg.get("n_head") or 0)
    kv_heads = int(cfg.get("num_key_value_heads") or heads or 0)
    head_dim = int(cfg.get("head_dim") or (hidden // heads if heads else 0))
    if heads and head_dim:
        attn = layers * (2 * hidden * heads * head_dim + 2 * hidden * kv_heads * head_dim)
    else:
        attn = layers * 4 * hidden * hidden              # грубо, если конфиг нестандартный
    vocab = int(cfg.get("vocab_size") or 0)
    emb = vocab * hidden * (1 if cfg.get("tie_word_embeddings") else 2)

    total = routed + rest + attn + emb
    if total <= 0:
        return None
    return {
        "experts": experts,
        "active": _first(cfg, _TOPK_KEYS),
        "moe_layers": moe_layers,
        "expert_share": round(routed / total, 3),        # какая доля весов — эксперты
    }


# ───────── настоящие размеры тензоров из заголовка GGUF ─────────
# Доля экспертов по конфигу верна, только если весь файл квантован одинаково. Сборки
# со смешанной точностью (GSQ, RCO, «UD») жмут экспертов сильнее, а внимание и общие
# слои оставляют в Q8: у GLM-5.3 GSQ-RCO Q4 на карте остаётся ~16 ГиБ, а по конфигу
# выходило 9.3 — и сервер с 16-гиговой картой падал по OOM. Поэтому для GGUF читаем
# заголовок файла (первые мегабайты по HTTP Range) и берём размеры каждого тензора.
_GGUF_SPLIT_CACHE = {}
_GGUF_SCALAR = {0: 1, 1: 1, 2: 2, 3: 2, 4: 4, 5: 4, 6: 4, 7: 1, 10: 8, 11: 8, 12: 8}


class _Short(Exception):
    """Заголовок не поместился в прочитанный кусок — нужно читать больше."""


class _Keys(set):
    """Имена ключей заголовка; в .values — значения тех немногих, что нам нужны."""

    def __init__(self, *a):
        super().__init__(*a)
        self.values = {}
        self.tensor_names = []


# Чьи значения из заголовка читаем (остальные только пропускаем). nextn_predict_layers —
# сколько в файле слоёв MTP (голов для спекулятивного декодирования): 0 или нет ключа —
# их нет, и включать MTP нельзя — сервер не стартует.
# embedding_length и expert_count — ширина модели и число экспертов: по ним Strata узнаёт
# «свою» модель.
_GGUF_WANT = (b".nextn_predict_layers", b".embedding_length", b".expert_count")


# pre — способ нарезки текста на токены: незнакомый llama.cpp модель не загрузит
_GGUF_WANT_STR = (b"general.architecture", b"tokenizer.ggml.model", b"tokenizer.ggml.pre")


def _gguf_tensors(buf):
    """Разбор заголовка GGUF: [(имя, смещение данных)], начало области данных, ключи."""
    import struct
    if buf[:4] != b"GGUF":
        raise ValueError("не GGUF")
    pos = [24]

    def need(n):
        if pos[0] + n > len(buf):
            raise _Short()

    def u32():
        need(4)
        v = struct.unpack_from("<I", buf, pos[0])[0]
        pos[0] += 4
        return v

    def u64():
        need(8)
        v = struct.unpack_from("<Q", buf, pos[0])[0]
        pos[0] += 8
        return v

    def string():
        n = u64()
        need(n)
        s = buf[pos[0]:pos[0] + n]
        pos[0] += n
        return s

    def skip(t):
        if t == 8:
            string()
        elif t == 9:
            et, n = u32(), u64()
            if et in _GGUF_SCALAR:
                need(n * _GGUF_SCALAR[et])
                pos[0] += n * _GGUF_SCALAR[et]
            else:
                for _ in range(n):
                    skip(et)
        else:
            need(_GGUF_SCALAR[t])
            pos[0] += _GGUF_SCALAR[t]

    import struct as _s
    n_tensors, n_kv = _s.unpack_from("<QQ", buf, 8)
    align = 32
    keys = _Keys()
    for _ in range(n_kv):
        key = string()
        keys.add(key.decode("utf-8", "replace"))
        t = u32()
        if key == b"general.alignment" and t == 4:
            align = u32()
        elif key.endswith(_GGUF_WANT) and t in (4, 5):
            keys.values[key.decode("utf-8", "replace")] = u32()
        elif key in _GGUF_WANT_STR and t == 8:
            keys.values[key.decode()] = string().decode("utf-8", "replace")
        else:
            skip(t)
    out = []
    for _ in range(n_tensors):
        name = string().decode("utf-8", "replace")
        nd = u32()
        need(8 * nd + 12)
        pos[0] += 8 * nd + 4
        out.append((name, u64()))
    keys.tensor_names = [n for n, _ in out]
    start = (pos[0] + align - 1) // align * align
    return out, start, keys


def _gguf_head(repo_id, path, token=None):
    """Заголовок шарда по HTTP Range; читаем больше, пока весь не поместится."""
    # Один запрос на 64 МБ, но читаем его потоком и разбираем по мере поступления: заголовок
    # шарда без словаря — десятки КБ, первого шарда со словарём — 2–10 МБ. Раньше каждая
    # нехватка означала новый запрос с начала, и карточка модели открывалась по 10 секунд.
    url = f"https://huggingface.co/{repo_id}/resolve/main/{urllib.parse.quote(path)}"
    headers = {"User-Agent": "UncensoredAI/1.0", "Range": f"bytes=0-{64 * 1048576 - 1}"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    buf = bytearray()
    want = 256 * 1024
    with hf_open(urllib.request.Request(url, headers=headers), timeout=60) as r:
        while True:
            chunk = r.read(want - len(buf))
            if chunk:
                buf += chunk
            if len(buf) >= want or not chunk:
                try:
                    return _gguf_tensors(bytes(buf))
                except _Short:
                    if not chunk:
                        return None
                    want *= 2


# Тензоры, которые llama.cpp всегда держит в оперативке (или читает с диска по mmap), а
# не на карте. per_layer_token_embd — n-gram таблица Qwen3.8-Flash-Next (26.8 ГиБ в IQ4_NL,
# 50.7 в Q8_0) и per-layer эмбеддинги Gemma 3n: тип LLM_TENSOR_LAYER_INPUT, буфер CPU,
# чтение по строкам (на токен — десятки строк, килобайты). Раньше таблица считалась
# «плотными весами на карте», и для Flash-Next на карте выходило 31 ГиБ вместо 4.4 —
# RTX 5090 признавалась непригодной.
_HOST_TENSOR_RE = re.compile(r"^per_layer_token_embd\b")


def gguf_moe_split(repo_id, gguf_path, token=None):
    """
    Сколько байт в выбранном кванте занимают маршрутизируемые эксперты (тензоры *_exps),
    сколько — тензоры, которые движок держит в RAM (_HOST_TENSOR_RE), и сколько всё
    остальное, по заголовкам всех его шардов. Возвращает {"expert_share", "host_share",
    "moe_layers", "other_gib", "expert_gib", "host_gib"} или None (не MoE / не прочитать).
    """
    key = (repo_id, gguf_path)
    if key in _GGUF_SPLIT_CACHE:
        return _GGUF_SPLIT_CACHE[key]
    res = None
    try:
        base = _SHARD_RE.sub(".gguf", gguf_path)
        parts = sorted((str(e.get("path")), int((e.get("lfs") or {}).get("size") or e.get("size") or 0),
                        str((e.get("lfs") or {}).get("oid") or e.get("oid") or ""))
                       for e in _tree(repo_id, token)
                       if e.get("type") == "file" and _SHARD_RE.sub(".gguf", str(e.get("path"))) == base)
        # Файлы не меняются, пока не сменился хеш: результат храним на диске между запусками
        disk_key = repo_id + "/" + gguf_path + "@" + ",".join(p[2][:12] for p in parts)
        saved = _split_disk().get(disk_key)
        if saved and "host_share" in saved:   # записи до учёта host-тензоров пересчитываем
            _GGUF_SPLIT_CACHE[key] = saved
            return saved
        # шарды читаем параллельно: у больших моделей их 10–20
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(parts) or 1)) as ex:
            heads = list(ex.map(lambda p: _gguf_head(repo_id, p[0], token), parts))
        experts = other = host = 0
        layers = set()
        for (path, fsize, _oid), head in zip(parts, heads):
            if not head or not fsize:
                raise ValueError("заголовок не прочитан")
            tensors, start, _keys = head
            order = sorted(tensors, key=lambda t: t[1])
            for i, (name, off) in enumerate(order):
                end = order[i + 1][1] if i + 1 < len(order) else fsize - start
                n = max(end - off, 0)
                if "_exps" in name:
                    experts += n
                    m = re.match(r"blk\.(\d+)\.", name)
                    if m:
                        layers.add(int(m.group(1)))
                elif _HOST_TENSOR_RE.match(name):
                    host += n
                else:
                    other += n
        if experts and layers:
            total = experts + other + host
            res = {"expert_share": round(experts / total, 3),
                   "host_share": round(host / total, 3),
                   "moe_layers": len(layers),
                   "expert_gib": round(experts / GIB, 1), "other_gib": round(other / GIB, 1),
                   "host_gib": round(host / GIB, 1)}
        if res:
            _split_disk_put(disk_key, res)   # неудачу не запоминаем: могла быть сеть
    except Exception:  # noqa: BLE001 — без заголовка остаётся оценка по конфигу
        return None        # и не запоминаем: это могла быть сеть
    _GGUF_SPLIT_CACHE[key] = res
    return res


_SPLIT_FILE = os.path.join(tempfile.gettempdir(), "uncensoredai_gguf_split.json")
_SPLIT_LOCK = threading.Lock()
_SPLIT_DISK = None


def _split_disk():
    global _SPLIT_DISK
    with _SPLIT_LOCK:
        if _SPLIT_DISK is None:
            try:
                with open(_SPLIT_FILE, encoding="utf-8") as f:
                    _SPLIT_DISK = json.load(f)
            except (OSError, ValueError):
                _SPLIT_DISK = {}
        return _SPLIT_DISK


def _split_disk_put(k, v):
    d = _split_disk()
    with _SPLIT_LOCK:
        d[k] = v
        try:
            tmp = _SPLIT_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(d, f)
            os.replace(tmp, _SPLIT_FILE)
        except OSError:
            pass


def moe_for_file(moe, repo_id, gguf_path, token=None):
    """Профиль MoE с долей экспертов, измеренной по самому файлу (если удалось)."""
    if not moe or not gguf_path:
        return moe
    split = gguf_moe_split(repo_id, gguf_path, token)
    if not split:
        return moe
    return {**moe, "expert_share": split["expert_share"], "moe_layers": split["moe_layers"],
            "host_share": split.get("host_share") or 0.0, "measured": True}


def host_share(moe):
    """Доля файла, которую движок держит в RAM, а не на карте (n-gram таблица и т.п.)."""
    return float((moe or {}).get("host_share") or 0.0)


def cpu_moe_estimate(moe, weights_gib, kv_gib, vocab=0):
    """
    Во что обходится полная выгрузка экспертов: сколько останется на карте и сколько
    понадобится оперативки. Отдельно — вес экспертов одного слоя: по нему считается,
    сколько слоёв выгружать, если карта чуть-чуть не вмещает модель целиком.
    """
    if not moe or not weights_gib:
        return None
    expert_gib = weights_gib * moe["expert_share"]
    host_gib = weights_gib * host_share(moe)
    on_gpu = max(weights_gib - expert_gib - host_gib, 0.2)
    return {
        # буфер логитов остаётся на карте даже когда все эксперты уехали в RAM,
        # поэтому vocab передаём и здесь — иначе оценка занижена вдвое
        "vram_gib": vram_estimate(round(on_gpu, 1), kv_gib, vocab),
        # Оперативка: сами эксперты + запас на загрузчик и страничный кэш. Host-таблицу
        # llama.cpp читает с диска по mmap и держит в страничном кэше сколько влезет:
        # в RAM она желательна, но не обязательна — считаем половину
        "ram_gb": int(expert_gib * 1.2 + 6 + host_gib * 0.5),
        "per_layer_gib": round(expert_gib / max(moe["moe_layers"], 1), 3),
        "max_layers": moe["moe_layers"],
    }


def cpu_moe_layers(moe_info, need_vram_gib, have_vram_gib, card_gib=None):
    """
    Сколько слоёв экспертов отправить в оперативку, чтобы модель влезла в карту.
    Выгружаем минимум необходимого: каждый выгруженный слой — это работа для CPU.

    card_gib — объём ОДНОЙ карты. Он важнее суммарного: llama.cpp режет модель по слоям,
    и все слои, чьи эксперты остались на GPU, оказываются подряд — то есть целиком на
    одной карте. Проверено на живом сервере: 2x8 ГиБ, двенадцать слоёв на GPU, попытка
    выделить 12.2 ГиБ на одном устройстве и падение «unable to allocate CUDA1 buffer».
    """
    if not moe_info:
        return 0
    per = moe_info["per_layer_gib"]
    total = moe_info["max_layers"]
    if per <= 0:
        return total if need_vram_gib > have_vram_gib else 0

    by_total = 0
    if need_vram_gib > have_vram_gib:
        # небольшой запас: оценка VRAM не идеальна, а падение по OOM стоит часа ожидания
        by_total = min(total, int((need_vram_gib - have_vram_gib + 1.0) / per) + 1)

    by_card = 0
    if card_gib:
        # на той же карте живут внимание и KV-кэш, поэтому экспертам отдаём не всё
        fits = int(max(card_gib * 0.8, 0) / per)
        by_card = max(0, total - fits)

    return max(0, min(total, max(by_total, by_card)))


# Накладные расходы движка поверх весов и KV-кэша.
# UBATCH — физический батч llama.cpp по умолчанию. Буфер логитов выделяется под него и
# считается как vocab x ubatch x 4 байта: у Qwen3.8 словарь 248 320 токенов, и это 0.47
# ГиБ одним куском — больше, чем вся прежняя константа накладных расходов.
UBATCH = 512
ENGINE_BASE_GIB = 1.0      # CUDA-контекст и графовые буферы
FALLBACK_LOGITS_GIB = 0.3  # когда размер словаря неизвестен


def vram_estimate(weights_gib, kv_gib, vocab=0):
    """
    Сколько VRAM нужно под веса и кэш.

    Прежняя формула (1.5 + веса x 0.02, не больше 8) давала 1.8-1.9 ГиБ накладных для
    моделей на 16-22 ГиБ и этого не хватало: в ней не было ни CUDA-контекста, ни буфера
    логитов, который у моделей с большим словарём сам по себе занимает полгигабайта.
    Модель на 20 ГиБ проходила на карту с ровно 20 ГиБ и падала по OOM.

    Это оценка «сколько займёт», а не «какую карту брать»: запас на то, что оценка
    неточна, добавляет VRAM_HEADROOM при подборе сервера.
    """
    logits = vocab * UBATCH * 4 / GIB if vocab else FALLBACK_LOGITS_GIB
    overhead = min(12.0, ENGINE_BASE_GIB + logits + weights_gib * 0.05)
    return round(weights_gib + kv_gib + overhead, 1)


CTX_FLOOR = 4096        # ниже опускаться незачем: на таком контексте кодить нельзя


# Подбор контекста llama.cpp (--fit): оставляет на каждой карте --fit-target свободным
# (1024 MiB по умолчанию) и берёт наибольший контекст, при котором остальное влезает.
# Коэффициенты ниже подобраны по 15 замерам на живых серверах (8 моделей: плотные, MoE,
# гибридные, Gemma 4; карты на 16, 24 и 32 ГБ, по одной, по две и по четыре) — средняя
# ошибка 5.5%, переоценка не больше 1%. Прежняя формула ошибалась в среднем на 47%, а на
# четырёх картах обещала вдвое больше, чем влезало. Замеры и подбор — в истории проекта.
FIT_TARGET_GIB = 1.0
LLAMA_GPU_BASE_GIB = 0.2   # CUDA-контекст на каждую карту
# Каждая следующая карта теряет ещё столько: слои раскладываются по картам целиком, и
# остаток не влезающего слоя пропадает; плюс свои буферы вычислений. Замер: на 2× RTX 3090
# движок оставлял свободными 1.6–2.3 ГиБ на карте при цели в 1 ГиБ.
LLAMA_EXTRA_GPU_GIB = 1.8
# Сколько памяти реально уходит на токен контекста против расчёта кэша по конфигу: буферы
# внимания тоже растут с контекстом. Мерили вторым запуском с контекстом 8192 — разница
# занятой памяти делённая на разницу контекстов: на 12–34% больше расчётного.
KV_REAL_MULT = 1.25
# Модели с большой размерностью голов у глобальных слоёв (Gemma 4: 512 против 256): у них
# на токен уходит ещё на треть больше — 51.5 КБ против 41.6 КБ по расчёту на одной карте.
KV_MIXED_HEADS_MULT = 1.3
CTX_GRAIN = 256


def llama_fit_ctx(info, gpu_weights_gib, vram_gb, gpus=1, host_gib=None):
    """
    Какой контекст подберёт llama.cpp на картах с vram_gb видеопамяти (сумма по картам).

    Прежняя оценка (vram_estimate + запас 10%) годилась как «влезет ли модель», но для
    контекста была слишком осторожной: Qwen3.8-27B Q8 на RTX 5090D по ней получала 4096,
    а движок поднял 113664. Таблицу эмбеддингов llama.cpp держит в оперативке, а не на
    карте, — у моделей с большим словарём это больше гигабайта.
    """
    ctx, kv = info.get("ctx") or 0, info.get("kv_gib") or 0
    if not ctx or not kv or not vram_gb:
        return ctx
    vocab, hidden = int(info.get("vocab") or 0), int(info.get("hidden") or 0)
    embd = 0.0
    if vocab and hidden and not info.get("tied_embd"):
        params_b = info.get("params_b") or 0
        bpp = (info.get("weights_gib") or gpu_weights_gib) * GIB / (params_b * 1e9) if params_b else 1.0
        embd = min(vocab * hidden * bpp / GIB, gpu_weights_gib * 0.2)
    logits = vocab * UBATCH * 4 / GIB if vocab else FALLBACK_LOGITS_GIB
    gpus = max(int(gpus or 1), 1)
    # host_gib — часть gpu_weights_gib, которая на карту не идёт (n-gram таблица); None —
    # посчитать по доле в файле. Кто передаёт веса уже без неё, передаёт 0
    if host_gib is None:
        host_gib = (info.get("weights_gib") or gpu_weights_gib) * host_share(info.get("moe"))
    fixed = (gpu_weights_gib - embd - host_gib + gpus * LLAMA_GPU_BASE_GIB + logits
             + (gpus - 1) * LLAMA_EXTRA_GPU_GIB)
    budget = vram_gb * 0.995 - gpus * FIT_TARGET_GIB - fixed   # «32 ГБ» карты — это 31.8 ГиБ
    if budget <= 0:
        return 0
    per_token = kv / ctx * KV_REAL_MULT * (KV_MIXED_HEADS_MULT if info.get("kv_mixed_heads") else 1.0)
    n = int(budget / per_token) // CTX_GRAIN * CTX_GRAIN
    return min(n, ctx)


def moe_ctx(info, vram_gb, gpus=1, weights_gib=None, full_ctx=False):
    """
    Контекст в режиме «эксперты в RAM». Влезает модель на карты целиком хотя бы с 32k —
    выгрузка не нужна, обычная оценка. Иначе контекст держим не ниже MOE_CTX (или полного,
    если он меньше), а llama.cpp уводит в RAM столько экспертов, сколько для этого нужно.
    Потолок — когда на картах остаётся одна общая часть модели.
    """
    w = weights_gib or info["weights_gib"]
    full = llama_fit_ctx(info, w, vram_gb, gpus)
    if full >= min(32768, info["ctx"]):
        return full
    fit = moe_fit(info, w, info["ctx"])
    cap = (llama_fit_ctx(info, fit["dense"], vram_gb, gpus, host_gib=0) if fit
           else llama_fit_ctx(info, w, vram_gb, gpus))
    # full_ctx — «только полный контекст»: потолок MOE_CTX снят, решает только память карты
    return min(info["ctx"], cap) if full_ctx else min(info["ctx"], MOE_CTX, cap)


def server_ctx(info, vram_gb, gpus=1, cpu_moe=False, full=False):
    """
    Контекст, который модель получит на сервере: {"ctx", "moe_layers"}.

    Одна функция и для списка серверов в UI, и для деплоя — чтобы обещанное в карточке
    совпадало с тем, что поставится. llama.cpp — оценка его подбора (--fit), vLLM —
    тот контекст, который деплой передаст ему явно.
    """
    offload = info.get("cpu_moe") if info.get("engine") == ENGINE_LLAMACPP else None
    gpus = max(int(gpus or 1), 1)
    layers = (cpu_moe_layers(offload, info["vram_gib"], vram_gb, card_gib=vram_gb / gpus)
              if cpu_moe and offload else 0)
    gpu_weights = info["weights_gib"] - (layers * offload["per_layer_gib"] if layers else 0)
    if info.get("engine") == ENGINE_LLAMACPP and cpu_moe and offload:
        ctx = moe_ctx(info, vram_gb, gpus, full_ctx=full)
    elif info.get("engine") == ENGINE_LLAMACPP:
        ctx = llama_fit_ctx(info, gpu_weights, vram_gb, gpus)
    else:
        from_vram = ctx_for_vram(info["ctx"], info["kv_gib"], gpu_weights, vram_gb / 1.1,
                                 info.get("vocab") or 0)
        need = vram_estimate(gpu_weights, info["kv_gib"] * from_vram / info["ctx"],
                             info.get("vocab") or 0) if info["ctx"] else 0
        ctx = from_vram if need <= vram_gb else 0
    return {"ctx": ctx, "moe_layers": layers}


def ctx_for_vram(ctx, kv_gib, weights_gib, have_vram_gib, vocab=0):
    """
    Наибольший контекст не выше запрошенного, при котором модель влезает в have_vram_gib.

    Нужен потому, что контекст задают до выбора сервера. Поставил 262144, взял карту на
    24 ГиБ — и деплой падал по OOM через полчаса после начала скачивания весов, без
    единого предупреждения. KV-кэш линеен по контексту (см. kv_cache_gib), поэтому
    пересчитываем его пропорцией от уже известной оценки, не читая конфиг заново.
    Шаг — деление вдвое: так контекст остаётся степенью двойки, как его и ждут движки.
    """
    if ctx <= 0 or not weights_gib or not have_vram_gib:
        return ctx
    per_token = kv_gib / ctx
    out = ctx
    while out > CTX_FLOOR and vram_estimate(weights_gib, per_token * out, vocab) > have_vram_gib:
        out //= 2
    return out


def _gguf_options(entries, ctx, kv_gib, moe=None, vocab=0):
    """
    Группирует GGUF-файлы по квантам (шарды одного кванта — в одну запись)
    и считает для каждого размер и оценку VRAM/диска. Служебные файлы отбрасываются.
    moe — профиль модели из moe_profile(): с ним у каждого кванта появляется вторая
    оценка, «сколько нужно, если эксперты уедут в оперативку».
    """
    groups = {}
    for e in entries:
        if e.get("type") != "file":
            continue
        path = str(e.get("path") or "")
        if not path.lower().endswith(".gguf") or _AUX_GGUF_RE.search(path):
            continue
        key = _SHARD_RE.sub(".gguf", path)
        size = int((e.get("lfs") or {}).get("size") or e.get("size") or 0)
        g = groups.setdefault(key, {"path": path, "bytes": 0, "parts": 0})
        g["bytes"] += size
        g["parts"] += 1
        # для шардированного кванта в деплой уходит первая часть — по ней строится маска
        if path < g["path"]:
            g["path"] = path

    out = []
    for key, g in groups.items():
        weights = round(g["bytes"] / GIB, 1)
        # имя без .gguf; подпапку оставляем — в репозиториях бывают одноимённые файлы
        name = key[:-5] if key.lower().endswith(".gguf") else key
        opt = {
            "path": g["path"], "label": name, "parts": g["parts"],
            "weights_gib": weights, "bpw": _quant_bpw(name),
            "vram_gib": vram_estimate(weights, kv_gib, vocab),
            "disk_gb": int(weights * 1.15 + 20),
        }
        off = cpu_moe_estimate(moe, weights, kv_gib, vocab)
        if off:
            opt["vram_cpu_moe_gib"] = off["vram_gib"]
            opt["ram_gb"] = off["ram_gb"]
        out.append(opt)
    # «…-Q2_0-mtp.gguf» рядом с «…-Q2_0.gguf» — та же модель со встроенной головой для
    # ускоренного декодирования. Мы её не включаем, так что это те же веса плюс лишние
    # сотни мегабайт. Убираем только пару: если версии без головы нет, файл остаётся.
    plain = {o["label"].lower() for o in out}
    out = [o for o in out
           if not (re.search(r"[-_.]mtp$", o["label"], re.I) and o["label"][:-4].lower() in plain)]
    out.sort(key=lambda o: o["weights_gib"])
    return out


def _drop_drafts(options):
    """
    Выбрасывает файлы, которые при своём кванте слишком малы, чтобы быть этой моделью:
    размер и bpw дают оценку числа параметров, и draft-модели для спекулятивного
    декодирования (а также огрызки репозитория) оказываются в разы меньше основных весов.
    Благодаря этому не нужно знать имена вроде «dspark» — считается арифметика.
    """
    sized = [(o, o["weights_gib"] * 8 / o["bpw"]) for o in options if o["bpw"]]
    if len(sized) < 2:
        return options
    biggest = max(params for _, params in sized)
    small = {id(o) for o, params in sized if params < biggest * 0.5}
    # Файлы без обозначения кванта в арифметику не попадают, но и среди них бывают
    # огрызки: всё, что вдвое меньше самого лёгкого настоящего кванта, — не эта модель.
    real = [o["weights_gib"] for o, _ in sized if id(o) not in small]
    if real:
        floor = min(real) * 0.5
        small |= {id(o) for o in options if not o["bpw"] and o["weights_gib"] < floor}
    return [o for o in options if id(o) not in small]


# GSQ и RCO — это обученные квантования от ISTA-DASLab, а не способ расцензуривания
# (легко спутать по названию). Их IQ2/IQ3 несопоставимы с обычными: при 2.5 bpw KL к
# оригиналу 0.193 и top-1 88%, при 3.5 bpw — 0.075 и 93%. Отсекать их по общему порогу
# Q4_K_M неправильно: для этих сборок низкий бит не означает негодность.
_TRAINED_QUANT_RE = re.compile(r"gsq|[-_]rco[-_]|rco[-_]gguf", re.I)
# Но и у обученных квантов есть предел: по замерам ISTA-DASLab 2.5 bpw даёт top-1 88% —
# для кода это уже ощутимо, а 3.5 bpw держит 93%. Пропускаем IQ3 и выше, IQ2 отсекаем.
TRAINED_MIN_BPW = 3.3
# Тернарные модели (веса −1/0/+1) — не «сильно пережатый» обычный квант: их доводят
# обучением уже в этом формате, и 2 бита для них родная ширина. Общий порог к ним
# неприменим вовсе — других квантов у такой модели не бывает.
_TERNARY_RE = re.compile(r"ternary|bonsai", re.I)


def _usable_quants(options):
    """
    Оставляет только кванты не ниже Q4_K_M — ниже код начинает сыпаться, и держать
    такие варианты в списке незачем. Нераспознанные имена оставляем: лучше показать
    непонятное, чем молча спрятать единственный рабочий файл.
    Возвращает (список, всё_ли_отфильтровано): если годных нет вообще, отдаём
    исходный список — иначе модель станет невозможно развернуть.
    """
    good = [o for o in options
            if o["bpw"] is None or o["bpw"] >= MIN_CODE_BPW
            or (_TRAINED_QUANT_RE.search(o["label"]) and o["bpw"] >= TRAINED_MIN_BPW)
            or _TERNARY_RE.search(o["label"])]
    if good:
        return _drop_drafts(good), False
    return _drop_drafts(options), True


def _pick_gguf(options):
    """
    Квант по умолчанию: лучший из пригодных для кода, иначе самый крупный.
    Среди одинаково подходящих берём самый большой — маленькие файлы с тем же
    именем кванта обычно draft-модели для спекулятивного декодирования.
    """
    for want in _QUANT_RANK:
        hits = [o for o in options if re.search(want, o["label"], re.I)]
        if hits:
            # почти одинаковые по размеру — один и тот же квант: берём тот, что в корне, а не
            # из папки с черновиками автора (research/…)
            top = max(o["weights_gib"] for o in hits)
            near = [o for o in hits if o["weights_gib"] >= top * 0.95]
            return min(near, key=lambda o: (o["path"].count("/"), -o["weights_gib"]))
    return options[-1] if options else None


# Сколько шагов по цепочке base_model готовы пройти. Одного не хватает: у квантователей
# принято ссылаться на другой GGUF-репозиторий, а тот уже на исходную модель. Пока шагов
# было один, у таких сборок не считались ни KV-кэш, ни доля экспертов — например,
# SC117 -> ISTA-DASLab -> Qwen/Qwen3.8-Flash-Next.
_BASE_HOPS = 3


def _config_with_base(repo_id, meta, own_cfg, token=None):
    """Конфиг с полями архитектуры: свой, а если его нет — у предка по base_model."""
    if own_cfg.get("num_hidden_layers"):
        return own_cfg
    seen, card = {repo_id}, meta
    for _ in range(_BASE_HOPS):
        base = _base_repo(card)
        if not base or base in seen:
            break
        seen.add(base)
        cfg = _raw_config(base, token)
        if cfg.get("num_hidden_layers"):
            return cfg
        try:
            card = _get(f"models/{base}", token)
        except RuntimeError:
            break
    return own_cfg


# Архитектуры, которые знает llama.cpp. Серверы собирают его из основной ветки, поэтому
# сверяемся с ней же. Бывают GGUF, сделанные под экспериментальную ветку до того, как
# поддержку модели приняли: у GLM-5.3 Flash от orcarouter в файле «glm5next», а в
# llama.cpp она называется «glm5-next». Такой файл не откроется ни на одном сервере —
# раньше это выяснялось после аренды и скачивания 300 ГиБ.
LLAMACPP_SRC_URL = "https://raw.githubusercontent.com/ggml-org/llama.cpp/{tag}/src/{file}"
LLAMACPP_API = "https://api.github.com/repos/ggml-org/llama.cpp"
_KNOWN = {}        # сборка -> (когда прочитано, архитектуры, токенизаторы)
# не архитектуры языковой модели (проектор картинок, служебные) — по ним не судим
_ARCH_IGNORE = {"clip", "mmproj", ""}


def llamacpp_known(tag="master", timeout=15):
    """
    Что знает эта сборка llama.cpp: (архитектуры, токенизаторы) — по её исходникам. None —
    не прочиталось. У номерной сборки исходники не меняются, у master — перечитываем раз в 6 ч.
    """
    hit = _KNOWN.get(tag)
    if hit and (tag != "master" or time.time() - hit[0] < 6 * 3600):
        return hit[1], hit[2]
    try:
        src = {}
        for f in ("llama-arch.cpp", "llama-vocab.cpp"):
            req = urllib.request.Request(LLAMACPP_SRC_URL.format(tag=tag, file=f),
                                         headers={"User-Agent": "UncensoredAI/1.0"})
            with hf_open(req, timeout=timeout) as r:
                src[f] = r.read().decode("utf-8", "replace")
    except (OSError, http.client.HTTPException, ValueError):
        return (hit[1], hit[2]) if hit else None
    archs = set(re.findall(r'\{\s*LLM_ARCH_\w+\s*,\s*"([^"]+)"\s*\}', src["llama-arch.cpp"]))
    pres = set(re.findall(r'tokenizer_pre\s*==\s*"([^"]+)"', src["llama-vocab.cpp"]))
    if len(archs) <= 20 or len(pres) <= 20:      # разбор не удался — лучше не судить вовсе
        return (hit[1], hit[2]) if hit else None
    _KNOWN[tag] = (time.time(), archs, pres)
    return archs, pres


def llamacpp_archs(timeout=15):
    """Множество имён архитектур llama.cpp или None, если не скачалось."""
    known = llamacpp_known(timeout=timeout)
    return known[0] if known else None


def llamacpp_unknown(tag, arch, tok=None):
    """
    Чего сборка tag не знает в этой модели: '' — всё знает, None — не проверить, иначе текст.
    tok — (tokenizer.ggml.model, tokenizer.ggml.pre) из заголовка GGUF. Случай 2026-12-22:
    архитектура Qwen4 знакома, а токенизатор «qwen4» добавили позже нашей сборки — 2× RTX 5090
    скачали 56 ГиБ и упали с «unknown pre-tokenizer type».
    """
    known = llamacpp_known(tag)
    if not known:
        return None
    if arch and str(arch).lower() not in _ARCH_IGNORE and arch not in known[0]:
        return f"архитектуру «{arch}»"
    model, pre = tok or ("", "")
    if model == "gpt2" and pre and pre not in known[1]:     # нарезка есть только у BPE
        return f"токенизатор «{pre}»"
    return ""


def gguf_tokenizer(repo_id, gguf_path, token=None):
    """(tokenizer.ggml.model, tokenizer.ggml.pre) из заголовка файла; пусто — не прочитать."""
    gguf_arch(repo_id, gguf_path, token)
    v = getattr(_KEYS_CACHE.get((repo_id, gguf_path)), "values", {})
    return v.get("tokenizer.ggml.model") or "", v.get("tokenizer.ggml.pre") or ""


def llamacpp_newest(timeout=20):
    """(номер, sha256) самой свежей сборки llama.cpp с готовым архивом под CUDA 12.8, или None."""
    try:
        req = urllib.request.Request(f"{LLAMACPP_API}/releases?per_page=10",
                                     headers={"User-Agent": "UncensoredAI/1.0"})
        with hf_open(req, timeout=timeout) as r:
            rows = json.loads(r.read().decode())
    except (OSError, http.client.HTTPException, ValueError):
        return None
    for rel in rows if isinstance(rows, list) else []:
        tag = str(rel.get("tag_name") or "")
        for a in rel.get("assets") or []:
            sha = str(a.get("digest") or "").removeprefix("sha256:")
            if a.get("name") == f"llama-{tag}-bin-ubuntu-cuda-12.8-x64.tar.gz" and re.fullmatch(r"[0-9a-f]{64}", sha):
                return tag, sha
    return None


def gguf_arch_status(arch):
    """(True | False | None, ближайшее известное имя) — знает ли llama.cpp эту архитектуру."""
    arch = str(arch or "").strip()
    if arch.lower() in _ARCH_IGNORE:
        return None, ""
    names = llamacpp_archs()
    if not names:
        return None, ""
    if arch in names:
        return True, ""
    import difflib
    near = difflib.get_close_matches(arch, sorted(names), n=1, cutoff=0.6)
    return False, near[0] if near else ""


# Название архитектуры в метаданных GGUF бывает знакомым llama.cpp, а сама сборка — нет:
# AtomicChat/DeepSeek-V4.1-Flash-1017-…-GSQ-RCO записана как «deepseek41», но с отдельным
# файлом Engram и ключами, которых в llama.cpp нет («array key not found …
# kv_source_layers»). В описании об этом сказано прямо: «… is not yet in llama.cpp», нужен
# движок Strata. Без этой проверки деплой арендовал сервер и 25 минут качал 145 ГиБ впустую.
_NO_LLAMACPP_RE = re.compile(
    r"not\s+(?:yet\s+)?(?:in|supported\s+(?:by|in))\s+(?:mainline\s+|upstream\s+|stock\s+)?llama\.cpp"
    r"|llama\.cpp\s+(?:does\s+not|doesn't|cannot|can't)\s+(?:yet\s+)?(?:run|load|support)"
    r"|(?:does\s+not|doesn't|won't|will\s+not|cannot|can't)\s+(?:yet\s+)?(?:run|load|work)\s+"
    r"(?:in|with|on)\s+(?:mainline\s+|upstream\s+|stock\s+)?llama\.cpp", re.I)
# такие фразы чаще про отдельную возможность, а сама модель в llama.cpp работает
_FEATURE_RE = re.compile(r"\b(mtp|multi-token|speculative|draft|vision|image|mmproj|audio|"
                         r"tool|function.call|template|reasoning.parser|flash.attn)", re.I)
_README_CACHE = {}


# Архитектуры, которые сначала появились в форках и лишь потом — в llama.cpp, с другим
# набором ключей. Файл, записанный форком, носит то же имя архитектуры, но llama.cpp падает
# на первом же недостающем ключе. Ключ — тот, на котором он падает (проверено вживую).
_REQUIRED_KEYS = {
    "deepseek41": ["deepseek41.attention.kv_source_layers"],
}
_KEYS_CACHE = {}


def gguf_missing_keys(repo_id, gguf_path, arch, token=None):
    """Каких обязательных для llama.cpp ключей нет в заголовке файла ([] — всё на месте)."""
    need = _REQUIRED_KEYS.get(str(arch or ""))
    if not need or not gguf_path:
        return []
    key = (repo_id, gguf_path)
    if key not in _KEYS_CACHE:
        try:
            head = _gguf_head(repo_id, gguf_path, token)
        except (urllib.error.URLError, TimeoutError, OSError, ValueError):
            return []           # не прочитали — не судим
        if not head:
            return []
        _KEYS_CACHE[key] = head[2]
    return [k for k in need if k not in _KEYS_CACHE[key]]


def gguf_arch(repo_id, gguf_path, token=None):
    """
    Архитектура из заголовка самого файла. Hugging Face читает её не у всех репозиториев: у
    шардированных сборок huihui в его метаданных только размеры — и Strata не узнавал модель.
    """
    if not gguf_path:
        return ""
    key = (repo_id, gguf_path)
    if key not in _KEYS_CACHE:
        try:
            head = _gguf_head(repo_id, gguf_path, token)
        except Exception:  # noqa
            return ""
        if not head:
            return ""
        _KEYS_CACHE[key] = head[2]
    return str(getattr(_KEYS_CACHE[key], "values", {}).get("general.architecture") or "")


def gguf_size(repo_id, gguf_path, token=None):
    """{"hidden", "experts"} из заголовка файла; пусто — заголовок не прочитать."""
    arch = gguf_arch(repo_id, gguf_path, token)
    vals = getattr(_KEYS_CACHE.get((repo_id, gguf_path)), "values", {})
    out = {"hidden": vals.get(f"{arch}.embedding_length"), "experts": vals.get(f"{arch}.expert_count")}
    return {k: v for k, v in out.items() if v}


def gguf_mtp_layers(repo_id, gguf_path, token=None):
    """
    Сколько слоёв MTP в выбранном GGUF (0 — нет; None — заголовок не прочитать).
    Ключ <arch>.nextn_predict_layers > 0 и сами тензоры blk.N.nextn.* — ровно так проверяет
    llama.cpp. У шардированного файла тензоры последнего слоя лежат в последнем шарде,
    поэтому там довольствуемся ключом. Конвертер умеет выбрасывать MTP (--no-mtp): тогда
    у одного кванта головы есть, у соседнего — нет.
    """
    if not gguf_path:
        return 0
    key = (repo_id, gguf_path)
    if key not in _KEYS_CACHE:
        try:
            head = _gguf_head(repo_id, gguf_path, token)
        except Exception:  # noqa — обрыв, битый заголовок: MTP просто не включаем
            return None
        if not head:
            return None
        _KEYS_CACHE[key] = head[2]
    keys = _KEYS_CACHE[key]
    n = max((v for k, v in getattr(keys, "values", {}).items()
             if k.endswith(".nextn_predict_layers")), default=0)
    if not n:
        return 0
    if not _SHARD_RE.search(gguf_path) and not any(".nextn." in t for t in
                                                   getattr(keys, "tensor_names", [])):
        return 0
    return int(n)


def readme_no_llamacpp(repo_id, token=None):
    """Фраза из описания модели о том, что llama.cpp её не запускает, или ''."""
    if repo_id in _README_CACHE:
        return _README_CACHE[repo_id]
    out = ""
    try:
        url = f"https://huggingface.co/{repo_id}/raw/main/README.md"
        headers = {"User-Agent": "UncensoredAI/1.0"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        with hf_open(urllib.request.Request(url, headers=headers), timeout=20) as r:
            text = r.read(2 * 1048576).decode("utf-8", "replace")
        text = re.sub(r"<[^>]+>", " ", text)
        for m in _NO_LLAMACPP_RE.finditer(text):
            # предложение вокруг совпадения: граница — точка с пробелом или пустая строка,
            # а не любая точка (иначе «V4.1» и «llama.cpp» рвут фразу)
            starts = [x.end() for x in re.finditer(r"[.!?]\s+|\n\s*\n", text[:m.start()])]
            a = starts[-1] if starts else 0
            e = re.search(r"[.!?](?:\s|$)", text[m.end():])
            sent = " ".join(text[a:m.end() + (e.end() if e else 120)].split())
            if not _FEATURE_RE.search(sent):
                out = sent[:300]
                break
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return ""      # сеть — не повод запрещать; и не кэшируем
    _README_CACHE[repo_id] = out
    return out


def can_download(repo_id, path, token=None, timeout=20):
    """
    Пустит ли Hugging Face скачать файл с этим токеном: (True|False|None, пояснение).
    None — проверить не вышло (сеть). У закрытых репозиториев мало иметь HF_TOKEN:
    владелец аккаунта должен ещё принять условия на странице модели (gated=auto
    выдаёт доступ сразу после нажатия, gated=manual — после одобрения автором).
    Без этого скачивание на сервере отвечает «Access denied … requires approval».
    """
    url = f"https://huggingface.co/{repo_id}/resolve/main/{urllib.parse.quote(path)}"
    headers = {"User-Agent": "UncensoredAI/1.0"}
    if token:
        headers["Authorization"] = f"Bearer {token}"

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **kw):
            return None     # редирект на CDN уже означает «можно», качать не нужно

    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(urllib.request.Request(url, headers=headers, method="HEAD"), timeout=timeout):
            return True, ""
    except urllib.error.HTTPError as e:
        if e.code in (301, 302, 303, 307, 308):
            return True, ""
        if e.code in (401, 403):
            return False, f"HTTP {e.code}"
        if e.code == 404:
            return False, "файл не найден"
        return None, f"HTTP {e.code}"
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        return None, str(e)


def model_info(ref, ctx=None, token=None, measure=True):
    """Полная карточка модели: формат, движок, размер весов, оценка нужных VRAM и диска."""
    repo_id = normalize_ref(ref)
    meta = _get(f"models/{urllib.parse.quote(repo_id)}", token)
    tags = [str(t) for t in (meta.get("tags") or [])]
    entries = _tree(repo_id, token)
    if not entries:
        # _tree глотает сбой HF (429, таймаут) и возвращает пустой список. Считать по нему
        # нельзя: модель без файлов выглядела как «не влезет даже самый лёгкий квант», и
        # этот ответ кешировался на полчаса
        raise RuntimeError(f"HuggingFace не отдал список файлов {repo_id} — повторите через минуту")
    files = [str(e.get("path")) for e in entries if e.get("type") == "file"]

    fmt = detect_format(repo_id, tags, files)
    engine = engine_for(fmt)
    weights = _loaded_bytes(entries)

    # Конфиг читаем до контекста: из него берётся и нативный максимум контекста, и
    # размер словаря для буфера логитов. У GGUF-репозитория своего конфига нет,
    # поэтому берём его у исходной модели, указанной в карточке как base_model
    own_cfg = _raw_config(repo_id, token)   # собственный конфиг: из него берём квантование
    cfg = _config_with_base(repo_id, meta, own_cfg, token)
    # нет конфига у предка — контекст называет сам HF: он читает его из заголовка GGUF
    ctx_max = model_max_ctx(cfg) or int((meta.get("gguf") or {}).get("context_length") or 0) or None
    asked = bool(ctx)
    ctx = int(ctx) if ctx else default_ctx(cfg, ctx_max, engine)
    if ctx_max:
        ctx = min(ctx, ctx_max)      # больше, чем умеет модель, движок всё равно не даст
    vocab = int(cfg.get("vocab_size") or 0)

    kv_gib = kv_cache_gib(cfg, ctx, engine)
    kv_known = kv_gib is not None

    def rough_kv(params):
        # конфиг недоступен (бывает, когда базовый репозиторий удалили) — считаем грубо:
        # у плотной модели с GQA KV-кэш это примерно 0.25 ГиБ на миллиард параметров при 32k
        return round(max(0.5, params * 0.25 * (ctx / DEFAULT_CTX) * KV_BYTES.get(engine, 2) / 2), 1)

    if not kv_known:
        params = detect_params(repo_id) or float((meta.get("gguf") or {}).get("total") or 0) / 1e9
        # грубая оценка не повод просить под кэш десятки гигабайт: контекст по умолчанию
        # урезаем до бюджета, больше человек задаст сам
        while params and not asked and ctx > DEFAULT_CTX and rough_kv(params) > KV_BUDGET_GIB:
            ctx = max(ctx // 2, DEFAULT_CTX)
        kv_gib = rough_kv(params) if params else None

    # GGUF-репозиторий — это набор квантов; рабочий вес задаёт выбранный, а не весь репозиторий
    moe = moe_profile(cfg)
    all_options = (_gguf_options(entries, ctx, kv_gib or 0.0, moe, vocab)
                   if fmt == "gguf" else [])
    options, low_only = _usable_quants(all_options)
    low_only = low_only and bool(all_options)  # у не-GGUF репозиториев квантов нет вовсе
    dropped = len(all_options) - len(options)
    chosen = _pick_gguf(options)
    if chosen:
        weights = int(chosen["weights_gib"] * GIB)

    weights_gib = round(weights / GIB, 1) if weights else 0.0
    if kv_gib is None:
        # неизвестно даже число параметров — остаётся вес. Квантам кэш тоже прибавляем:
        # по их цифрам деплой и подбирает сервер
        kv_gib = rough_kv(max(weights_gib, 1.0))
        for o in all_options:
            o["vram_gib"] = vram_estimate(o["weights_gib"], kv_gib, vocab)
    vram_gib = vram_estimate(weights_gib, kv_gib, vocab) if weights_gib else 0.0
    # Вторая оценка: эксперты в оперативке. Нужна и UI (показать выгоду), и подбору
    # сервера (одна карта вместо четырёх), и деплою (сколько слоёв выгружать).
    #
    # Считается ТОЛЬКО для llama.cpp: выгрузка — это его флаг --n-cpu-moe, а значит она
    # возможна лишь у GGUF. Раньше оценка выдавалась для любой MoE, и в карточке
    # safetensors-модели стояло «VRAM с экспертами в RAM: 12.9 ГиБ» вместе с галочкой,
    # которую можно было поставить. Обещание, которого vLLM выполнить не может: ровно
    # по нему модель на 335 ГиБ уехала на сервер с 96 ГиБ VRAM и упала по OOM. Движок
    # проверял это и раньше, но только в deploy.py — то есть уже после аренды.
    # measure=False — без чтения заголовков файла (список «для домашнего ПК»: там десятки
    # моделей сразу, и точная доля экспертов не стоит лишних секунд на каждую)
    if moe and chosen and engine == ENGINE_LLAMACPP and measure:
        moe = moe_for_file(moe, repo_id, chosen["path"], token)
        off = cpu_moe_estimate(moe, chosen["weights_gib"], kv_gib, vocab)
        if off:
            chosen["vram_cpu_moe_gib"], chosen["ram_gb"] = off["vram_gib"], off["ram_gb"]
        hs = host_share(moe)
        if hs:
            # n-gram таблица в RAM: на карте её нет ни у одного кванта (доля у квантов
            # одного репозитория близка — таблица лежит в одном и том же типе)
            for o in all_options:
                o["vram_gib"] = vram_estimate(round(o["weights_gib"] * (1 - hs), 1), kv_gib, vocab)
                o_off = cpu_moe_estimate(moe, o["weights_gib"], kv_gib, vocab)
                if o_off:
                    o["vram_cpu_moe_gib"], o["ram_gb"] = o_off["vram_gib"], o_off["ram_gb"]
            vram_gib = vram_estimate(round(weights_gib * (1 - hs), 1), kv_gib, vocab)
    offload = (cpu_moe_estimate(moe, weights_gib, kv_gib, vocab)
               if engine == ENGINE_LLAMACPP else None)
    # диск: веса + распакованный кэш загрузчика и система
    # (vLLM скачивает репозиторий целиком, вместе с дублями весов — считаем все файлы)
    on_disk = weights_gib if chosen else round(_weight_bytes(entries) / GIB, 1)
    disk_gb = int(on_disk * 1.15 + 20) if weights_gib else 60

    # Архитектура: из метаданных HF, а если он её не прочитал (шардированные сборки) — из
    # заголовка файла. Один раз и только при measure: список «для ПК» читает десятки моделей
    arch_name = str((meta.get("gguf") or {}).get("architecture") or "")
    if not arch_name and fmt == "gguf" and chosen and measure:
        arch_name = gguf_arch(repo_id, chosen["path"], token)
    strata = None
    if fmt == "gguf" and str(arch_name).lower() in STRATA_ARCHS and strata_quant_ok(chosen["path"] if chosen else ""):
        # размер — из самого файла; конфиг бывает от предка, а урезанные сборки (меньше
        # экспертов) от него отличаются
        size = gguf_size(repo_id, chosen["path"], token) if chosen and measure else {}
        strata = strata_recipe(arch_name, size.get("hidden") or _scalar(cfg.get("hidden_size")),
                               size.get("experts") or _first(cfg, _EXPERT_KEYS))
    no_llamacpp = ""
    if fmt == "gguf":
        no_llamacpp = readme_no_llamacpp(repo_id, token)
        missing = gguf_missing_keys(repo_id, chosen["path"], arch_name, token) if chosen else []
        tok = gguf_tokenizer(repo_id, chosen["path"], token) if chosen and measure else None
        if not no_llamacpp and tok and llamacpp_unknown("master", "", tok):
            no_llamacpp = f"llama.cpp пока не знает токенизатор «{tok[1]}» — даже в самой свежей версии"
        if not no_llamacpp and missing:
            no_llamacpp = (f"файл записан форком llama.cpp: в заголовке нет ключа "
                           f"{missing[0]}, без которого llama.cpp архитектуру «{arch_name}» не открывает")

    return {
        "repo_id": repo_id,
        "url": f"https://huggingface.co/{repo_id}",
        "format": fmt,
        "engine": engine,
        "quantization": detect_quant_arg(own_cfg),
        "precision": weight_precision(repo_id),
        "tool_parser": tool_parser_for(repo_id),
        "reasoning_parser": reasoning_parser_for(repo_id),
        "bpw": detect_bpw(repo_id),
        "params_b": detect_params(repo_id),
        "uncensored": bool(_UNCENSORED_RE.search(repo_id)),
        "gated": bool(meta.get("gated")),
        "gated_mode": str(meta.get("gated") or ""),   # auto — доступ сразу, manual — одобряет автор
        # архитектура из метаданных GGUF и знает ли её llama.cpp (None — не проверить)
        "arch": arch_name,
        **dict(zip(("arch_supported", "arch_near"),
                   gguf_arch_status(arch_name)
                   if fmt == "gguf" else (None, ""))),
        # описание модели говорит, что llama.cpp её не запускает (нужен другой движок)
        "no_llamacpp": no_llamacpp,
        # Strata поднимает эту архитектуру — деплой возьмёт его, если не выбран llama.cpp
        "strata": strata,
        "downloads": int(meta.get("downloads") or 0),
        "likes": int(meta.get("likes") or 0),
        "updated": (meta.get("lastModified") or "")[:10],
        "weights_gib": weights_gib,
        "file_count": len(files),
        "gguf_files": sorted(f for f in files if f.lower().endswith(".gguf")),
        "gguf_options": options,                       # кванты: имя, размер, оценка железа
        "gguf_file": chosen["path"] if chosen else "",  # что выбрано по умолчанию
        "gguf_dropped": dropped,                        # сколько квантов ниже Q4_K_M скрыто
        "gguf_low_only": low_only,                      # годных нет вообще — показываем как есть
        "ctx": ctx,
        "ctx_max": ctx_max,     # нативный потолок модели; None — в конфиге не нашлось
        "ctx_capped": bool(ctx_max and ctx < ctx_max),  # берём меньше, чем умеет модель
        "vocab": vocab,
        # ширина модели и общие ли эмбеддинги со выходом: по ним считается, сколько
        # весов llama.cpp держит в оперативке (таблица эмбеддингов), а не на карте
        "hidden": int(cfg.get("hidden_size") or cfg.get("n_embd") or 0),
        "tied_embd": bool(cfg.get("tie_word_embeddings")),
        # у глобальных слоёв своя, большая размерность голов (Gemma 4: 512 против 256):
        # буферы внимания у таких моделей растут с контекстом заметно быстрее кэша
        "kv_mixed_heads": bool(cfg.get("global_head_dim")
                               and cfg.get("global_head_dim") != cfg.get("head_dim")),
        # число слоёв: по нему локальный запуск считает -ngl при частичной выгрузке
        "layers": int(cfg.get("num_hidden_layers") or cfg.get("n_layer") or 0),
        "vram_gib": vram_gib,
        # накладные расходы движка отдельной цифрой: в UI они объясняют разницу между
        # «веса + KV» и итогом, и повторять формулу в JS не нужно
        "overhead_gib": round(vram_gib - weights_gib - kv_gib, 1) if weights_gib else 0.0,
        "moe": moe,                                     # эксперты: сколько их и какая доля веса
        "cpu_moe": offload,                             # во что обойдётся выгрузка в RAM
        "vram_cpu_moe_gib": offload["vram_gib"] if offload else None,
        "ram_gb": offload["ram_gb"] if offload else None,
        "kv_gib": kv_gib,
        "kv_known": kv_known,   # посчитан по конфигу, а не прикинут по размеру весов
        "disk_gb": disk_gb,
        "tags": [t for t in tags if not t.startswith(("license:", "region:", "arxiv:"))][:10],
    }
