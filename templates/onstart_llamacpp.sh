#!/bin/bash
# GGUF -> llama.cpp server (OpenAI-совместимый API на порту __PORT__)
# Нужен devel-образ CUDA: сервер собирается из исходников с поддержкой GPU.
# Параметры из env заказа Clore: MODEL_REPO, MODEL_NAME, API_KEY, HF_TOKEN, CTX, GGUF_FILE
exec > >(tee -a /root/deploy.log >/dev/null) 2>&1
export DEBIAN_FRONTEND=noninteractive
cd /root

MODEL_REPO="${MODEL_REPO:-__MODEL_REPO__}"
MODEL_NAME="${MODEL_NAME:-__MODEL_NAME__}"
API_KEY="${API_KEY:-__API_KEY__}"
CTX="${CTX:-__CTX__}"
GGUF_FILE="${GGUF_FILE:-__GGUF_FILE__}"
# Сколько слоёв MoE-экспертов оставить в оперативке. Считается в deploy.py под VRAM
# конкретного сервера и приезжает в env заказа; 0 — вся модель на карте.
N_CPU_MOE="${N_CPU_MOE:-__N_CPU_MOE__}"
PORT="__PORT__"
MODEL_DIR="/root/models/${MODEL_NAME}"

# Трассировку включаем только здесь: выше присваиваются ключи, и с set -x они
# попадали бы в /root/deploy.log, а оттуда — в лог деплоя на вашем ПК
set -x

__COMMON__

# если python3 уже есть в образе — отдаём прогресс с первой секунды
start_status
stage packages
check_gpus

# Какой llama.cpp ставить. Готовая сборка из релиза закреплена по номеру и контрольной
# сумме: «последняя» меняется по десять раз в сутки. Из исходников собираем тот же тег.
LLAMA_TAG="${LLAMA_TAG:-__LLAMA_TAG__}"
LLAMA_SHA256="${LLAMA_SHA256:-__LLAMA_SHA256__}"
LLAMA_BIN=/root/llama.cpp/build/bin

# Готовая сборка вместо компиляции. Сборка на хосте шла от 5 до 50 минут (на квоте 3.8 ядра)
# оплачиваемого времени и порой падала. Релизный архив llama.cpp с CUDA 12.8 несёт готовый
# машинный код для sm_86, sm_89 и sm_120 (RTX 30/40/50, A40, L40S, RTX PRO 6000). Для
# остальных карт в нём только PTX — его компиляция при первом запуске непредсказуема по
# времени, таким картам собираем сами. Библиотеки CUDA берутся из образа (12.8.1-devel).
llama_prebuilt() {
  local a url
  [ -n "${LLAMA_SHA256}" ] && [ "$(uname -m)" = x86_64 ] || return 1
  for a in ${CUDA_ARCH//;/ }; do
    case "$a" in 86|89|120) ;; *) echo "[setup] для sm_${a} готовой сборки нет — собираю"; return 1;; esac
  done
  url="https://github.com/ggml-org/llama.cpp/releases/download/${LLAMA_TAG}/llama-${LLAMA_TAG}-bin-ubuntu-cuda-12.8-x64.tar.gz"
  echo "[setup] скачиваю готовый llama.cpp ${LLAMA_TAG}"
  rm -rf /root/llama.cpp; mkdir -p "${LLAMA_BIN}"
  timeout 900 curl -fsSL --retry 3 --speed-limit 200000 --speed-time 60 -o /root/llama-prebuilt.tgz "$url" \
    || { echo "[setup] готовая сборка не скачалась"; return 1; }
  echo "${LLAMA_SHA256}  /root/llama-prebuilt.tgz" | sha256sum -c --status - \
    || { echo "[setup] контрольная сумма готовой сборки не сошлась — собираю сам"; rm -f /root/llama-prebuilt.tgz; return 1; }
  tar -xzf /root/llama-prebuilt.tgz -C "${LLAMA_BIN}" --strip-components=1 || return 1
  rm -f /root/llama-prebuilt.tgz
  # Бэкенд CUDA в релизной сборке грузится молча: не загрузился — сервер тихо считает на
  # процессоре. Карта должна быть в списке устройств, иначе собираем сами
  if ! "${LLAMA_BIN}/llama-server" --list-devices 2>&1 | grep -q "CUDA0"; then
    echo "[setup] готовая сборка не видит карту: $("${LLAMA_BIN}/llama-server" --list-devices 2>&1 | tail -n 3 | tr '\n' ' ')"
    return 1
  fi
  "${LLAMA_BIN}/llama-server" --help 2>&1 | grep -q -- "--fit" || { echo "[setup] в готовой сборке нет --fit"; return 1; }
  echo "[setup] llama.cpp ${LLAMA_TAG}: готовая сборка, компилировать не нужно"
}

