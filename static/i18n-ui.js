'use strict';
// Английский перевод текстов страницы (index.html и app.js). Формат — см. static/i18n.js.
// Ключи — текстовые узлы DOM после схлопывания пробелов; фраза, разбитая тегами, — это
// несколько узлов, и на каждый заведена своя запись.
window.I18N_EN = window.I18N_EN || { exact: {}, patterns: [] };

Object.assign(window.I18N_EN.exact, {
  // ───────── шапка, режимы, вкладки ─────────
  'ТГ канал автора': 'Author\'s Telegram channel',
  'оформление': 'themes',
  'Арендовать сервер с видеокартой на Clore.ai': 'Rent a GPU server on Clore.ai',
  '☁ Сервер Clore': '☁ Clore server',
  'Показать, какие модели поднимутся на этом компьютере без аренды': 'Show which models will run on this computer without renting',
  '🖥 Мой ПК': '🖥 My PC',
  'Язык интерфейса': 'Interface language',
  'Открыть лог деплоя': 'Open the deploy log',
  'проверяю…': 'checking…',
  'Обновить состояние': 'Refresh status',
  '1 · Модель': '1 · Model',
  // ───────── пресет по умолчанию ─────────
  'Пресет по умолчанию': 'Default preset',
  'Модель и ограничения, которые ставятся одной кнопкой — здесь или запуском': 'The model and limits deployed with one button — here or by running',
  'без флагов. Ключи Clore, HF и вашего API берутся из вкладки «Настройки».': 'without flags. Clore, HF and your API keys come from the «Settings» tab.',
  'Квант (GGUF-файл)': 'Quant (GGUF file)',
  'Контекст': 'Context',
  'owner/name или ссылка HF': 'owner/name or HF link',
  'пусто = подберётся сам': 'empty = picked automatically',
  'пусто = по модели': 'empty = from the model',
  'эксперты в RAM': 'experts in RAM',
  'Только для MoE-моделей на llama.cpp: дешевле сервер, ниже скорость': 'MoE models on llama.cpp only: cheaper server, lower speed',
  'Взять текущий выбор': 'Take current selection',
  'Подставить модель, квант, контекст и фильтры серверов, выбранные сейчас на вкладках «Модель» и «Сервер»': 'Fill in the model, quant, context and server filters currently chosen on the «Model» and «Server» tabs',
  'Сохранить пресет': 'Save preset',
  'Развернуть пресет': 'Deploy preset',
  'Удалить пресет по умолчанию?': 'Delete the default preset?',
  'пресет удалён': 'preset deleted',
  'пресет сохранён — deploy.bat теперь ставит его': 'preset saved — deploy.bat now deploys it',
  'проверка пресета запущена': 'preset check started',
  'деплой пресета запущен — следите за логом': 'preset deploy started — watch the log',
  'сначала выберите модель на вкладке «Модель»': 'pick a model on the «Model» tab first',
  'в пресете не указана модель': 'the preset has no model',
  '«Цена ≤ $/ч» в пресете — число, например 0.5': 'The preset «Price ≤ $/h» must be a number, e.g. 0.5',
  '2 · Сервер': '2 · Server',
  '3 · Деплой': '3 · Deploy',
  '2 · Мой ПК': '2 · My PC',
  'Заказы': 'Orders',
  'Настройки': 'Settings',
  'Модель': 'Model',
  'Сервер': 'Server',
  'Деплой': 'Deploy',
  'Мой ПК': 'My PC',
  'Заказы →': 'Orders →',
  'Этапы': 'Steps',
  // пилюля статуса
  'нет ключа Clore': 'no Clore key',
  'Похоже на временную блокировку IP за частые запросы. Подождите и не нажимайте кнопки повторно':
    'Looks like a temporary IP block for too many requests. Wait and don\'t press the buttons again',
  'сервер не арендован': 'no server rented',

  // ───────── вкладка «Модель» ─────────
  'Своя ссылка на Hugging Face': 'Your own Hugging Face link',
  'Можно вставить полный URL репозитория или просто': 'Paste the full repository URL or just',
  '. Формат весов определяется автоматически: GGUF → llama.cpp, safetensors/AWQ/GPTQ/FP8 → vLLM.':
    '. The weight format is detected automatically: GGUF → llama.cpp, safetensors/AWQ/GPTQ/FP8 → vLLM.',
  'Что такое GGUF и не-GGUF, и что из этого выбирать': 'What GGUF and non-GGUF are, and which to choose',
  'Это два способа хранить веса модели, и за каждым стоит свой движок. Одну и ту же модель часто выкладывают в обоих форматах — тогда это не два разных пункта списка, а варианты одной записи: сначала выбирают модель, формат — уже под сервер.':
    'These are two ways to store model weights, and each comes with its own engine. The same model is often published in both formats — then they are not two different list entries but variants of one: you pick the model first, and the format to suit the server.',
  '— «не-GGUF»': '— "non-GGUF"',
  'Что это': 'What it is',
  'исходные веса от автора модели: тензоры как есть плюс': 'the original weights from the model author: tensors as is plus',
  'рядом': 'alongside',
  'формат llama.cpp: веса, конфиг и токенайзер в одном файле (или в шардах':
    'the llama.cpp format: weights, config and tokenizer in one file (or in shards',
  'Движок': 'Engine',
  'Точность': 'Precision',
  'bf16/fp16 — полный размер. Квантованные варианты (FP8, NVFP4, GPTQ, AWQ) выкладывают':
    'bf16/fp16 — full size. Quantized variants (FP8, NVFP4, GPTQ, AWQ) are published as',
  'отдельными репозиториями': 'separate repositories',
  'квантован сразу, и кванты лежат в одном репозитории — выбор появляется после «Выбрать»':
    'quantized from the start, and all quants live in one repository — the choice appears after "Select"',
  'Размер': 'Size',
  'Qwen3.8-Flash-Next в bf16 —': 'Qwen3.8-Flash-Next in bf16 —',
  'та же модель в Q4_K_XL —': 'the same model in Q4_K_XL —',
  'Где лежит': 'Where it lives',
  'только в VRAM и целиком. Не влезла — нужна ещё карта': 'only in VRAM and entirely. Doesn\'t fit — you need another card',
  'можно держать часть в обычной оперативке, считая её на CPU': 'part of it can be kept in regular RAM and computed on the CPU',
  'Скорость': 'Speed',
  'быстрее: батчинг, PagedAttention, параллельные запросы': 'faster: batching, PagedAttention, parallel requests',
  'медленнее, и тем сильнее, чем больше выгружено в RAM': 'slower, and the more is offloaded to RAM, the slower',
  'Карты': 'GPUs',
  'нужен Ampere и новее (CC ≥ 8.0)': 'needs Ampere or newer (CC ≥ 8.0)',
  'работает и на Pascal/Turing, просто медленно': 'also works on Pascal/Turing, just slowly',
  'Буквы в имени кванта.': 'Letters in the quant name.',
  '— квантован,': '— quantized,',
  '— бит на вес,': '— bits per weight,',
  '— k-quants (разная точность для разных тензоров),': '— k-quants (different precision for different tensors),',
  '— размер внутри схемы.': '— size within the scheme.',
  '— importance-aware, калибруются на данных.': '— importance-aware, calibrated on data.',
  '— без квантования. Для кода действует правило': '— not quantized. For code the rule is',
  'не ниже Q4_K_M': 'nothing below Q4_K_M',
  ': ниже модель начинает терять скобки и отступы, и такие кванты в список не попадают.':
    ': below that the model starts losing brackets and indentation, so such quants are not listed.',
  'Что формат меняет здесь:': 'What the format changes here:',
  'выгрузка экспертов MoE в оперативку (галочка на вкладке «Сервер») есть':
    'offloading MoE experts to RAM (the checkbox on the "Server" tab) is available',
  'только у GGUF': 'only for GGUF',
  '— у vLLM такого механизма нет;': '— vLLM has no such mechanism;',
  'старые карты показываются тоже только для GGUF: vLLM и TabbyAPI на них не стартуют;':
    'old GPUs are also shown only for GGUF: vLLM and TabbyAPI don\'t start on them;',
  'KV-кэш у llama.cpp в': 'llama.cpp keeps the KV cache in',
  '— 1 байт на токен против 2 у vLLM в fp16, то есть при том же контексте он вдвое меньше;':
    '— 1 byte per token versus 2 for vLLM in fp16, so at the same context it is half the size;',
  'FP8-сборки safetensors на Ampere работают через Marlin и медленнее, а NVFP4 требует Blackwell — для GGUF таких ограничений нет.':
    'FP8 safetensors builds run on Ampere via Marlin and are slower, and NVFP4 requires Blackwell — GGUF has no such restrictions.',
  'Коротко:': 'In short:',
  '— когда VRAM хватает и нужна скорость.': '— when there is enough VRAM and you need speed.',
  '— когда VRAM мало, а модель большая. У огромной MoE второй вариант почти всегда выгоднее по деньгам.':
    '— when VRAM is scarce and the model is big. For a huge MoE the second option is almost always cheaper.',
  'https://huggingface.co/owner/model-name или owner/model-name': 'https://huggingface.co/owner/model-name or owner/model-name',
  'Нативный контекст модели — сколько токенов она держит в одной сессии': 'Native context of the model — how many tokens it holds in one session',
  'Нативный контекст модели — потолок, а не обещание: сколько войдёт на деле, зависит от видеопамяти сервера (см. список серверов)': 'Native context of the model — a ceiling, not a promise: how much actually fits depends on the server VRAM (see the server list)',
  'контекст: не влезет': 'context: does not fit',
  'контекст: модель не влезет': 'context: the model does not fit',
  'после весов модели на кэш контекста не остаётся видеопамяти': 'after the model weights no VRAM is left for the context cache',
  'весь контекст модели помещается в видеопамять': 'the whole model context fits in VRAM',
  'контекст': 'context',
  'Контекст. По умолчанию берётся нативный из конфига модели (у Qwen3.8 — 262k, у GLM-5.3 и DeepSeek V4 — 1M), а урезается, только если KV-кэш на нём дороже 16 GiB. Изменение применяется сразу — VRAM и список серверов пересчитываются':
    'Context. By default the native one from the model config is used (262k for Qwen3.8, 1M for GLM-5.3 and DeepSeek V4); it is cut only if its KV cache would cost more than 16 GiB. Changes apply immediately — VRAM and the server list are recalculated',
  'Выбрать': 'Select',
  'Актуальные uncensored-модели': 'Current uncensored models',
  'Модели, где цензуру сносили агрессивнее всего: дообучением или хирургией по весам':
    'Models where censorship was removed most aggressively: by fine-tuning or weight surgery',
  '🔓 Модели без цензуры': '🔓 Uncensored models',
  'Небольшие модели для домашнего ПК — от ноутбука без видеокарты до одной карты на 24 ГБ. В режиме «Мой ПК» показаны только те, что запустятся на этой сборке':
    'Small models for a home PC — from a laptop without a GPU to a single 24 GB card. In "My PC" mode only those that will run on this machine are shown',
  '💻 Экономные': '💻 Budget',
  '🧩 Нишевые': '🧩 Niche',
  'Узкие модели, которые обгоняют фронтир: перевод, OCR, финансы, поиск по документам, речь, прогнозы, зрение':
    'Narrow models that beat the frontier: translation, OCR, finance, document search, speech, forecasting, vision',
  'Где узкая модель обгоняет GPT, Claude и Gemini или равна им за 1/10–1/100 цены: когда результат — не текст, когда нужна скорость на большом потоке и когда есть своя разметка. Группы с кнопкой «Выбрать» — чат-модели, их этот софт разворачивает как обычно; у остальных вместо кнопки написано, чем их запускают.':
    'Where a narrow model beats GPT, Claude and Gemini or matches them at 1/10–1/100 of the price: when the output is not text, when speed on a large stream matters and when you have your own labels. Groups with a «Pick» button are chat models that this app deploys as usual; the rest say what runs them instead of a button.',
  'Где узкие не нужны:': 'Where narrow models are not needed:',
  'право (в том числе российское — ценность КонсультантПлюс и Гаранта в базах), медицинские тексты, финансовая аналитика, налоги, агентный кодинг, математика, рукописный текст и голосовые агенты — там лучше общие модели. Цифры — из независимых лидербордов на 01.12.2026, часть — заявки авторов.':
    'law (including Russian law — the value of KonsultantPlus and Garant is in their databases), medical texts, financial analysis, taxes, agentic coding, math, handwriting and voice agents — general models are better there. Numbers come from independent leaderboards as of 01.12.2026, some are vendor claims.',
  'Запуск:': 'How to run:',
  'Отобранные вручную модели для написания кода: расцензуренные сборки плюс группа «Лучшие модели» — оригиналы с цензурой':
    'Hand-picked models for writing code: uncensored builds plus the "Best models" group — the censored originals',
  '★ Топ для кодинга': '★ Top for coding',
  'Сортировка по скачиваниям за всё время (downloadsAllTime)': 'Sorted by all-time downloads (downloadsAllTime)',
  'За всё время': 'All time',
  'Счётчик Hugging Face за последние 30 дней': 'Hugging Face counter for the last 30 days',
  'За месяц': 'Month',
  'Тренд Hugging Face среди моделей, обновлённых за 7 дней': 'Hugging Face trend among models updated in the last 7 days',
  'За неделю': 'Week',
  'Тренд Hugging Face среди моделей, обновлённых за 2 дня': 'Hugging Face trend among models updated in the last 2 days',
  'За день': 'Day',
  'Самые свежие по дате обновления': 'Most recent by update date',
  'Новые': 'New',
  'свой поисковый запрос по HF (пусто = сводка uncensored)': 'your own HF search query (empty = uncensored digest)',
  'любой формат': 'any format',
  'Искать': 'Search',
  '— модель целиком в VRAM, зато быстрее на большом контексте и на параллельных запросах':
    '— the whole model in VRAM, but faster on long context and parallel requests',
  ', квант Q4_K_M или Q5_K_M — если карта одна или экономите: веса вчетверо меньше, часть можно держать в оперативке':
    ', quant Q4_K_M or Q5_K_M — if you have one card or are saving money: weights are four times smaller, part can be kept in RAM',
  'чем GGUF отличается от не-GGUF — подробно →': 'how GGUF differs from non-GGUF — in detail →',
  // заметки под подборками (PERIOD_NOTE)
  'Небольшие модели для домашнего ПК, разложенные по объёму видеопамяти: от ноутбука без видеокарты до одной карты на 24 ГБ. У каждой базы — расцензуренная сборка и, где она есть, обычная от проверенного квантователя. Чем меньше модель, тем хуже она держит длинные задачи и вызовы инструментов — что от какого размера ждать, написано в группах.':
    'Small models for a home PC, grouped by video memory: from a laptop without a GPU to a single 24 GB card. Each base has an uncensored build and, where available, a regular one from a trusted quantizer. The smaller the model, the worse it handles long tasks and tool calls — what to expect from each size is written in the groups.',
  'В режиме «Мой ПК» показаны только модели, которые запустятся на этой сборке.':
    'In "My PC" mode only models that will run on this machine are shown.',
  'Модели, где цензуру сносили агрессивнее всего — дообучением либо хирургией по весам, с публичными замерами доли отказов. Абляция, на которой построен «Топ для кодинга», снимает большинство отказов, но не все. Это сборки одиночек: бенчмарки в карточках — замеры самих авторов.':
    'Models where censorship was removed most aggressively — by fine-tuning or weight surgery, with public refusal-rate measurements. The abliteration that "Top for coding" is built on removes most refusals, but not all. These are builds by individuals: the benchmarks in the cards are the authors\' own measurements.',
  'Ручная подборка моделей, которые реально пишут код (не рейтинг HF): счётчики ниже — живые, порядок — наша рекомендация. Все группы, кроме первой, — расцензуренные сборки; «Лучшие модели» в самом верху — оригиналы от лабораторий, с цензурой на месте.':
    'A hand-picked selection of models that actually write code (not an HF ranking): the counters below are live, the order is our recommendation. All groups except the first are uncensored builds; "Best models" at the very top are the originals from the labs, with censorship in place.',
  'поднимаются на vLLM и быстрее,': 'run on vLLM and are faster,',
  'дают выбор кванта под VRAM сервера.': 'let you pick a quant to fit the server\'s VRAM.',
  'Сортировка по скачиваниям за всё время (': 'Sorted by all-time downloads (',
  ') — точный счётчик Hugging Face.': ') — the exact Hugging Face counter.',
  'Сортировка по скачиваниям за последние 30 дней — точный счётчик Hugging Face.':
    'Sorted by downloads over the last 30 days — the exact Hugging Face counter.',
  'Недельных счётчиков Hugging Face не публикует: это рейтинг тренда среди моделей, обновлённых за 7 дней.':
    'Hugging Face doesn\'t publish weekly counters: this is the trending ranking among models updated in the last 7 days.',
  'Дневных счётчиков Hugging Face не публикует: это рейтинг тренда среди моделей, обновлённых за 2 дня.':
    'Hugging Face doesn\'t publish daily counters: this is the trending ranking among models updated in the last 2 days.',
  'Сортировка по дате последнего обновления репозитория.': 'Sorted by the repository\'s last update date.',
  'За такой срок обновлений не нашлось — показан тренд без ограничения по свежести.':
    'No updates found for this period — showing the trend without a freshness limit.',
  // поиск моделей
  'ищу на Hugging Face…': 'searching Hugging Face…',
  'ищу…': 'searching…',
  'в подборке нет моделей в этом формате — снимите фильтр по формату': 'no models in this format in the selection — remove the format filter',
  'ничего не нашлось — попробуйте другой запрос': 'nothing found — try a different query',
  'вставьте ссылку или выберите модель из списка': 'paste a link or pick a model from the list',
  'читаю репозиторий…': 'reading the repository…',
  'плохой ответ сервера': 'bad server response',
  '1 модель': '1 model',
  // выбор кванта и карточка модели
  'в репозитории нет квантов Q4_K_M и выше — для кода этого мало': 'the repository has no quants of Q4_K_M or higher — not enough for code',
  'все кванты репозитория пригодны для кода': 'all quants in the repository are fine for code',
  'Квант': 'Quant',
  'не похоже на uncensored': 'doesn\'t look uncensored',
  'нужен HF-токен': 'HF token required',
  'движок': 'engine',
  'веса (скачать)': 'weights (download)',
  'нужно VRAM': 'VRAM needed',
  'VRAM с экспертами в RAM': 'VRAM with experts in RAM',
  'нужно RAM для этого': 'RAM needed for that',
  'KV-кэш': 'KV cache',
  'KV-кэш (оценка)': 'KV cache (estimate)',
  'нужно диска': 'disk needed',
  'скачиваний': 'downloads',
  'KV посчитан по конфигу модели': 'KV computed from the model config',
  'Конфиг модели недоступен — KV прикинут по числу параметров': 'Model config unavailable — KV estimated from the parameter count',
  'но на памяти это не экономит': 'but it doesn\'t save memory',

  // ───────── вкладка «Мой ПК» ─────────
  'Этот компьютер': 'This computer',
  'Опросить железо заново': 'Detect hardware again',
  '⟳ определить заново': '⟳ detect again',
  'определяю железо…': 'detecting hardware…',
  'Определилось неверно? Поправьте вручную': 'Detected wrong? Correct it manually',
  'VRAM, ГиБ': 'VRAM, GiB',
  'RAM, ГиБ': 'RAM, GiB',
  'пусто = как определилось': 'empty = as detected',
  'Суммарный объём видеопамяти. Нужен, если карта не определилась (например, нет драйвера) или определилась не та':
    'Total video memory. Needed if the card wasn\'t detected (e.g. no driver) or the wrong one was detected',
  'Объём оперативки целиком. Резерв под систему вычтется сам': 'Total RAM. The system reserve is subtracted automatically',
  'Сохранить': 'Save',
  'Что поставится на этот ПК': 'What will run on this PC',
  'Проверяются GGUF-сборки из подборок: локально модель запускает llama.cpp — он умеет держать часть весов в оперативке. У MoE-моделей туда уезжают эксперты (на токен из них работают единицы, поэтому скорость остаётся сносной); у плотных — целые слои, и тогда каждый токен ждёт процессор. Квант и контекст подбираются сами: сначала лучший режим, потом самый длинный контекст, не короче 16k.':
    'GGUF builds from the selections are checked: locally the model runs on llama.cpp, which can keep part of the weights in RAM. For MoE models the experts go there (only a few of them work per token, so speed stays tolerable); for dense models whole layers go there, and then every token waits for the CPU. Quant and context are picked automatically: the best mode first, then the longest context, no shorter than 16k.',
  'Проверить подборки': 'Check the selections',
  'Запуск на этом ПК': 'Running on this PC',
  'Изоляция': 'Isolation',
  'Обычный (ограниченные права, ничего ставить не надо)': 'Standard (restricted rights, nothing to install)',
  'Docker (максимальная изоляция, нужен Docker Desktop)': 'Docker (maximum isolation, needs Docker Desktop)',
  'Остановить': 'Stop',
  'Как защищён запуск': 'How the launch is protected',
  'Сама модель кода не исполняет.': 'The model itself doesn\'t execute code.',
  'GGUF — это веса, а не программа: при загрузке из файла ничего не запускается (в отличие от старых .bin/.pt на pickle).':
    'GGUF is weights, not a program: nothing from the file runs when it is loaded (unlike old pickle-based .bin/.pt).',
  'Подмена при скачивании.': 'Tampering during download.',
  'llama.cpp берётся только из релизов ggml-org на GitHub, стабильная сборка, со сверкой SHA-256. Из репозитория модели скачиваются только .gguf выбранного кванта — со сверкой SHA-256 из Hugging Face и на зафиксированном коммите. Скрипты и прочие файлы репозитория не скачиваются никогда.':
    'llama.cpp is taken only from ggml-org releases on GitHub, a stable build, with SHA-256 verification. Only the .gguf files of the selected quant are downloaded from the model repository — verified against the SHA-256 from Hugging Face and pinned to a commit. Scripts and other repository files are never downloaded.',
  'Испорченный файл.': 'Corrupted file.',
  'До запуска заголовок GGUF разбирается здесь, со строгими границами: кривые длины, смещения и вложенные массивы — приёмы атак на загрузчик — отсекаются раньше, чем файл увидит llama.cpp.':
    'Before launch the GGUF header is parsed here with strict bounds: malformed lengths, offsets and nested arrays — the tricks used to attack the loader — are rejected before llama.cpp ever sees the file.',
  'Если всё же прорвалось.': 'If something still gets through.',
  'Ограниченный процесс работает с уровнем целостности Low: писать в ваши файлы, реестр и автозагрузку он не может. Он в Job Object, где запрещено запускать другие программы, трогать буфер обмена и рабочий стол; ключей и токенов в его окружении нет; слушает только 127.0.0.1 и требует ключ. Читать файлы он может — поэтому выход в интернет стоит перекрыть кнопкой ниже. Режим Docker — контейнер read-only, без привилегий, модель смонтирована только на чтение, образ ggml-org закреплён по digest; на Windows он живёт в отдельной виртуальной машине.':
    'The restricted process runs at Low integrity level: it cannot write to your files, the registry or autostart. It is in a Job Object that forbids launching other programs and touching the clipboard and desktop; there are no keys or tokens in its environment; it listens only on 127.0.0.1 and requires a key. It can read files — so it\'s worth blocking its internet access with the button below. Docker mode: a read-only container without privileges, the model mounted read-only, the ggml-org image pinned by digest; on Windows it lives in a separate virtual machine.',
  'Чего изоляция не покрывает.': 'What isolation doesn\'t cover.',
  'Ответов модели. Если OpenCode разрешено выполнять команды без подтверждения, вредную команду выполнит он сам — где бы ни работала модель, здесь или на Clore. Это настраивается в OpenCode (':
    'The model\'s answers. If OpenCode is allowed to run commands without confirmation, it will run a harmful command itself — wherever the model runs, here or on Clore. This is configured in OpenCode (',
  'Лог': 'Log',
  'Скачанные модели': 'Downloaded models',
  // карточка ПК
  'не найдена': 'not found',
  'видеокарта': 'GPU',
  'VRAM для модели': 'VRAM for the model',
  'VRAM для модели (задано вручную)': 'VRAM for the model (set manually)',
  'RAM для модели': 'RAM for the model',
  'RAM для модели (задано вручную)': 'RAM for the model (set manually)',
  'сборка llama.cpp': 'llama.cpp build',
  'свободно на диске': 'free on disk',
  'только процессор': 'CPU only',
  'Память общая для процессора и видеочипа: модели отдаётся около двух третей.':
    'Memory is shared between the CPU and the GPU: about two thirds goes to the model.',
  // отметки «влезет ли»
  '✓ влезет в видеокарту': '✓ fits in the GPU',
  '✓ эксперты в RAM': '✓ experts in RAM',
  '≈ часть в RAM, медленно': '≈ partly in RAM, slow',
  '≈ только процессор': '≈ CPU only',
  '✗ не влезет': '✗ won\'t fit',
  'для ПК нужен GGUF': 'PC needs GGUF',
  '? не проверить': '? can\'t check',
  'проверяю ПК…': 'checking PC…',
  'локально запускается llama.cpp — ищите GGUF-сборку этой модели': 'llama.cpp runs locally — look for a GGUF build of this model',
  'эксперты в RAM': 'experts in RAM',
  'часть слоёв в RAM': 'some layers in RAM',
  'процессор': 'CPU',
  'не влезет': 'won\'t fit',
  'На этом ПК': 'On this PC',
  'Поставить на этот ПК': 'Install on this PC',
  'квант': 'quant',
  'веса': 'weights',
  'где считается': 'where it runs',
  'VRAM / RAM, ГиБ': 'VRAM / RAM, GiB',
  'Контекст подбирается от поля «контекст» вниз, пока модель не влезет, но не ниже 16k.':
    'Context is reduced from the "context" field until the model fits, but not below 16k.',
  // проверка подборок
  'Целиком в видеокарте — быстро': 'Entirely in the GPU — fast',
  'С экспертами в оперативке — средне': 'With experts in RAM — moderate',
  'Часть слоёв в оперативке — медленно': 'Some layers in RAM — slow',
  'Только на процессоре — очень медленно': 'CPU only — very slow',
  'Не удалось проверить': 'Could not check',
  'Из подборки на этот ПК ничего не влезает.': 'Nothing from the selection fits on this PC.',
  // локальный запуск
  'обычный (ограниченные права)': 'standard (restricted rights)',
  'обычный (без изоляции)': 'standard (no isolation)',
  'Обычный (без изоляции: права ограничиваются только на Windows)': 'Standard (no isolation: rights are restricted only on Windows)',
  'Medium — понижение не сработало': 'Medium — lowering didn\'t work',
  'High — запущено от администратора!': 'High — running as administrator!',
  'недоступен': 'unavailable',
  'Сильнее изолирован: даже обход ограничений процесса оставит атакующего внутри виртуальной машины Docker.':
    'Stronger isolation: even escaping the process restrictions leaves the attacker inside the Docker virtual machine.',
  'Ставить ничего не нужно. Скорость полная. Файлы — в': 'Nothing to install. Full speed. Files are in',
  'Идёт установка': 'Installing',
  '— ход в логе ниже.': '— progress in the log below.',
  'Модель на этом ПК не запущена. Выберите модель на вкладке «Модель» — в карточке появится кнопка «Поставить на этот ПК».':
    'No model is running on this PC. Pick a model on the "Model" tab — an "Install on this PC" button will appear in its card.',
  'отвечает': 'responding',
  'загружается…': 'loading…',
  'состояние': 'status',
  'изоляция': 'isolation',
  'уровень целостности': 'integrity level',
  'да ✓': 'yes ✓',
  'нет!': 'no!',
  'в Job Object (без дочерних процессов)': 'in a Job Object (no child processes)',
  'закрыт ✓': 'blocked ✓',
  'открыт': 'open',
  'выход в интернет': 'internet access',
  'Замерить скорость': 'Measure speed',
  'Прописать в OpenCode': 'Add to OpenCode',
  'Создать команду claude-uncensored: Claude Code на этой модели. Обычный claude не меняется':
    'Create the claude-uncensored command: Claude Code on this model. The regular claude is unchanged',
  'Прописать модель в Claude Desktop (режим стороннего провайдера)': 'Add the model to Claude Desktop (third-party provider mode)',
  'Правило брандмауэра Windows: llama-server не сможет ничего отправить в интернет. Windows спросит права администратора':
    'A Windows Firewall rule: llama-server won\'t be able to send anything to the internet. Windows will ask for administrator rights',
  'Закрыть ему интернет': 'Block its internet',
  'гоняю…': 'running…',
  'замер не удался': 'measurement failed',
  'пишу…': 'writing…',
  'подтвердите запрос Windows — потом статус обновится': 'confirm the Windows prompt — the status will update afterwards',
  'Пока ничего. Каталог:': 'Nothing yet. Folder:',
  'Удалить': 'Delete',
  'идёт установка — удалять модели можно после неё': 'installation in progress — models can be deleted after it finishes',
  'удаляю…': 'deleting…',
  'модель на этом ПК готова': 'the model on this PC is ready',
  'сначала выберите модель': 'select a model first',
  'этот квант на этот ПК не влезает — выберите другой': 'this quant doesn\'t fit on this PC — choose another',
  'уже идёт установка — дождитесь её или остановите': 'an installation is already running — wait for it or stop it',
  'запускаю…': 'starting…',
  'установка началась — лог на вкладке «Мой ПК»': 'installation started — the log is on the "My PC" tab',
  'Прервать установку и остановить модель на этом ПК?': 'Abort the installation and stop the model on this PC?',
  'Остановить модель на этом ПК? Клиенты, которые к ней подключены, потеряют связь.':
    'Stop the model on this PC? Clients connected to it will lose the connection.',
  'останавливаю…': 'stopping…',
  'модель остановлена': 'model stopped',
  'установка прерывается — см. лог': 'installation is being aborted — see the log',
  'на этом ПК ничего не запущено': 'nothing is running on this PC',
  'сохраняю…': 'saving…',
  'поправка сохранена': 'correction saved',
  'железо опрошено заново': 'hardware detected again',

  // ───────── вкладка «Сервер» ─────────
  'Подбор сервера на Clore.ai': 'Choosing a server on Clore.ai',
  'Сначала выберите модель — требования к VRAM и диску подставятся сами.': 'Select a model first — the VRAM and disk requirements will be filled in automatically.',
  'Тип заказа': 'Order type',
  'spot (дешевле, могут перебить)': 'spot (cheaper, can be outbid)',
  'VRAM ≥ ГиБ': 'VRAM ≥ GiB',
  'Диск ≥ ГБ': 'Disk ≥ GB',
  'Цена ≤ $/ч': 'Price ≤ $/h',
  'пусто = любая': 'empty = any',
  'Поиск': 'Search',
  'Слова ищутся в названии карт, их количестве и id сервера — все сразу':
    'Words are matched against the GPU name, their count and the server id — all at once',
  'Сеть ≥ Mbps': 'Network ≥ Mbps',
  'Только для MoE-моделей на llama.cpp: эксперты лежат в обычной оперативке и считаются на CPU. Карта нужна в разы скромнее, но и скорость падает в разы — замерено 155 ток/с против 24 на одной и той же RTX 3090. Берите, когда модель иначе не влезает вообще':
    'Only for MoE models on llama.cpp: the experts sit in regular RAM and are computed on the CPU. The GPU can be many times smaller, but speed also drops many times — measured 155 tok/s versus 24 on the same RTX 3090. Use it when the model otherwise doesn\'t fit at all',
  'эксперты в RAM (дешевле сервер)': 'experts in RAM (cheaper server)',
  'Volta (V100), Turing, Pascal: vLLM и TabbyAPI на них не стартуют, llama.cpp работает медленно':
    'Volta (V100), Turing, Pascal: vLLM and TabbyAPI don\'t start on them, llama.cpp runs slowly',
  'показывать старые GPU': 'show old GPUs',
  'Весь контекст модели (например 262k), а не 131k, которыми ограничены Strata и «эксперты в RAM». Серверы, куда полный контекст не влезает, скрываются, а деплой ставит ровно его':
    'The whole model context (e.g. 262k) instead of the 131k that Strata and «experts in RAM» are limited to. Servers that cannot fit the full context are hidden, and the deploy sets exactly that',
  'только полный контекст': 'full context only',
  'полный контекст не влезает': 'full context does not fit',
  'Найти серверы': 'Find servers',
  'Цены — в долларах за час. Clore выставляет их за сутки и списывает с баланса в USDC, BTC или CLORE: валюта подбирается автоматически — та, что дешевле по курсу и на которой есть средства.':
    'Prices are in dollars per hour. Clore lists them per day and charges the balance in USDC, BTC or CLORE: the currency is chosen automatically — the one that is cheaper at the current rate and has funds.',
  'Карты старее Ampere скрыты: дешёвые 8× Tesla V100 выглядят выгодно, но Volta не умеет bfloat16 и FP8, а vLLM с версии V1 требует Ampere — заказ просто не поднимется.':
    'GPUs older than Ampere are hidden: cheap 8× Tesla V100 look like a bargain, but Volta can\'t do bfloat16 and FP8, and vLLM since V1 requires Ampere — the order simply won\'t start.',
  // список серверов
  'Скрыто фильтрами:': 'Hidden by filters:',
  'в чёрном списке': 'blacklisted',
  'дороже заданной цены': 'above the set price',
  'не хватает даже на час': 'can\'t afford even an hour',
  'мало VRAM': 'low VRAM',
  'мало оперативки': 'low RAM',
  'мало места на диске': 'low disk space',
  'медленная сеть': 'slow network',
  'не подходит под поиск': 'doesn\'t match the search',
  'низкая надёжность хоста': 'low host reliability',
  'старая архитектура GPU': 'old GPU architecture',
  'В чёрном списке': 'Blacklisted:',
  'сервер — не поднялись или качали вдвое медленнее заявленного.': 'server — failed to start or downloaded at half the advertised speed.',
  'серверов — не поднялись или качали вдвое медленнее заявленного.': 'servers — failed to start or downloaded at half the advertised speed.',
  'очистить список': 'clear the list',
  'Эксперты в оперативке: скорость определяет не карта, а пропускная способность RAM, поэтому порядок — по цене':
    'Experts in RAM: speed depends not on the GPU but on RAM bandwidth, so the order is by price',
  'за токен': 'per token',
  ', а не за час. Восьмиканальный EPYC обгоняет вдвое более дешёвый двухканальный десктоп.':
    ', not per hour. An eight-channel EPYC beats a dual-channel desktop that costs half as much.',
  'очистить': 'clear',
  '⚠ После поиска изменились квант, тип заказа или фильтры — список и цены устарели.':
    '⚠ The quant, order type or filters changed after the search — the list and prices are out of date.',
  'Обновить список': 'Refresh the list',
  'чёрный список очищен': 'blacklist cleared',
  'под запрос ничего не подошло — очистите поле «Поиск» или смягчите фильтры и нажмите «Найти серверы»':
    'nothing matches the query — clear the "Search" field or relax the filters and press "Find servers"',
  'подходящих серверов нет — ослабьте фильтры (VRAM, цена, сеть) или пополните баланс':
    'no suitable servers — relax the filters (VRAM, price, network) or top up the balance',
  'лучшая цена': 'best price',
  'Убрать': 'Remove',
  'В очередь': 'Add to queue',
  '«Цена ≤ $/ч» — число, например 0.5': '"Price ≤ $/h" must be a number, e.g. 0.5',
  'запрашиваю маркетплейс Clore…': 'querying the Clore marketplace…',

  // ───────── вкладка «Деплой» ─────────
  'Развернуть': 'Deploy',
  'Docker-образ': 'Docker image',
  'по умолчанию — под движок': 'default — matches the engine',
  'SSH-пароль': 'SSH password',
  'по умолчанию — случайный, в .env': 'default — random, stored in .env',
  'арендовать ещё один сервер': 'rent one more server',
  'Арендует все выбранные серверы сразу и ставит модель на каждом. Остаётся тот, где она поднялась первой, остальные отменяются; заметно отстающие по скорости скачивания — ещё по ходу. Аренда считается по фактическому времени, так что проигравшие стоят минуты':
    'Rents all selected servers at once and installs the model on each. The one where it comes up first is kept, the rest are cancelled; those clearly lagging in download speed are cancelled along the way. Rentals are billed for actual time, so the losers cost only minutes',
  'ставить параллельно на все выбранные — оставить самый быстрый': 'install in parallel on all selected — keep the fastest',
  'Проверить без аренды': 'Dry run without renting',
  'Арендовать и развернуть': 'Rent and deploy',
  'Clore списывает оплату с баланса по часам. Веса живут в контейнере: отмена заказа освобождает сервер и удаляет модель — следующий деплой качает её заново.':
    'Clore charges the balance by the hour. The weights live in the container: cancelling the order frees the server and deletes the model — the next deploy downloads it again.',
  'Текущий сервер': 'Current server',
  'Прописать провайдера в конфиг OpenCode и показать точный путь к файлу': 'Add the provider to the OpenCode config and show the exact file path',
  'Отменить заказ': 'Cancel order',
  'Остановить деплой': 'Stop deploy',
  'Останавливаю…': 'Stopping…',
  'Останавливаю… (отменяю арендованное)': 'Stopping… (cancelling rented servers)',
  // план
  'Шаг 1: выберите модель на вкладке «Модель».': 'Step 1: select a model on the "Model" tab.',
  'очередь аренды — пробую по порядку, пока один не поднимется:': 'rental queue — trying in order until one comes up:',
  '⚠ цены в очереди — с прошлого поиска, а фильтры с тех пор менялись': '⚠ queue prices are from the previous search, and the filters have changed since',
  'сервер не выбран — возьму самый выгодный из подходящих автоматически': 'no server selected — the best-value suitable one will be picked automatically',
  'тип заказа: on-demand · оплата: автоматически USDC, BTC или CLORE по курсу': 'order type: on-demand · payment: automatically USDC, BTC or CLORE at the current rate',
  'тип заказа: spot · оплата: автоматически USDC, BTC или CLORE по курсу': 'order type: spot · payment: automatically USDC, BTC or CLORE at the current rate',
  '«Цена ≤ $/ч» на вкладке «Сервер» — число, например 0.5': '"Price ≤ $/h" on the "Server" tab must be a number, e.g. 0.5',
  'проверка запущена': 'dry run started',
  'деплой запущен — следите за логом': 'deploy started — watch the log',
  'модель уже работает — новый сервер не арендован': 'the model is already running — no new server rented',
  'деплой остановлен': 'deploy stopped',
  '· нет связи с UI-сервером (app.py) — деплой больше не управляется отсюда. Если сервер был арендован, он оплачивается: перезапустите UI или выполните python stop.py':
    '· no connection to the UI server (app.py) — the deploy can no longer be controlled from here. If a server was rented, it is being billed: restart the UI or run python stop.py',
  'Остановить деплой? Заказы, которые он успел арендовать, будут отменены.': 'Stop the deploy? Orders it has already rented will be cancelled.',
  'останавливаю — если сервер уже арендован, деплой сам отменит его (см. лог)': 'stopping — if a server is already rented, the deploy will cancel it itself (see the log)',
  // текущий сервер
  'Идёт деплой — сервер появится здесь, как только будет арендован.': 'Deploy in progress — the server will appear here as soon as it is rented.',
  'Активного заказа нет.': 'No active order.',
  'заказ Clore': 'Clore order',
  'сервер': 'server',
  'онлайн': 'online',
  'поднимается': 'starting',
  'состояние API': 'API status',
  'Модель:': 'Model:',
  '· id в API:': '· API id:',
  'скопировано': 'copied',
  'Провайдер записан в': 'Provider written to',
  '. Перезапустите OpenCode и выберите провайдера «uncensored».': '. Restart OpenCode and select the "uncensored" provider.',
  'конфиг OpenCode обновлён': 'OpenCode config updated',
  'замер не удался — API не ответил': 'measurement failed — the API didn\'t respond',
  // Claude Code / Desktop
  'Готово.': 'Done.',
  'В терминале запускайте': 'In the terminal run',
  'вместо': 'instead of',
  '— Claude Code заработает на этой модели. Обычный': '— Claude Code will work on this model. The regular',
  'с вашей подпиской не изменился.': 'with your subscription is unchanged.',
  'Команда:': 'Command:',
  '. Сменили модель или сервер — нажмите кнопку ещё раз. Проверить, куда он ходит: команда':
    '. Changed the model or server — press the button again. To check where it connects: the command',
  'внутри Claude Code (строка Anthropic base URL).': 'inside Claude Code (the Anthropic base URL line).',
  'Anthropic не поддерживает Claude Code с не-Claude моделями: что-то может работать хуже — особенно у маленьких моделей вызовы инструментов.':
    'Anthropic doesn\'t support Claude Code with non-Claude models: some things may work worse — especially tool calls with small models.',
  'Claude Desktop настроен.': 'Claude Desktop is configured.',
  'Полностью закройте Claude Desktop': 'Fully close Claude Desktop',
  '— ☰ → File → Exit (крестик только сворачивает в трей) — и откройте снова.': '— ☰ → File → Exit (the close button only minimizes to the tray) — and open it again.',
  'Если он откроется на экране входа — выберите вход через стороннего провайдера, а не аккаунт Anthropic.':
    'If it opens on the sign-in screen, choose sign-in via a third-party provider, not an Anthropic account.',
  'Это отдельный режим Desktop со своей историей: чаты вашего аккаунта claude.ai там не видны. Вернуться к обычному Claude — выбрать вход через Anthropic на экране входа, или убрать настройку совсем кнопкой ниже. Desktop считает окно незнакомой модели равным 200 тыс. токенов — длинный разговор упрётся в реальный контекст модели ошибкой. Cowork требует включённой виртуализации Windows.':
    'This is a separate Desktop mode with its own history: chats from your claude.ai account are not visible there. To go back to regular Claude, choose sign-in via Anthropic on the sign-in screen, or remove the setup entirely with the button below. Desktop assumes an unknown model has a 200k-token window — a long conversation will hit the model\'s real context with an error. Cowork requires Windows virtualization to be enabled.',
  'Desktop принимает только модели с именем Claude, поэтому для него у модели второе имя —':
    'Desktop accepts only models named Claude, so for it the model has a second name —',
  ': так он считает её Sonnet 4.5. Это обход его проверки, Anthropic такое не поддерживает: часть функций (thinking, effort) может не работать, а обновление Desktop — сломать настройку.':
    ': this way it treats it as Sonnet 4.5. This works around its check and is not supported by Anthropic: some features (thinking, effort) may not work, and a Desktop update may break the setup.',
  'Адрес': 'Address',
  '· модель': '· model',
  '· файлы:': '· files:',
  'Убрать из Claude Desktop': 'Remove from Claude Desktop',
  'Настройка убрана — перезапустите Claude Desktop.': 'Setup removed — restart Claude Desktop.',
  'Нашей настройки там уже нет — перезапустите Claude Desktop.': 'Our setup is no longer there — restart Claude Desktop.',

  // ───────── заказы и кошельки ─────────
  'Мои заказы Clore': 'My Clore orders',
  '⟳ обновить': '⟳ refresh',
  'Кошельки': 'Wallets',
  'загружаю…': 'loading…',
  'активных заказов нет': 'no active orders',
  'порты ещё не проброшены': 'ports not forwarded yet',
  'Использовать': 'Use',
  'Отменить': 'Cancel',
  'идёт деплой — переключаться на другой заказ можно после него': 'deploy in progress — you can switch to another order after it finishes',
  'кошельков нет': 'no wallets',
  'деплой ещё не арендовал сервер — чтобы прервать его, нажмите «Остановить деплой»': 'the deploy hasn\'t rented a server yet — to abort it, press "Stop deploy"',
  'нет активного заказа': 'no active order',
  'отменяю…': 'cancelling…',

  // ───────── настройки ─────────
  'Ключи': 'Keys',
  'Сохраняются в локальный': 'Saved to the local',
  'рядом с проектом и наружу не отправляются (UI слушает только 127.0.0.1).': 'next to the project and never sent anywhere (the UI listens only on 127.0.0.1).',
  'API-ключ Clore.ai': 'Clore.ai API key',
  '— кабинет Clore → Settings → API': '— Clore dashboard → Settings → API',
  'оставьте пустым, чтобы не менять': 'leave empty to keep unchanged',
  'Ключ вашего API': 'Your API key',
  '— пароль к развёрнутой модели, придумайте любой': '— the password for the deployed model, make up any',
  'сгенерировать': 'generate',
  'Hugging Face токен (read)': 'Hugging Face token (read)',
  '— нужен для gated-репозиториев': '— needed for gated repositories',
  '— необязательно, отчёты о деплое': '— optional, deploy reports',
  'Не брать серверы': 'Exclude servers',
  '— подстроки имени хоста через запятую. Clore не сообщает страну до аренды, поэтому такой заказ создаётся и сразу отменяется, а деплой идёт к следующему кандидату':
    '— host name substrings, comma-separated. Clore doesn\'t reveal the country before renting, so such an order is created and cancelled right away, and the deploy moves on to the next candidate',
  'не задан': 'not set',
  'нечего сохранять': 'nothing to save',
  'настройки записаны в .env': 'settings written to .env',
  'обновлено': 'refreshed',
  'ключ сгенерирован — не забудьте «Сохранить»': 'key generated — don\'t forget to "Save"',
});

