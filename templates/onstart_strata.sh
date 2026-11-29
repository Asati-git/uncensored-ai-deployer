#!/bin/bash
# GGUF избранных MoE -> Strata (OpenAI- и Anthropic-совместимый API на порту __PORT__)
# Strata ставится готовым (без компиляции): установщик закреплён по версии и контрольной
# сумме, движок он скачивает сам и проверяет подпись пакета и каждого файла.
# Параметры из env заказа: MODEL_REPO, MODEL_NAME, API_KEY, HF_TOKEN, CTX, GGUF_FILE
exec > >(tee -a /root/deploy.log >/dev/null) 2>&1
export DEBIAN_FRONTEND=noninteractive
cd /root

MODEL_REPO="${MODEL_REPO:-__MODEL_REPO__}"
MODEL_NAME="${MODEL_NAME:-__MODEL_NAME__}"
API_KEY="${API_KEY:-__API_KEY__}"
CTX="${CTX:-__CTX__}"
GGUF_FILE="${GGUF_FILE:-__GGUF_FILE__}"
PORT="__PORT__"
MODEL_DIR="/root/models/${MODEL_NAME}"
STRATA_RELEASE="__STRATA_RELEASE__"
STRATA_SHA256="__STRATA_SHA256__"
MTP_REPO="__MTP_REPO__"
MTP_REV="__MTP_REV__"
MTP_FILES="__MTP_FILES__"
DRAFTING="__DRAFTING__"
STRATA_DATA=/root/strata-data
export PATH="/root/.local/bin:${PATH}"
export STRATA_UPDATE_FEED="https://github.com/Niko1221/Strata/releases/download/${STRATA_RELEASE}/strata-feed.json"

set -x

__COMMON__

start_status
stage packages
check_gpus