llama_build() {
  # компилятор и cmake нужны только здесь — с готовой сборкой их не ставим вовсе
  apt_retry install -y -qq cmake build-essential libcurl4-openssl-dev \
    || { echo "[setup] ОШИБКА: не удалось установить пакеты для сборки"; exit 1; }
  need cmake
  export PATH="/usr/local/cuda/bin:${PATH}"
  CUDACXX="$(command -v nvcc || true)"
  [ -n "${CUDACXX}" ] || { echo "[setup] ОШИБКА: в образе нет nvcc — нужен devel-образ CUDA"; exit 1; }
  export CUDACXX
  echo "[setup] собираю llama.cpp ${LLAMA_TAG} под архитектуры: ${CUDA_ARCH}"
  local ref="${LLAMA_TAG}"
  [ "${ref}" = master ] && ref=""
  git_clone_retry https://github.com/ggml-org/llama.cpp /root/llama.cpp "${ref}" \
    || { echo "[setup] ОШИБКА: исходники llama.cpp недоступны"; exit 1; }
  cmake -S /root/llama.cpp -B /root/llama.cpp/build \
    -DGGML_CUDA=ON -DLLAMA_CURL=ON -DCMAKE_BUILD_TYPE=Release \
    -DCMAKE_CUDA_COMPILER="${CUDACXX}" \
    -DCMAKE_CUDA_ARCHITECTURES="${CUDA_ARCH}" \
    || { echo "[setup] ОШИБКА: cmake не сконфигурировал сборку"; exit 1; }
  cmake --build /root/llama.cpp/build --config Release -j"$(nproc)" --target llama-server \
    || { echo "[setup] ОШИБКА: llama-server не собрался"; exit 1; }
}