window.I18N_EN.patterns.push(
  // ───────── пресет по умолчанию ─────────
  [/^Пресет: сохранён(.*)$/, 'Preset: saved$1'],
  [/^Пресет: не сохранён — нажмите «Сохранить пресет»(.*)$/, 'Preset: not saved — press «Save preset»$1'],
  [/^Пресет: не задан — deploy\.bat возьмёт модель из \.env \(последнюю развёрнутую\)(.*)$/,
    'Preset: not set — deploy.bat will take the model from .env (the last deployed one)$1'],
  // ───────── навигация по этапам ─────────
  [/^↩ Вернуться: (.+)$/, '↩ Back to: $1'],
  [/^Далее: (.+) →$/, 'Next: $1 →'],
  [/^← (.+)$/, '← $1'],

  // ───────── шапка ─────────
  [/^Clore недоступен — пауза (\d+) с$/, 'Clore unavailable — pausing $1 s'],
  [/^модель онлайн · заказ (\d+)$/, 'model online · order $1'],
  [/^заказ (\d+) · API молчит$/, 'order $1 · API not responding'],
  [/^останавливаю деплой(.*) · (\d+) мин$/, 'stopping deploy$1 · $2 min'],
  [/^идёт деплой(.*) · (\d+) мин$/, 'deploy running$1 · $2 min'],
  [/^· идёт (\d+) мин (\d+) с$/, '· running $1 min $2 s'],

  // ───────── поля и плейсхолдеры ─────────
  [/^контекст \((\d+)\)$/, 'context ($1)'],
  [/^контекст ([\d.]+[kM]?)$/, 'context $1'],
  [/^контекст до ([\d.]+[kM]?)$/, 'context up to $1'],
  [/^контекст ≈([\d.]+[kM]?) из ([\d.]+[kM]?)$/, 'context ≈$1 of $2'],
  [/^контекст ([\d.]+[kM]?) — полный$/, 'context $1 — full'],
  [/^на этом сервере войдёт ≈([\d\s ]+) токенов из ([\d\s ]+): остальную видеопамять занимают веса\. Больше контекста — карта крупнее или квант поменьше$/,
    'this server fits ≈$1 of $2 tokens: model weights take the rest of the VRAM. For more context — a bigger card or a smaller quant'],
  [/^сохранён \((.+)\) — пусто = не менять$/, 'saved ($1) — empty = keep unchanged'],

  // ───────── ошибки-обёртки из app.js ─────────
  [/^нет ответа за (\d+) с$/, 'no response in $1 s'],
  [/^ошибка: (.+)\. Не нажимайте «Найти» повторно сразу: частые запросы продлевают блокировку Clore\.$/,
    'error: $1. Don\'t press "Find" again right away: frequent requests extend the Clore block.'],
  [/^ошибка: (.+)$/, 'error: $1'],
  [/^не получилось: (.+)$/, 'failed: $1'],
  [/^не удалось определить: (.+)$/, 'could not detect: $1'],
  [/^деплой не завершён: (.+)$/, 'deploy not completed: $1'],
  [/^модель готова: (.+)$/, 'model ready: $1'],
  [/^не запустилось: (.+)$/, 'failed to start: $1'],
  [/^сохранено: (.+)$/, 'saved: $1'],
  [/^OpenCode переключён на модель этого ПК: (.+)$/, 'OpenCode switched to this PC\'s model: $1'],

  // ───────── строка метрик модели (сегменты через « · ») ─────────
  [/^⬇ (\S+) за 30 дней · (.+)$/, '⬇ $1 in 30 days · $2'],
  [/^⬇ (\S+) за всё время · (.+)$/, '⬇ $1 all time · $2'],
  [/^🔥 тренд (\S+) · (.+)$/, '🔥 trending $1 · $2'],
  [/^♥ (\S+) · обновлён (.*)$/, '♥ $1 · updated $2'],
  [/^(.+?) · ⬇ (\S+) за 30 дней · (.+)$/, '$1 · ⬇ $2 in 30 days · $3'],
  [/^(\d+) (?:модель|модели|моделей)$/, '$1 models'],

  // ───────── кванты и карточка модели ─────────
  [/^1 квант ниже Q4_K_M скрыт: для кода не годятся$/, '1 quant below Q4_K_M hidden: not suitable for code'],
  [/^(\d+) (?:квант|кванта|квантов) ниже Q4_K_M скрыты?: для кода не годятся$/, '$1 quants below Q4_K_M hidden: not suitable for code'],
  [/^(.*) — ([\d.,]+) ГиБ, нужно ≈([\d.,]+) ГиБ VRAM \((\d+) частей\)$/, '$1 — $2 GiB, needs ≈$3 GiB VRAM ($4 parts)'],
  [/^(.*) — ([\d.,]+) ГиБ, нужно ≈([\d.,]+) ГиБ VRAM$/, '$1 — $2 GiB, needs ≈$3 GiB VRAM'],
  [/^([\d.,]+) ГиБ весов · нужно ≈([\d.,]+) ГиБ VRAM и ([\d.,]+) GB диска$/, '$1 GiB of weights · needs ≈$2 GiB VRAM and $3 GB of disk'],
  [/^контекст \(модель умеет (\S+)\)$/, 'context (model supports $1)'],
  [/^VRAM = веса \+ KV-кэш под выбранный контекст \+ ~([\d.,]+) GiB на буферы движка \(CUDA-контекст, графы и буфер логитов — словарь (\S+) токенов\)\. (.+); у llama\.cpp кэш в q8_0, у vLLM в fp16\. При подборе сервера к этой цифре добавляется 10% запаса\.$/,
    'VRAM = weights + KV cache for the selected context + ~$1 GiB for engine buffers (CUDA context, graphs and the logits buffer — vocabulary of $2 tokens). $3; llama.cpp keeps the cache in q8_0, vLLM in fp16. When choosing a server, a 10% margin is added to this figure.'],
  [/^VRAM = веса \+ KV-кэш под выбранный контекст \+ ~([\d.,]+) GiB на буферы движка \(CUDA-контекст, графы и буфер логитов\)\. (.+); у llama\.cpp кэш в q8_0, у vLLM в fp16\. При подборе сервера к этой цифре добавляется 10% запаса\.$/,
    'VRAM = weights + KV cache for the selected context + ~$1 GiB for engine buffers (CUDA context, graphs and the logits buffer). $2; llama.cpp keeps the cache in q8_0, vLLM in fp16. When choosing a server, a 10% margin is added to this figure.'],
  [/^Модель держит (\S+) контекста, по умолчанию берём (\S+): на полном KV-кэш занял бы (\S+) GiB VRAM\. Поднять — поле «контекст» выше, пересчитается сразу\.$/,
    'The model supports $1 of context; by default we use $2: at full context the KV cache would take $3 GiB of VRAM. To raise it, use the "context" field above — it recalculates immediately.'],
  [/^Это MoE: (\d+) экспертов, на токен работают (\d+)\. Поэтому их можно держать в обычной оперативке и считать на CPU: карта нужна в разы скромнее\. Но и скорость падает в разы — на одной и той же RTX 3090 замерено 155 ток\/с против 24 при полной выгрузке\. Это способ поднять модель, которая иначе не влезает вообще, а не способ сэкономить на той, что влезает\. Включается галочкой на вкладке «Сервер»\.$/,
    'This is MoE: $1 experts, $2 active per token. So they can be kept in regular RAM and computed on the CPU: the GPU can be many times smaller. But speed also drops many times — on the same RTX 3090 we measured 155 tok/s versus 24 with full offload. This is a way to run a model that otherwise doesn\'t fit at all, not a way to save money on one that fits. Enable it with the checkbox on the "Server" tab.'],
  [/^Это MoE: (\d+) экспертов, на токен работают (\d+) —$/, 'This is MoE: $1 experts, $2 active per token —'],
  [/^\. Разреженность сокращает вычисления, а не вес: какие эксперты понадобятся, заранее неизвестно, поэтому (.+) держит в VRAM всех\. Выгрузить их в оперативку умеет только llama\.cpp — то есть нужна GGUF-сборка этой же модели, там на карте останутся единицы гигабайт вместо ([\d.,]+)\.$/,
    '. Sparsity reduces compute, not weight: which experts will be needed is not known in advance, so $1 keeps all of them in VRAM. Only llama.cpp can offload them to RAM — so you need a GGUF build of the same model, then only a few gigabytes stay on the GPU instead of $2.'],

  // ───────── серверы ─────────
  [/^tensor-parallel (\d+) × pipeline-parallel (\d+): карты задействованы все, но pipeline медленнее$/,
    'tensor-parallel $1 × pipeline-parallel $2: all GPUs are used, but pipeline is slower'],
  [/^Баланс \$([\d.,]+): оплата списывается по часам, поэтому брать можно любой сервер — вопрос лишь в том, насколько хватит денег\. Скрыты только те, на которые не хватает и на час \(дороже$/,
    'Balance $$1: billing is hourly, so you can take any server — the only question is how long the money lasts. Hidden are only those you can\'t afford even for an hour (more than'],
  [/^(в чёрном списке|дороже заданной цены|не хватает даже на час|мало VRAM|мало оперативки|мало места на диске|медленная сеть|не подходит под поиск|низкая надёжность хоста|старая архитектура GPU) ·$/, '$1 ·'],
  [/^(в чёрном списке|дороже заданной цены|не хватает даже на час|мало VRAM|мало оперативки|мало места на диске|медленная сеть|не подходит под поиск|низкая надёжность хоста|старая архитектура GPU)\.$/, '$1.'],
  [/^По запросу «(.*)» —$/, 'For the query "$1" —'],
  [/^из (\d+) загруженных\.$/, 'of $1 loaded.'],
  [/^Очередь аренды \((\d+) из (\d+)\):$/, 'Rental queue ($1 of $2):'],
  [/^(.*)\. Беру по порядку: не поднялся первый — пробую следующий\.$/, '$1. Taking them in order: if the first one fails, I try the next.'],
  [/^Кнопка «В очередь» добавляет сервер в список аренды — можно выбрать до (\d+)\. Если первый не поднимется, деплой возьмёт второй и так далее\. Ничего не выбрано — сервер подберётся автоматически\.$/,
    'The "Add to queue" button adds a server to the rental list — you can pick up to $1. If the first one doesn\'t come up, the deploy takes the second, and so on. Nothing selected — a server is picked automatically.'],
  [/^⚠ В очереди (.+): VRAM меньше нужных ≈([\d.,]+) ГиБ для выбранного кванта — модель там, скорее всего, не поднимется\. Уберите его или выберите квант меньше\.$/,
    '⚠ Queued $1: less VRAM than the required ≈$2 GiB for the selected quant — the model will most likely not start there. Remove it or pick a smaller quant.'],
  [/^⚠ В очереди (.+): VRAM меньше нужных ≈([\d.,]+) ГиБ для выбранного кванта — модель там, скорее всего, не поднимется\. Уберите их или выберите квант меньше\.$/,
    '⚠ Queued $1: less VRAM than the required ≈$2 GiB for the selected quant — the model will most likely not start there. Remove them or pick a smaller quant.'],
  // мета-строка сервера: сегменты разбиты <b>/<span>, переводим по кускам
  [/^(.*)диск (\S+) GB · ↓(\d+) Mbps$/, '$1disk $2 GB · ↓$3 Mbps'],
  [/^(.*)диск (\S+) GB · ↓(\d+) Mbps · (.+)$/, '$1disk $2 GB · ↓$3 Mbps · $4'],
  [/^(· )?качать ~(\S+) ч · (.+)$/, '$1download ~$2 h · $3'],
  [/^(· )?макс\. аренда (\S+) ч · списание (.+)\/сутки( ·)?$/, '$1max rental $2 h · charge $3/day$4'],
  [/^(· )?макс\. аренда (\S+) ч( ·)?$/, '$1max rental $2 h$3'],
  [/^\(по истории ~(\d+)\)$/, '(history median ~$1)'],
  [/^(\d+)-канальная$/, '$1-channel'],
  [/^баланса хватит на ~(\S+) ч$/, 'balance lasts ~$1 h'],
  [/^надёжность хоста (\S+)% · рейтинг (\S+) \((\d+)\)$/, 'host reliability $1% · rating $2 ($3)'],
  [/^надёжность хоста (\S+)%$/, 'host reliability $1%'],
  [/^(\d+)-й в очереди$/, '#$1 in queue'],
  [/^нужно ≈([\d.,]+) ГиБ для выбранного кванта$/, 'needs ≈$1 GiB for the selected quant'],
  [/^сервер (\d+) убран из очереди$/, 'server $1 removed from queue'],
  [/^уже выбрано (\d+) серверов — больше Clore пробовать не станем$/, '$1 servers already selected — Clore won\'t try more than that'],
  [/^сервер (\d+) — (\d+)-й в очереди аренды$/, 'server $1 — #$2 in the rental queue'],
  [/^показаны (\d+) самых выгодных из (\d+) — уточните запрос в поле «Поиск»$/, 'showing the $1 best-value servers out of $2 — refine the query in the "Search" field'],
  [/^(\d+) с — (\S+) отвечает медленно, жду$/, '$1 s — $2 is responding slowly, waiting'],
  [/^запрашиваю маркетплейс (\S+)…$/, 'querying the $1 marketplace…'],
  [/^заказ ([A-Za-z]\S*)$/, '$1 order'],
  [/^☁ Сервер (\S+)$/, '☁ $1 server'],
  [/^Арендовать сервер с видеокартой на (\S+)$/, 'Rent a GPU server on $1'],

  // ───────── план деплоя ─────────
  [/^: нужно ≈([\d.,]+) GiB VRAM и ([\d.,]+) GB диска, качать ([\d.,]+) GiB\.$/, ': needs ≈$1 GiB VRAM and $2 GB of disk, download $3 GiB.'],
  [/^арендую все (\d+) сразу и ставлю параллельно — оставлю тот, где модель поднимется первой, остальные отменю:$/,
    'renting all $1 at once and installing in parallel — I\'ll keep the one where the model comes up first and cancel the rest:'],
  [/^сервер (\d+): (.+), \$([\d.]+)\/ч$/, 'server $1: $2, $$3/h'],
  [/^сервер (\d+): (.+)$/, 'server $1: $2'],
  [/^— мало VRAM для этого кванта \(нужно ≈([\d.,]+) ГиБ\)$/, '— not enough VRAM for this quant (needs ≈$1 GiB)'],
  [/^· (.+) → (.+) · контекст (\S+)$/, '· $1 → $2 · context $3'],
  [/^тип заказа: (.+) · оплата: автоматически USDC, BTC или CLORE по курсу$/, 'order type: $1 · payment: automatically USDC, BTC or CLORE at the current rate'],

  // ───────── текущий сервер, OpenCode, Claude ─────────
  [/^⚠ Остались заказы прерванной параллельной установки: (.+)\. Они оплачиваются — отмените их на вкладке «Заказы» \(или$/,
    '⚠ Orders left over from an interrupted parallel install: $1. They are being billed — cancel them on the "Orders" tab (or'],
  [/^⚠ Деплой оборвался в момент аренды сервера (.+): заказ мог создаться и оплачиваться\. Проверьте вкладку «Заказы» \(или$/,
    '⚠ The deploy was cut off while renting server $1: the order may have been created and is being billed. Check the "Orders" tab (or'],
  [/^и ещё (\d+) копии\. Перезапустите OpenCode и выберите провайдера «uncensored»\.$/,
    'and $1 more copies. Restart OpenCode and select the "uncensored" provider.'],
  [/^Модель «(.+)» прописана как сторонний провайдер \(конфигурация «(.+)»\)\. Осталось:$/,
    'The model "$1" is registered as a third-party provider (configuration "$2"). What\'s left:'],
  [/^(\d+) ток\/с$/, '$1 tok/s'],

  // ───────── заказы и кошельки ─────────
  [/^заказ (\d+)$/, 'order $1'],
  [/^· сервер (\S+)(.*)$/, '· server $1$2'],
  [/^(.*)\$([\d.]+)\/ч \((.+)\/сутки\)(.*) · потрачено (.+)$/, '$1$$2/h ($3/day)$4 · spent $5'],
  [/^(.*)\$([\d.]+)\/ч \((.+)\/сутки\)(.*)$/, '$1$$2/h ($3/day)$4'],
  [/^(.*)\$([\d.]+)\/ч(.*) · потрачено (.+)$/, '$1$$2/h$3 · spent $4'],
  [/^(.*) · потрачено (.+)$/, '$1 · spent $2'],
  [/^(.*)\((.+)\/сутки\)(.*)$/, '$1($2/day)$3'],
  [/^\$([\d.]+)\/ч$/, '$$1/h'],
  [/^переключено на заказ (\d+): (.*)контекст (\S+)$/, 'switched to order $1: $2context $3'],
  [/^(.*) · курс (.+) · депозит:$/, '$1 · rate $2 · deposit:'],
  [/^(.*) · депозит:$/, '$1 · deposit:'],
  [/^Всего на балансе ≈ \$([\d.,]+)$/, 'Total balance ≈ $$1'],
  [/^Отменить заказ (\d+)\? Это сервер идущего деплоя — деплой остановится\. Сервер освободится, скачанная модель будет удалена\.$/,
    'Cancel order $1? This is the server of the running deploy — the deploy will stop.\nThe server will be freed and the downloaded model deleted.'],
  [/^Отменить заказ (\d+)\? Сервер освободится, скачанная модель будет удалена\.$/,
    'Cancel order $1?\nThe server will be freed and the downloaded model deleted.'],
  [/^заказ (\d+) отменён$/, 'order $1 cancelled'],

  // ───────── мой ПК ─────────
  [/^проверяю, что влезет на этот ПК… осталось (\d+)$/, 'checking what fits on this PC… $1 left'],
  [/^Ещё 1 модель из подборки на этот ПК не влезут — скрыты\.$/, '1 more model from the selection won\'t fit on this PC — hidden.'],
  [/^Ещё (\d+) (?:модель|модели|моделей) из подборки на этот ПК не влезут — скрыты\.$/, '$1 more models from the selection won\'t fit on this PC — hidden.'],
  [/^Модели доступно ([\d.,]+) ГиБ VRAM и ([\d.,]+) ГиБ RAM — за вычетом занятого системой\. Контекст подбирается от поля «контекст» вниз, пока модель не влезет, но не ниже 16k\.$/,
    'The model has $1 GiB of VRAM and $2 GiB of RAM available — after what the system uses. Context is reduced from the "context" field until the model fits, but not below 16k.'],
  [/^([\d.,]+) из ([\d.,]+) ГиБ$/, '$1 of $2 GiB'],
  [/^процессор · (\d+) потоков$/, 'CPU · $1 threads'],
  [/^Резерв: ([\d.,]+) ГиБ видеопамяти — столько занято прямо сейчас \(рабочий стол, браузер\), и ([\d.,]+) ГиБ оперативки — системе и открытым программам\.$/,
    'Reserve: $1 GiB of video memory — that much is in use right now (desktop, browser), and $2 GiB of RAM — for the system and open programs.'],
  [/^проверено (\d+) из (\d+)$/, 'checked $1 of $2'],
  [/^(Целиком в видеокарте — быстро|С экспертами в оперативке — средне|Часть слоёв в оперативке — медленно|Только на процессоре — очень медленно|Не удалось проверить) · (\d+)$/, '$1 · $2'],
  [/^влезает (\d+) из (\d+) · ещё (\d+) слишком большие для этого ПК — скрыты$/, '$1 of $2 fit · $3 more are too big for this PC — hidden'],
  [/^влезает (\d+) из (\d+)$/, '$1 of $2 fit'],
  [/^Docker \(максимальная изоляция\) — (.+)$/, 'Docker (maximum isolation) — $1'],
  [/^контекст · (.*)$/, 'context · $1'],
  [/^· ключ (.+) \(полностью — в конфиг OpenCode кнопкой ниже\)$/, '· key $1 (the full key goes into the OpenCode config via the button below)'],
  [/^Скачать и запустить (\S+) (.+) — ([\d.,]+) ГиБ, (.+), контекст (\S+) Изоляция: (.+)$/,
    'Download and run $1\n$2 — $3 GiB, $4, context $5\nIsolation: $6'],
  [/^Удалить (.+) \(([\d.,]+) ГиБ\) с диска\?$/, 'Delete $1 ($2 GiB) from disk?'],
  [/^(.+) · ([\d.,]+) ГиБ$/, '$1 · $2 GiB'],
  [/^(.+) — ([\d.,]+) ГиБ$/, '$1 — $2 GiB'],
  [/^([\d.,]+) ГиБ$/, '$1 GiB'],
);

// Строка «база» в подборках: «Qwen3.5-4B (Qwen), плотная 4.7B, база от 2026-02 · ⬇ …».
// Она приходит с сервера, но собрана по шаблону — переводим её формулу, а имена моделей
// оставляем как есть (кроме пояснений по-русски внутри них).
window.I18N_EN.patterns.push([
  /^(.+?), (плотная|MoE) (.+?), (база|выпуск) от (.+)$/,
  (m, title, kind, size, when, rest) =>
    `${title.replace(/ в тернарных весах/g, ' in ternary weights')}, ` +
    `${kind === 'плотная' ? 'dense' : 'MoE'} ${size.replace(/ актив\.$/, ' active')
      .replace(/(\d+) эксперт(а|ов)?/g, '$1 experts')}, ` +
    `${when === 'база' ? 'base from' : 'released'} ${rest}`,
]);

// ───────── сортировка серверов и оценка скорости ─────────
Object.assign(window.I18N_EN.exact, {
  'Сортировка': 'Sort',
  'цена/скорость': 'price/speed',
  'цена ↑': 'price ↑',
  'лучшая цена/скорость': 'best price/speed',
  'скорость ?': 'speed ?',
  'Цена/скорость — сколько токенов в секунду даёт каждый доллар в час: свежая карта бывает в разы быстрее старой за те же деньги. Цена ↑ — просто дешевле сначала':
    'Price/speed — how many tokens per second each dollar per hour buys: a newer card can be several times faster than an old one for the same money. Price ↑ — simply cheapest first',
  'Оценка скорости генерации для выбранной модели и кванта: пропускная способность памяти карт / объём весов, читаемых на токен. Сверена с живыми замерами (±10%)':
    'Estimated generation speed for the selected model and quant: GPU memory bandwidth / weights read per token. Checked against real measurements (±10%)',
  'майнинговая карта (CMP): вычисления урезаны, реальная скорость может быть заметно ниже оценки':
    'mining card (CMP): compute is cut down, real speed may be well below the estimate',
});
window.I18N_EN.patterns.push(
  [/^≈(\d+) ток\/с$/, '≈$1 tok/s'],
  // «$1» здесь буквальный доллар, а не подстановка — поэтому функция, а не строка
  [/^([\d.]+) за \$1\/ч$/, (m, n) => `${n} per $1/h`],
);

// ───────── закрытые модели Hugging Face (карточка модели и план деплоя) ─────────
Object.assign(window.I18N_EN.exact, {
  'закрытая модель': 'gated model',
  '🔓 Модель закрытая, но ваш HF_TOKEN уже имеет к ней доступ.': '🔓 The model is gated, but your HF_TOKEN already has access to it.',
  '⚠ Модель закрытая: без принятия условий на Hugging Face она не скачается — ни на сервер, ни на этот ПК.':
    '⚠ This model is gated: it cannot be downloaded — neither to a server nor to this PC — until its terms are accepted on Hugging Face.',
  'Создайте токен с правом чтения (Read):': 'Create a token with Read access:',
  'Впишите его в поле HF_TOKEN на вкладке «Настройки» и сохраните.': 'Put it into the HF_TOKEN field on the "Settings" tab and save.',
  'Откройте': 'Open',
  'тем же аккаунтом и примите условия.': 'with the same account and accept the terms.',
  'Hugging Face не принял ваш HF_TOKEN — создайте новый (Read):': 'Hugging Face rejected your HF_TOKEN — create a new one (Read):',
  'Замените им HF_TOKEN на вкладке «Настройки».': 'Replace HF_TOKEN with it on the "Settings" tab.',
  'Убедитесь, что условия на': 'Make sure the terms on',
  'приняты этим же аккаунтом.': 'are accepted by the same account.',
  'и войдите в аккаунт Hugging Face, чей токен вписан в HF_TOKEN.': 'and sign in to the Hugging Face account whose token is in HF_TOKEN.',
  'Нажмите над списком файлов «Agree and access repository».': 'Click "Agree and access repository" above the file list.',
  'Нажмите над списком файлов «Agree and access repository» (или «Request access»).': 'Click "Agree and access repository" (or "Request access") above the file list.',
  'Доступ к этой модели одобряет её автор вручную — дождитесь письма от Hugging Face.': 'Access to this model is approved manually by its author — wait for an email from Hugging Face.',
  'Доступ выдаётся сразу после нажатия.': 'Access is granted right after the click.',
  'Проверить доступ снова': 'Check access again',
  '⚠ Модель закрытая, доступа у вашего HF_TOKEN нет — деплой остановится до аренды. Примите условия:':
    '⚠ The model is gated and your HF_TOKEN has no access — the deploy will stop before renting. Accept the terms:',
  '(подробности — в карточке на вкладке «Модель»).': '(details are in the card on the "Model" tab).',
});
window.I18N_EN.patterns.push(
  [/^Модель закрытая; проверить доступ сейчас не вышло \((.+)\)\. Перед арендой деплой проверит его ещё раз\.$/,
    'The model is gated; access could not be checked right now ($1). The deploy will check it again before renting.'],
);

// ───────── журнал аренд, сторож простоя, MTP ─────────
Object.assign(window.I18N_EN.exact, {
  'Журнал аренд': 'Rental log',
  'Что обещал прогноз и что вышло на деле, сколько стоила каждая аренда — в том числе серверы, которые так и не заработали. Хранится локально в':
    'What the estimate promised and what actually happened, what each rental cost — including servers that never came up. Stored locally in',
  'аренд пока не было': 'no rentals yet',
  'Отменять простаивающий сервер через, мин': 'Cancel an idle server after, min',
  '— если к модели столько минут никто не обращался, заказ отменяется, чтобы не платить за пустой сервер. Пусто — 60, 0 — не отменять. Работает, пока открыт этот UI или после deploy.bat (в фоне)':
    '— if nobody has used the model for this many minutes, the order is cancelled so you don\'t pay for an idle server. Empty — 60, 0 — never cancel. Works while this UI is open or after deploy.bat (in the background)',
  'Спекулятивное декодирование MTP': 'MTP speculative decoding',
  '— для моделей, в файле которых есть головы MTP (Qwen3.5+, GLM, DeepSeek): llama.cpp угадывает следующие токены и проверяет их за один проход. Замер на RTX 5090 (Qwen3.8-27B Q8): 51 → 92–128 ток/с, но контекст меньше — голове MTP нужна своя память (115k → 86k)':
    '— for models whose file contains MTP heads (Qwen3.5+, GLM, DeepSeek): llama.cpp guesses the next tokens and verifies them in one pass. Measured on an RTX 5090 (Qwen3.8-27B Q8): 51 → 92–128 tok/s, but less context — the MTP head needs its own memory (115k → 86k)',
  'включено (по умолчанию)': 'on (default)',
  'включено': 'on',
  'выключить — больше контекста': 'off — more context',
  'Черновик из повторов (ngram-mod)': 'Draft from repeats (ngram-mod)',
  '— когда агент переписывает файл из контекста, llama.cpp угадывает десятки токенов подряд. Замер на RTX 5090 (Qwen3.8-27B): правка файла 166 → 490 ток/с, на обычном тексте без изменений':
    '— when an agent rewrites a file that is already in context, llama.cpp guesses dozens of tokens in a row. Measured on an RTX 5090 (Qwen3.8-27B): file edits 166 → 490 tok/s, plain text unchanged',
  'выключить': 'off',
  'Сторож простоя выключен (настройка «Отменять простаивающий сервер через»): сервер оплачивается, пока вы его не отмените.':
    'The idle watchdog is off (setting "Cancel an idle server after"): the server is billed until you cancel it.',
  '✅ работает': '✅ running',
  '✅ работал': '✅ worked',
  '⏳ поднимается': '⏳ starting',
  '— закрыт': '— closed',
});
window.I18N_EN.patterns.push(
  [/^Сторож простоя: отменяет сервер после (\d+) мин без запросов(.*)$/, 'Idle watchdog: cancels the server after $1 min without requests$2'],
  [/^контекст ([\d.]+[kM]?) · измерено$/, 'context $1 · measured'],
  [/^контекст ([\d.]+[kM]?) \(измерено\)$/, 'context $1 (measured)'],
  [/^замер прошлой аренды такой же карты с этой моделью: (.*)$/, 'measured on a previous rental of the same card with this model: $1'],
  [/^Аренд:$/, 'Rentals:'],
  [/^, поднялись$/, ', came up'],
  [/^, не поднялись$/, ', failed'],
  [/^Потрачено ≈$/, 'Spent ≈'],
);

// ───────── движок Strata ─────────
Object.assign(window.I18N_EN.exact, {
  'Движок для Qwen3.8-Flash-Next': 'Engine for Qwen3.8-Flash-Next',
  '— Strata держит частых экспертов в видеопамяти и в ~4 раза быстрее llama.cpp; в карточке модели его можно переключить для одного деплоя':
    '— Strata keeps the frequent experts in VRAM and is ~4× faster than llama.cpp; you can switch it for one deploy in the model card',
  'Strata (по умолчанию)': 'Strata (default)',
  'всегда llama.cpp': 'always llama.cpp',
  '⚡ Strata — Flash-Next в 4 раза быстрее': '⚡ Strata — Flash-Next 4× faster',
  'новый движок': 'new engine',
});
window.I18N_EN.patterns.push(
  [/^⚡ Strata \(≈([\d.]+)× быстрее\)$/, '⚡ Strata (≈$1× faster)'],
  [/^нужно RAM \(лучше (\d+)\)$/, 'RAM needed (better $1)'],
  [/^нужно VRAM \(одна карта\)$/, 'VRAM needed (one card)'],
);