if [ ! -f /root/.setup_done ]; then
  install_base curl ca-certificates tar python3 python3-pip pciutils libgomp1 libatomic1 libnuma1 zlib1g iproute2
  install_hf
  need curl pip3
  start_status
  stage download

  mkdir -p "${MODEL_DIR}" "${STRATA_DATA}/mtp/rt"
  ( set +x; export HF_TOKEN="${HF_TOKEN}"; export HF_XET_HIGH_PERFORMANCE=1
    if [[ "${GGUF_FILE}" =~ ^(.*)-([0-9]+)-of-([0-9]+)\.gguf$ ]]; then
      DIG=$(printf '[0-9]%.0s' $(seq ${#BASH_REMATCH[2]}))
      PATTERN="${BASH_REMATCH[1]}-${DIG}-of-${BASH_REMATCH[3]}.gguf"
    else
      PATTERN="${GGUF_FILE}"
    fi
    hf_download "${MODEL_REPO}" --include "${PATTERN}" --local-dir "${MODEL_DIR}" >> /root/download.log 2>&1
    # Голова MTP для спекуляции — закреплённая ревизия. Она необязательна: без неё Strata
    # работает, только медленнее. Поэтому не через hf_download — тот при отказе пишет
    # причину провала и обрывает установку, а здесь сбой не должен стоить уже скачанных весов
    if [ -n "${MTP_REPO}" ] && [ "${DRAFTING}" = mtp ]; then
      INC=""
      for f in ${MTP_FILES}; do INC="${INC} --include ${f}"; done
      for n in 1 2 3; do
        "$(hf_cli)" download "${MTP_REPO}" --revision "${MTP_REV}" ${INC} --local-dir /root/strata-mtp \
          >> /root/download.log 2>&1 && break
        sleep 10
      done
      cp -f /root/strata-mtp/strata/rt/* "${STRATA_DATA}/mtp/rt/" 2>/dev/null \
        || echo "[setup] голова MTP не скачалась — Strata запустится без спекуляции"
    fi
    touch /root/.download_done ) &
  DLPID=$!

  fix_cuda_compat
  # Strata: установщик закреплённой версии, сверка контрольной суммы — до запуска
  curl -fsSL --retry 3 -o /root/strata-install.sh \
    "https://github.com/Niko1221/Strata/releases/download/${STRATA_RELEASE}/install.sh" \
    || { echo "[setup] ОШИБКА: установщик Strata не скачался"; exit 1; }
  echo "${STRATA_SHA256}  /root/strata-install.sh" | sha256sum -c --status - \
    || { echo "[setup] ОШИБКА: контрольная сумма установщика Strata не сошлась"; exit 1; }
  STRATA_FEED="https://github.com/Niko1221/Strata/releases/download/${STRATA_RELEASE}" \
    sh /root/strata-install.sh < /dev/null || { echo "[setup] ОШИБКА: Strata не установился"; exit 1; }
  strata --version || { echo "[setup] ОШИБКА: Strata установлен, но не запускается"; exit 1; }
  wait $DLPID
  [ -f /root/.download_done ] || { echo "[setup] ОШИБКА: веса не скачались, движок не запускаю"; exit 1; }
  touch /root/.setup_done
fi

fix_cuda_compat

GGUF="${MODEL_DIR}/${GGUF_FILE}"
[ -f "${GGUF}" ] || { echo "[setup] ОШИБКА: не нашёл ${GGUF}"; exit 1; }
DRAFT_ARG="--drafting ${DRAFTING:-auto}"
if [ "${DRAFTING}" = mtp ] && [ ! -s "${STRATA_DATA}/mtp/rt/experts.bin" ]; then
  # головы нет (не скачалась) — без спекуляции, а не провал: модель работает и так
  echo "[setup] голова MTP не скачалась — запускаю без спекуляции"
  DRAFT_ARG="--drafting off"
fi

stage engine
echo "[setup] запускаю Strata: ${GGUF}"
# Рычаги, которые ускоряют ценой качества (подмена экспертов), выключены явно.
# --parallel 1: как у llama.cpp, весь контекст одному запросу; --vision off: без картинок.
# --access lan — слушать все интерфейсы контейнера (наружу его пробрасывает площадка).
{ set +x; } 2>/dev/null   # дальше без трассировки: ключ API в окружении
export STRATA_KEY="${API_KEY}"
strata launch --model-path "${GGUF}" --custom-label "${MODEL_NAME}" --data-dir "${STRATA_DATA}" \
  --context "$(( ${CTX:-131072} / 1024 ))k" --kv int8 --parallel 1 --vision off ${DRAFT_ARG} --draft-vocab en \
  --access lan --port "${PORT}" --api-key-env STRATA_KEY \
  --set STRATA_ROUTE_TAIL_SKIP=0 --set STRATA_ROUTE_PRIOR=0 --tune skip \
  --yes --no-tui --save-preset "${MODEL_NAME}" > /root/strata-launch.log 2>&1
rc=$?
set -x
# лог движка — туда, где его ищут деплой и статус-порт
ln -sf "/root/.local/state/strata/launch/${MODEL_NAME}.engine.log" /root/engine.log 2>/dev/null
# launch может вернуться раньше, чем модель загружена: ждём готовности, а не судим по одной пробе
up=""
if [ "$rc" -eq 0 ]; then
  for i in $(seq 1 240); do
    curl -fs -m 5 -o /dev/null "http://127.0.0.1:${PORT}/health" && { up=1; break; }
    sleep 5
  done
fi
if [ -z "$up" ]; then
  why=$(grep -a -iE 'error|failed|cannot|could not|no host memory|out of memory|not enough' /root/strata-launch.log \
        | grep -v '^+' | tail -n 3 | tr '\n' ' ' | cut -c1-260)
  [ -n "$why" ] || why=$(grep -av '^\s*$' /root/strata-launch.log | tail -n 2 | tr '\n' ' ' | cut -c1-260)
  echo "ОШИБКА: движок не запустился: Strata: ${why}" | tee -a /root/deploy.log > /root/.fail
  stage failed
  exit 0
fi
echo "ONSTART DONE $(date)"