if [ ! -f /root/.setup_done ]; then
  install_base git curl python3 python3-pip pciutils libgomp1 ca-certificates
  install_hf
  need git pip3
  start_status
  stage download

  mkdir -p "${MODEL_DIR}"
  ( set +x; export HF_TOKEN="${HF_TOKEN}"; export HF_HUB_ENABLE_HF_TRANSFER=1; export HF_XET_HIGH_PERFORMANCE=1
    if [ -n "${GGUF_FILE}" ]; then
      # У шардированных GGUF качаем все части: file-00001-of-00005 -> file-[0-9]…-of-00005.
      # Раньше маска была «file*.gguf» — и у «…-Q8_0-00001-of-00005» она цепляла соседнюю
      # сборку «…-Q8_0-MTP-00001-of-00005»: качались обе, 350 ГиБ вместо 175.
      if [[ "${GGUF_FILE}" =~ ^(.*)-([0-9]+)-of-([0-9]+)\.gguf$ ]]; then
        DIG=$(printf '[0-9]%.0s' $(seq ${#BASH_REMATCH[2]}))
        PATTERN="${BASH_REMATCH[1]}-${DIG}-of-${BASH_REMATCH[3]}.gguf"
      else
        PATTERN="${GGUF_FILE}"
      fi
      hf_download "${MODEL_REPO}" --include "${PATTERN}" --local-dir "${MODEL_DIR}" >> /root/download.log 2>&1
    else
      hf_download "${MODEL_REPO}" --local-dir "${MODEL_DIR}" >> /root/download.log 2>&1
    fi
    touch /root/.download_done
    # веса на месте, а движок ещё собирается — пусть это будет видно, а не «100%»
    [ -f /root/.build_done ] || [ "$(cat /root/.stage 2>/dev/null)" != download ] || stage build ) &
  DLPID=$!

  # onstart выполняется не из login-шелла, поэтому /usr/local/cuda/bin в PATH не попадает
  # и cmake не находит nvcc: «No CMAKE_CUDA_COMPILER could be found»
  fix_cuda_compat

  # llama.cpp по умолчанию собирается под -arch=native, но внутри контейнера nvcc
  # не всегда видит карту и молча берёт запасную архитектуру — бинарь получается
  # либо нерабочим, либо медленным из-за JIT. Спрашиваем compute capability у драйвера.
  CUDA_ARCH="$(nvidia-smi --query-gpu=compute_cap --format=csv,noheader 2>/dev/null \
    | tr -d ' .' | sort -u | paste -sd';')"
  [ -n "${CUDA_ARCH}" ] || CUDA_ARCH="80;86;89;90"

  llama_prebuilt || llama_build
  touch /root/.build_done
  wait $DLPID
  [ -f /root/.download_done ] || { echo "[setup] ОШИБКА: веса не скачались, движок не запускаю"; exit 1; }
  touch /root/.setup_done
fi

fix_cuda_compat

# Грузим именно выбранный квант. Раньше тут был «первый по алфавиту .gguf в каталоге»,
# и если маска --include затягивала соседний файл или в каталоге оставалось что-то
# от прошлого прогона, движок молча поднимал не ту модель.
GGUF="${MODEL_DIR}/${GGUF_FILE}"
if [ -z "${GGUF_FILE}" ] || [ ! -f "${GGUF}" ]; then
  GGUF=$(find "${MODEL_DIR}" -name '*.gguf' ! -name 'mmproj*' ! -name '*imatrix*' | sort | head -n1)
  echo "[setup] выбранный файл не найден, беру ${GGUF}"
fi
[ -n "${GGUF}" ] && [ -f "${GGUF}" ] || { echo "[setup] ОШИБКА: не нашёл ни одного .gguf в ${MODEL_DIR}"; exit 1; }
# У MoE-модели на каждый токен работает лишь малая часть экспертов, поэтому их можно
# держать в обычной RAM и считать на CPU. Замерено на RTX 3090: 155 ток/с против 24 при
# полной выгрузке — это способ поднять модель, которая иначе не влезает, а не ускорение.
# Флаг --n-cpu-moe есть не во всех сборках, поэтому для старых остаётся запасной путь
# через --override-tensor с явным перечислением слоёв.
MOE_ARG=""
HAS_FIT=""
/root/llama.cpp/build/bin/llama-server --help 2>&1 | grep -q -- "--fit" && HAS_FIT=1
if [ -n "${N_CPU_MOE}" ] && [ "${N_CPU_MOE}" -gt 0 ] 2>/dev/null && [ -n "${HAS_FIT}" ]; then
  # Сборка с подбором (--fit) сама уводит экспертов в RAM ровно столько, сколько не
  # влезает, — по настоящим размерам тензоров, кэша и буферов. Наш расчёт числа слоёв
  # приблизительный: с ним GLM-5.3 падал по OOM и на 16, и на 24 ГБ видеопамяти.
  echo "[setup] эксперты, которые не влезут в видеопамять, llama.cpp уведёт в оперативку сам (--fit)"
elif [ -n "${N_CPU_MOE}" ] && [ "${N_CPU_MOE}" -gt 0 ] 2>/dev/null; then
  if /root/llama.cpp/build/bin/llama-server --help 2>&1 | grep -q -- "--n-cpu-moe"; then
    MOE_ARG="--n-cpu-moe ${N_CPU_MOE}"
  else
    LAYERS=$(seq 0 $((N_CPU_MOE - 1)) | paste -sd'|')
    MOE_ARG="--override-tensor blk\.(${LAYERS})\.ffn_(up|down|gate)_exps\.weight=CPU"
    echo "[setup] эта сборка не знает --n-cpu-moe, беру --override-tensor"
  fi
  echo "[setup] эксперты первых ${N_CPU_MOE} слоёв остаются в оперативке"
fi

# Сколько слоёв держать на картах. Раньше всегда было -ngl 999 — и оно отключало
# встроенный подбор llama.cpp (--fit): на 8× RTX PRO 5000 веса GLM-5.3 Q8 влезли, а
# буферам вычислений (4 ГиБ на карту) места не хватило, и движок упал. Без -ngl он
# сам раскладывает слои с учётом буферов и кэша, а при нехватке переносит часть
# экспертов в RAM: медленнее, но модель поднимается. Без подбора (старая сборка или
# явная выгрузка через --override-tensor) остаётся -ngl 999.
NGL_ARG=""
if [ -n "${MOE_ARG}" ] || [ -z "${HAS_FIT}" ]; then
  NGL_ARG="-ngl 999"
fi

# Эксперты в RAM: промпт считается на карте, и на каждую порцию (-ub, по умолчанию 512
# токенов) веса экспертов заново едут по PCIe. Порция в 4096 возит их в восемь раз реже.
# Замер (RTX 5090, GLM-5.3-Flash UD-IQ2_XXS, 95 ГиБ): промпт 8k — 138 → 612 ток/с (59 → 14 с),
# генерация 19 → 20. Буфер вычислений растёт на 1–2 ГиБ — его учитывает подбор --fit.
BATCH_ARG=""
if [ -n "${N_CPU_MOE}" ] && [ "${N_CPU_MOE}" -gt 0 ] 2>/dev/null; then
  BATCH_ARG="-b 4096 -ub 4096"
fi

# Один слот на весь контекст, вытесненные диалоги — в оперативку (--cache-ram).
# Было 4 слота на общем пуле (--kv-unified): пул в CTX токенов делился между ними, и
# когда OpenCode слал разом сжатие сессии (61 тыс.) и подзадачу (40 тыс.) при пуле в
# 102 тыс., движок отказывал всем запросам «Context size has been exceeded». С одним
# слотом одновременные запросы встают в очередь, и каждому доступен весь контекст, а
# диалог, вытесненный другим, восстанавливается из RAM, а не читается заново.
# В RAM-кэш — не больше четверти свободной памяти, чтобы не мешать экспертам MoE.
SLOT_ARG="--parallel 1"
if /root/llama.cpp/build/bin/llama-server --help 2>&1 | grep -q -- "--cache-ram"; then
  AVAIL_MIB=$(awk '/MemAvailable/ {print int($2/1024)}' /proc/meminfo 2>/dev/null)
  CRAM=$(( ${AVAIL_MIB:-32768} / 4 )); [ "${CRAM}" -gt 65536 ] && CRAM=65536
  # эксперты в оперативке: память нужна им, кэш диалогов — по минимуму
  if [ -n "${N_CPU_MOE}" ] && [ "${N_CPU_MOE}" -gt 0 ] 2>/dev/null && [ "${CRAM}" -gt 8192 ]; then
    CRAM=8192
  fi
  SLOT_ARG="--parallel 1 --cache-ram ${CRAM}"
fi

# Сколько потоков. llama.cpp берёт число физических ядер хоста, а контейнеру часто выдана
# только доля процессора (лимит cgroup): 64 потока на квоте в 61 ядро — и на каждом слое
# все ждут притормозенный поток. С экспертами в RAM чтение памяти насыщается раньше, чем
# кончаются ядра, и лишние потоки только толкаются. Замер (GLM-5.3 Flash Q4, 1× RTX PRO
# 4000, квота 61 ядро EPYC 7B13): 64 потока — 7.4 ток/с, 60 — 7.6, 32 — 8.2, 24 — 8.3,
# 16 — 8.1; обработка промпта от числа потоков не зависит (~75 ток/с).
THREAD_ARG=""
QUOTA=$(awk '$1 != "max" && $2 > 0 {print int($1 / $2)}' /sys/fs/cgroup/cpu.max 2>/dev/null)
if [ -z "${QUOTA}" ] && [ -r /sys/fs/cgroup/cpu/cpu.cfs_quota_us ]; then
  QUOTA=$(awk -v p="$(cat /sys/fs/cgroup/cpu/cpu.cfs_period_us 2>/dev/null)" '$1 > 0 && p > 0 {print int($1 / p)}' /sys/fs/cgroup/cpu/cpu.cfs_quota_us)
fi
PHYS=$(lscpu -p=CORE,SOCKET 2>/dev/null | grep -v '^#' | sort -u | wc -l)
[ "${PHYS:-0}" -gt 0 ] || PHYS=$(nproc)
CORES=${PHYS}
if [ -n "${QUOTA}" ] && [ "${QUOTA}" -ge 1 ] && [ "${QUOTA}" -lt "${PHYS}" ]; then
  CORES=${QUOTA}
fi
T=""
if [ -n "${N_CPU_MOE}" ] && [ "${N_CPU_MOE}" -gt 0 ] 2>/dev/null && [ "${CORES}" -ge 8 ]; then
  T=$(( CORES / 2 ))                                    # эксперты в RAM: половины хватает
elif [ "${CORES}" -lt "${PHYS}" ]; then
  T=$(( CORES > 2 ? CORES - 1 : CORES ))                # квота меньше ядер хоста
fi
if [ -n "${T}" ]; then
  THREAD_ARG="-t ${T}"
  echo "[setup] процессору доступно ${CORES} ядер из ${PHYS} — движок работает в ${T} потоков"
fi

# Контекст. Нативный (CTX_AUTO=1) подбирает сам llama.cpp: с -c 0 и --fit он берёт
# наибольший, при котором всё влезает в видеопамять, — по настоящим размерам буферов, а
# не по оценке деплоя. Оценка до аренды осторожная: Qwen3.8-27B Q8 на RTX 5090D по ней
# получал 4096, подбор дал 101888 при тех же 52 ток/с. Меньше CTX_MIN подбор не опускает —
# дальше он начинает уводить слои в RAM. Без --fit остаётся оценка деплоя (CTX).
CTX_ARG="-c ${CTX}"
if [ "${CTX_AUTO}" = "1" ] && [ -n "${HAS_FIT}" ] && [ -z "${MOE_ARG}" ]; then
  CTX_ARG="-c 0 --fit-ctx ${CTX_MIN:-32768}"
  echo "[setup] контекст подберёт llama.cpp: наибольший, который влезет в видеопамять"
fi

# MTP: в файле модели есть головы, предсказывающие следующие токены (Qwen3.5+, GLM, DeepSeek).
# llama.cpp сам строит из них черновик и проверяет его основной моделью за один проход —
# генерация быстрее без отдельной черновой модели. Решение «есть ли головы» принимает
# деплой по заголовку GGUF (MTP=1). Кэш черновика по умолчанию f16 — ставим q8_0, как у
# основного. С экспертами в RAM не включаем: черновику MoE-модели тоже нужны эксперты.
#
# Черновик из повторов (ngram-mod): когда агент переписывает файл, который уже есть в
# контексте, он угадывает десятки токенов подряд. Памяти почти не берёт (~16 МБ). Замер
# (RTX 5090): Qwen3.8-27B Q6_K с MTP — правка файла 166 → 455 ток/с, через вызов инструмента
# 166 → 490, код 147 → 179; без MTP — правка 64 → 330, код и текст без изменений;
# Qwen3.6-35B-A3B — правка 436 → 803, текст 284 → 265. Тоже только без экспертов в RAM.
# SPEC_NGRAM=0 — выключить.
SPEC_ARG=""
SPEC_TYPE=""
ALL_ON_GPU=""
[ -z "${MOE_ARG}" ] && { [ -z "${N_CPU_MOE}" ] || [ "${N_CPU_MOE}" = 0 ]; } && ALL_ON_GPU=1
LLAMA_HELP="$("${LLAMA_BIN}/llama-server" --help 2>&1)"
if [ "${MTP:-0}" = "1" ] && [ -n "${ALL_ON_GPU}" ] && grep -q "draft-mtp" <<< "${LLAMA_HELP}"; then
  SPEC_TYPE="draft-mtp"
fi
if [ "${SPEC_NGRAM:-1}" != 0 ] && [ -n "${ALL_ON_GPU}" ] && grep -q "ngram-mod" <<< "${LLAMA_HELP}"; then
  SPEC_TYPE="${SPEC_TYPE:+${SPEC_TYPE},}ngram-mod"
fi
case "${SPEC_TYPE}" in
  draft-mtp*)
    SPEC_ARG="--spec-type ${SPEC_TYPE} --spec-draft-n-max ${MTP_N:-3} -ctkd q8_0 -ctvd q8_0"
    echo "[setup] в модели есть головы MTP — включаю спекулятивное декодирование (${SPEC_TYPE}, n=${MTP_N:-3})" ;;
  ngram-mod)
    SPEC_ARG="--spec-type ngram-mod"
    echo "[setup] включаю черновик из повторов (ngram-mod) — быстрее правки файлов" ;;
esac

launch_engine() {
  { set +x; } 2>/dev/null   # дальше без трассировки: в команде ключ API
  setsid nohup "${LLAMA_BIN}/llama-server" \
    -m "${GGUF}" \
    --alias "${MODEL_NAME}" \
    --host 0.0.0.0 --port "${PORT}" \
    --api-key "${API_KEY}" \
    ${CTX_ARG} ${NGL_ARG} --split-mode layer \
    ${MOE_ARG} ${BATCH_ARG} \
    ${SLOT_ARG} ${THREAD_ARG} --metrics \
    --flash-attn on --jinja \
    --cache-type-k q8_0 --cache-type-v q8_0 ${SPEC_ARG} \
    --temp 0.7 --top-p 0.95 --min-p 0.02 > /root/engine.log 2>&1 < /dev/null &
  set -x
}

stage engine
echo "[setup] запускаю модель из ${GGUF}"
launch_engine
# Движок, упавший при загрузке модели (неизвестная архитектура, нехватка памяти), раньше
# выглядел как «загружает веса» ещё 5 минут, пока деплой не замечал застой. Следим, пока
# он не ответит: умер раньше — сразу провал с причиной из его лога
( for i in $(seq 1 1440); do
    curl -fs -o /dev/null "http://127.0.0.1:${PORT}/health" && exit 0
    if ! pgrep -f "${LLAMA_BIN}/llama-server" >/dev/null; then
      sleep 2
      # MTP не завёлся (сборка не знает эту архитектуру, голов в файле не оказалось) —
      # это не повод отменять сервер: перезапускаем без спекулятивного декодирования
      if [ -n "${SPEC_ARG}" ] && grep -a -q -i "mtp\|speculative\|draft" /root/engine.log; then
        echo "[setup] с MTP движок не запустился ($(grep -a -i -m1 'mtp\|speculative\|draft' /root/engine.log | cut -c1-160)) — запускаю без него"
        cp /root/engine.log /root/engine-mtp.log 2>/dev/null
        SPEC_ARG=""
        launch_engine
        continue
      fi
      if grep -a -q -E 'out of memory|failed to allocate' /root/engine.log; then
        # последние строки тут — общее «failed to create context», суть выше
        why="не хватило видеопамяти: $(grep -a -E 'out of memory|failed to allocate' /root/engine.log | head -n 1 | cut -c1-200)"
      else
        # сначала сама причина («unknown pre-tokenizer», «unknown model architecture»): последние
        # строки — уже общее «failed to load model», по ним не понять, что случилось
        why=$(grep -a -E 'error loading model|unknown (model architecture|pre-tokenizer)' /root/engine.log | head -n 1 | sed 's/^.*error loading model: //' | cut -c1-240)
        [ -n "${why}" ] || why=$(grep -a -E ' E |error' /root/engine.log | tail -n 3 | tr '\n' ' ' | cut -c1-260)
      fi
      echo "ОШИБКА: движок не запустился: ${why}" | tee -a /root/deploy.log > /root/.fail
      stage failed
      exit 0
    fi
    sleep 5
  done ) &
# Эксперты читаются из оперативки только после того, как файл окажется в страничном
# кэше. Иначе первые минуты они подтягиваются с диска, и скорость вдвое ниже рабочей.
if [ -n "${N_CPU_MOE}" ] && [ "${N_CPU_MOE}" -gt 0 ] 2>/dev/null; then
  echo "[setup] прогреваю страничный кэш весами (${GGUF})"
  # модель из нескольких файлов: llama.cpp получает первый, а прогреть надо все
  case "${GGUF}" in
    *-00001-of-*.gguf) ( cat "${GGUF%-00001-of-*}"-*-of-*.gguf > /dev/null 2>&1 & ) ;;
    *) ( cat "${GGUF}" > /dev/null 2>&1 & ) ;;
  esac
fi
echo "ONSTART DONE $(date)"
