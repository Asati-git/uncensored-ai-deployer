# Общая преамбула startup-скриптов: render_onstart подставляет её в каждый шаблон.
#
# Зачем: Clore в момент запуска onstart сам доустанавливает пакеты и держит apt-блокировку.
# Без ожидания `apt-get update` падает с «Could not get lock», следом из-за && не отрабатывает
# `apt-get install`, и дальше по цепочке нет ни pip3, ни git, ни cmake — а скрипт этого
# не замечает и уходит в бесконечный цикл повторов скачивания.

# Есть ли в системе живой процесс с таким именем. Через /proc, потому что procps
# (pgrep/ps) в образе может быть не установлен — а проверка нужна до первого apt.
_proc_running() {
  local p name
  for p in /proc/[0-9]*; do
    [ -r "$p/comm" ] || continue
    [ "$p" = "/proc/$$" ] && continue
    name=$(cat "$p/comm" 2>/dev/null)
    for want in "$@"; do
      [ "$name" = "$want" ] && return 0
    done
  done
  return 1
}

# Clore при старте контейнера сам ставит пакеты, в том числе openssh-server.
# Если влезть в apt параллельно, его установка падает молча — и sshd не поднимается
# НИКОГДА: сервер остаётся без доступа, диагностировать деплой нечем.
# Поэтому сначала ждём, пока чужой apt закончит, и только потом работаем сами.
wait_for_entrypoint() {
  local i
  for i in $(seq 1 60); do
    _proc_running apt apt-get dpkg unattended-upgr || {
      echo "[setup] чужой apt завершился, продолжаю"
      break
    }
    echo "[setup] жду, пока площадка доустановит свои пакеты ($i/60)"
    sleep 10
  done
  # отдельно убеждаемся, что sshd успел подняться — иначе сервер будет недоступен
  for i in $(seq 1 30); do
    _proc_running sshd && { echo "[setup] sshd работает"; return 0; }
    sleep 5
  done
  ensure_sshd
}

# Если entrypoint Clore не поднял sshd (так бывает на хостах с низким reliability),
# сервер превращается в чёрный ящик: логи деплоя прочитать нечем. Поднимаем сами —
# ключ и пароль приезжают в env заказа из deploy.py.
ensure_sshd() {
  echo "[setup] sshd не работает — поднимаю сам"
  command -v sshd >/dev/null 2>&1 || apt_retry install -y -qq openssh-server || {
    echo "[setup] не удалось поставить openssh-server, SSH не будет"
    return 1
  }
  mkdir -p /var/run/sshd /root/.ssh
  chmod 700 /root/.ssh
  if [ -n "${SSH_KEY}" ]; then
    grep -qxF "${SSH_KEY}" /root/.ssh/authorized_keys 2>/dev/null \
      || echo "${SSH_KEY}" >> /root/.ssh/authorized_keys
    chmod 600 /root/.ssh/authorized_keys
  fi
  # без трассировки: иначе set -x пишет пароль в deploy.log, а его хвост попадает в лог на ПК
  case $- in *x*) _xt=1 ;; *) _xt= ;; esac
  { set +x; } 2>/dev/null
  [ -n "${SSH_PASSWORD}" ] && echo "root:${SSH_PASSWORD}" | chpasswd 2>/dev/null
  [ -n "$_xt" ] && set -x
  sed -i 's/^#\?PermitRootLogin.*/PermitRootLogin yes/' /etc/ssh/sshd_config 2>/dev/null
  sed -i 's/^#\?PasswordAuthentication.*/PasswordAuthentication yes/' /etc/ssh/sshd_config 2>/dev/null
  ssh-keygen -A >/dev/null 2>&1
  /usr/sbin/sshd 2>&1 | tail -2
  sleep 2
  _proc_running sshd && echo "[setup] sshd поднят вручную" \
    || echo "[setup] ВНИМАНИЕ: sshd поднять не удалось, сервер будет недоступен по SSH"
}

# apt с ожиданием чужой блокировки и повторами
apt_retry() {
  for i in $(seq 1 30); do
    if apt-get -o DPkg::Lock::Timeout=120 "$@"; then
      return 0
    fi
    echo "[setup] apt занят или упал, повтор $i/30"
    sleep 10
  done
  return 1
}

# Падаем громко и сразу, если нужного инструмента нет: лучше понятная строка в логе,
# чем молчаливое зацикливание на несуществующей команде.
need() {
  for cmd in "$@"; do
    if ! command -v "$cmd" >/dev/null 2>&1; then
      echo "[setup] ОШИБКА: не установлен ${cmd} — дальше идти бессмысленно"
      exit 1
    fi
  done
}

# Имя CLI из huggingface_hub: в свежих версиях это `hf`, в старых — `huggingface-cli`
hf_cli() {
  if command -v hf >/dev/null 2>&1; then echo hf
  elif command -v huggingface-cli >/dev/null 2>&1; then echo huggingface-cli
  else echo ""; fi
}

# Скачивание с ограниченным числом попыток: сеть чинится сама, отсутствующий файл — нет
hf_download() {
  local cli; cli=$(hf_cli)
  if [ -z "$cli" ]; then
    echo "[setup] ОШИБКА: huggingface_hub не установился, скачивать нечем"
    exit 1
  fi
  # По умолчанию huggingface_hub ждёт ответа 10 с: на дальнем хосте этого мало, и каждый
  # таймаут — новая попытка с начала файла. Ждём дольше, чем рвём.
  export HF_HUB_DOWNLOAD_TIMEOUT="${HF_HUB_DOWNLOAD_TIMEOUT:-120}"
  export HF_HUB_ETAG_TIMEOUT="${HF_HUB_ETAG_TIMEOUT:-30}"
  for i in $(seq 1 40); do
    "$cli" download "$@" 2>&1 | tee /root/.hf_last
    [ "${PIPESTATUS[0]}" -eq 0 ] && return 0
    # Нет доступа к закрытой модели — повтор не поможет: сразу провал, чтобы деплой
    # отменил сервер, а не платил за 40 попыток
    # «is restricted», а не «restricted»: в адресе из ошибки бывает имя модели «…-Unrestricted»
    if grep -qiE 'access denied|requires approval|gated repo|401 client error|403 client error|is restricted' /root/.hf_last; then
      echo "ОШИБКА: нет доступа к ${MODEL_REPO} на Hugging Face — откройте https://huggingface.co/${MODEL_REPO} и примите условия тем же аккаунтом, что и HF_TOKEN"         | tee -a /root/deploy.log > /root/.fail
      stage failed
      exit 1
    fi
    # Нет такого репозитория, файла или ревизии — 40 повторов по 15 с ничего не изменят
    # Голый «404 client error» сюда не входит: его отдаёт и разовый сбой CDN или Xet
    # LocalEntryNotFoundError — это «нет связи и нет копии на диске», а не «файла нет на HF».
    # И один ответ «не найдено» бывает сбоем: верим третьему подряд
    if grep -viE 'LocalEntryNotFound' /root/.hf_last | grep -qiE 'repository not found|entry not found|revision not found|RepositoryNotFoundError|EntryNotFoundError|RevisionNotFoundError'; then
      MISS=$(( ${MISS:-0} + 1 ))
      if [ "${MISS}" -lt 3 ]; then
        echo "[setup] Hugging Face ответил «не найдено» ($MISS из 3): $(grep -iE 'not found' /root/.hf_last | tail -n 1 | cut -c1-200)"
        sleep 10
        continue
      fi
      echo "ОШИБКА: на Hugging Face нет ${MODEL_REPO} или выбранного файла ($(grep -oiE 'repository not found|entry not found|revision not found' /root/.hf_last | head -1))" \
        | tee -a /root/deploy.log > /root/.fail
      stage failed
      exit 1
    else
      MISS=0
    fi
    # Кончился диск — повторы тоже не помогут: hf каждый раз докачивает кусок, упирается
    # в место и начинает сначала. Так 2.5 часа крутился сервер, пока маска тянула лишнюю
    # сборку. Отказываемся сразу, с понятной причиной
    if grep -qiE 'not enough free disk space|no space left on device' /root/.hf_last; then
      echo "ОШИБКА: на диске сервера кончилось место при скачивании весов ($(df -h "${MODEL_DIR:-/root}" | awk 'NR==2 {print $4 " свободно из " $2}'))" \
        | tee -a /root/deploy.log > /root/.fail
      stage failed
      exit 1
    fi
    # У хоста нет выхода в интернет — 40 повторов по 15 с ничего не дадут. Так тестовый
    # сервер 25 минут «качал 0%». Три одинаковых отказа подряд — провал с причиной
    if grep -qiE 'network is unreachable|temporary failure in name resolution|name or service not known' /root/.hf_last; then
      NONET=$(( ${NONET:-0} + 1 ))
      if [ "${NONET}" -ge 3 ]; then
        echo "ОШИБКА: у сервера нет доступа в интернет (Hugging Face недоступен: $(grep -oiE 'network is unreachable|temporary failure in name resolution|name or service not known' /root/.hf_last | head -1))" \
          | tee -a /root/deploy.log > /root/.fail
        stage failed
        exit 1
      fi
    else
      NONET=0
    fi
    echo "[setup] скачивание не удалось, попытка $i/40"
    sleep 15
  done
  echo "[setup] ОШИБКА: не удалось скачать веса за 40 попыток"
  exit 1
}

# Образы nvidia/cuda несут слой forward compatibility в /usr/local/cuda/compat: более новый
# libcuda для случая, когда драйвер хоста старее тулкита. Поддерживается он только на
# датацентровых картах, а на GeForce инициализация CUDA падает с
# «forward compatibility was attempted on non supported HW», и движок молча уезжает на CPU.
# Драйверы на Clore обычно свежие, поэтому слой нужно убрать — иначе 1 ток/с вместо 38.
fix_cuda_compat() {
  [ -d /usr/local/cuda/compat ] || return 0
  local drv tk
  drv=$(nvidia-smi 2>/dev/null | grep -o 'CUDA Version: *[0-9.]*' | grep -o '[0-9.]*$')
  tk=$(nvcc --version 2>/dev/null | grep -o 'release *[0-9.]*' | grep -o '[0-9.]*$')
  # в runtime-образе nvcc нет, но версия тулкита лежит в version.json — без неё сравнение
  # версий молча пропускалось и слой отключался всегда, в том числе когда он нужен
  [ -n "$tk" ] || tk=$(grep -o '"version" *: *"[0-9.]*"' /usr/local/cuda/version.json 2>/dev/null \
    | head -n1 | grep -o '[0-9][0-9.]*')
  if [ -n "$drv" ] && [ -n "$tk" ] && ! awk -v d="$drv" -v t="$tk" 'BEGIN{
        split(d,a,"."); split(t,b,".");
        exit !((a[1]>b[1]) || (a[1]==b[1] && a[2]>=b[2]))}'; then
    echo "[setup] драйвер ($drv) старее тулкита ($tk) — оставляю слой совместимости"
    return 0
  fi
  echo "[setup] отключаю /usr/local/cuda/compat: драйвер хоста и так поддерживает нужную CUDA"
  mv /usr/local/cuda/compat /usr/local/cuda/compat.disabled 2>/dev/null || true
  ldconfig 2>/dev/null || true
  export LD_LIBRARY_PATH="$(printf '%s' "${LD_LIBRARY_PATH}" \
    | tr ':' '\n' | grep -v 'cuda/compat' | paste -sd: -)"
}

# Те ли карты выдал хост, что были в заказе. До скачивания: отказ стоит секунды, а не час
# скачивания весов, после которого движок падает по нехватке памяти. Бывает видна не та
# карта, не все карты или карта, на которой уже сидит чужой процесс.
check_gpus() {
  [ -n "${EXPECT_GPUS}" ] || return 0
  command -v nvidia-smi >/dev/null 2>&1 || return 0
  local q n low busy
  q=$(nvidia-smi --query-gpu=memory.total,memory.used --format=csv,noheader,nounits 2>/dev/null | tr -d ' ')
  n=$(printf '%s\n' "$q" | grep -c '^[0-9]')
  if [ "$n" -lt "${EXPECT_GPUS}" ]; then
    echo "ОШИБКА: карты не совпадают с заказанными: видно ${n} из ${EXPECT_GPUS}" | tee -a /root/deploy.log > /root/.fail
    stage failed
    exit 1
  fi
  # суммарная видеопамять, а не по картам: у хоста со смешанными картами меньшая не повод
  if [ -n "${EXPECT_VRAM_MIB}" ]; then
    low=$(printf '%s\n' "$q" | awk -F, -v want="${EXPECT_VRAM_MIB}" '$1 ~ /^[0-9]+$/ {s += $1} END {if (s < want * 0.85) print s + 0}')
    if [ -n "$low" ]; then
      echo "ОШИБКА: карты не совпадают с заказанными: видеопамяти ${low} МиБ вместо ~${EXPECT_VRAM_MIB}" | tee -a /root/deploy.log > /root/.fail
      stage failed
      exit 1
    fi
  fi
  busy=$(printf '%s\n' "$q" | awk -F, '$2 ~ /^[0-9]+$/ && $2 > 2048 {print $2; exit}')
  if [ -n "$busy" ]; then
    echo "ОШИБКА: карты не совпадают с заказанными: на карте уже занято ${busy} МиБ чужим процессом" | tee -a /root/deploy.log > /root/.fail
    stage failed
    exit 1
  fi
  echo "[setup] карты на месте: ${n} шт."
}

install_base() {
  wait_for_entrypoint
  apt_retry update -qq || echo "[setup] apt-get update так и не прошёл, пробую ставить пакеты как есть"
  apt_retry install -y -qq "$@" || {
    echo "[setup] ОШИБКА: не удалось установить пакеты: $*"
    exit 1
  }
  # проверять сами имена пакетов через need нельзя: build-essential, libcurl4-openssl-dev
  # и python3-pip бинарей с такими именами не дают. Нужные команды шаблон проверяет сам.
}

# Клон репозитория с повторами. Единственный сетевой шаг, у которого их не было:
# разовый обрыв с GitHub («RPC failed ... fatal: early EOF») убивал весь деплой,
# потому что следом cmake не находил исходников и скрипт выходил с ошибкой.
git_clone_retry() {
  # третий аргумент — тег или ветка; без него берётся основная ветка
  local url="$1" dst="$2" ref="$3" i
  for i in 1 2 3 4 5; do
    rm -rf "$dst"
    # У git нет своего таймаута: на хосте с плохим путём до GitHub клон висел на
    # «Cloning into...» больше десяти минут, и сервер со скачанными весами отменялся
    # по застою. Обрываем медленное соединение (<1 КБ/с минуту) и весь клон за 5 мин.
    if timeout 300 git -c http.lowSpeedLimit=1000 -c http.lowSpeedTime=60         clone --depth 1 ${ref:+--branch "$ref"} "$url" "$dst"; then
      return 0
    fi
    # запасной путь — архив ветки по HTTPS: другой сервер GitHub (codeload)
    rm -rf "$dst"; mkdir -p "$dst"
    if timeout 300 curl -fsSL --speed-limit 1000 --speed-time 60         "${url%.git}/archive/${ref:-HEAD}.tar.gz" | tar -xz -C "$dst" --strip-components=1         && [ -f "$dst/CMakeLists.txt" ]; then
      echo "[setup] git clone не удался, взял архив исходников"
      return 0
    fi
    echo "[setup] клон $url не удался, попытка $i/5"
    sleep 10
  done
  echo "[setup] ОШИБКА: не удалось склонировать $url"
  return 1
}

install_hf() {
  # в huggingface_hub 2.x экстры hf_transfer больше нет (ускорение переехало в Xet),
  # поэтому ставим базовый пакет, а ускоритель — отдельно и без фатальности
  pip3 install -q --break-system-packages -U huggingface_hub \
    || pip3 install -q -U huggingface_hub \
    || { echo "[setup] ОШИБКА: не удалось поставить huggingface_hub"; exit 1; }
  pip3 install -q --break-system-packages -U hf_transfer 2>/dev/null \
    || pip3 install -q -U hf_transfer 2>/dev/null \
    || echo "[setup] hf_transfer недоступен — качаем штатным загрузчиком"
}

# Прогресс деплоя наружу, без ssh. sshd на Clore поднимается не сразу (первые минуты порт
# просто сбрасывает соединение), а именно в эти минуты качаются веса — и в логе была
# тишина. Поэтому контейнер сам отдаёт стадию и объём скачанного на отдельном порту.
stage() { echo "$1" > /root/.stage 2>/dev/null; }

# Ошибка установки не должна выглядеть как «всё ещё ставится». Раньше после exit 1 стадия
# оставалась прежней, а фоновое скачивание весов шло дальше: сервер час качал модель,
# которую уже некому запускать, и всё это время оплачивался.
fail_trap() {
  local rc=$?
  [ "$rc" -eq 0 ] && return 0
  { set +x; } 2>/dev/null   # трассировка самой ловушки вытесняла из хвоста лога причину
  echo "[setup] установка прервана с ошибкой (код ${rc})"
  sleep 1   # даём tee дописать лог, из которого берём причину
  # Точную причину уже записал тот, кто упал первым (фоновое скачивание: «на Hugging Face
  # нет…», «нет доступа в интернет»), — общая «веса не скачались» её не перетирает
  if [ -s /root/.fail ] && [ "$(cat /root/.stage 2>/dev/null)" = failed ]; then
    if [ -n "${DLPID:-}" ]; then pkill -P "${DLPID}" 2>/dev/null; kill "${DLPID}" 2>/dev/null; fi
    return 0
  fi
  grep -a 'ОШИБКА' /root/deploy.log 2>/dev/null | grep -av '^+' | tail -n 1 | cut -c1-300 > /root/.fail
  # явного сообщения нет — берём последнюю содержательную строку перед выходом
  [ -s /root/.fail ] || grep -av -e '^+' -e 'установка прервана' /root/deploy.log 2>/dev/null     | tail -n 1 | cut -c1-300 > /root/.fail
  stage failed
  if [ -n "${DLPID:-}" ]; then
    pkill -P "${DLPID}" 2>/dev/null
    kill "${DLPID}" 2>/dev/null
  fi
}
trap fail_trap EXIT

start_status() {
  command -v python3 >/dev/null 2>&1 || return 0
  # проверяем сам процесс, а не файл-маркер: маркер переживал перезапуск контейнера,
  # процесс — нет, и после рестарта статус-порт уже не поднимался
  pgrep -f "[s]tatus.py" >/dev/null 2>&1 && return 0
  cat > /root/status.py <<'PYSTATUS'
import http.server, json, os, re, subprocess
D = os.environ.get("MODEL_DIR") or "/root/models"
CPU_SIGNS = re.compile(r"no usable GPU found|ggml_cuda_init: failed|no CUDA-capable device|"
                       r"forward compatibility was attempted|CUDA driver version is insufficient")

def placement():
    # Как движок разложил модель: «offloaded N/M layers to GPU» из лога llama.cpp и признаки
    # того, что CUDA не поднялась и всё считает процессор. Строки загрузки — в начале лога.
    try:
        with open("/root/engine.log", "rb") as f:
            text = f.read(4000000).decode("utf-8", "replace")
    except OSError:
        return {}
    out = {}
    m = re.findall(r"offloaded (\d+)/(\d+) layers to GPU", text)
    if m:
        out["offload"] = "%s/%s" % m[-1]
        if m[-1][0] == "0":
            out["cpu_only"] = 1
    if CPU_SIGNS.search(text):
        out["cpu_only"] = 1
    return out

def cpu():
    # Процессорное время всех процессов контейнера, шагом в 10 секунд. Это и есть
    # признак работы: pip, сборка и загрузка весов в VRAM могут минутами ничего не
    # писать в лог, но процессор при этом занят. Зависший процесс его не тратит.
    t = 0
    for p in os.listdir("/proc"):
        if p.isdigit():
            try:
                f = open("/proc/%s/stat" % p).read().rsplit(")", 1)[1].split()
                t += int(f[11]) + int(f[12])
            except (OSError, IndexError, ValueError):
                pass
    return t // (os.sysconf("SC_CLK_TCK") * 10)

class H(http.server.BaseHTTPRequestHandler):
    timeout = 10      # молчащее соединение (сканер портов) не должно вешать сервер

    def do_GET(self):
        n = 0
        for root, _, files in os.walk(D):
            for f in files:
                try:
                    st = os.stat(os.path.join(root, f))
                except OSError:
                    continue
                # недокачанный файл может быть заранее создан во всю длину (разреженный) —
                # тогда считаем занятые блоки, а не размер, иначе «скачано» сразу 100%
                n += min(st.st_blocks * 512, st.st_size) if f.endswith(".incomplete") else st.st_size
        try:
            st = open("/root/.stage").read().strip()
        except OSError:
            st = "setup"
        try:
            fail = open("/root/.fail").read().strip() if st == "failed" else ""
        except OSError:
            fail = ""
        # «пульс»: меняется, пока контейнер чем-то занят — по нему деплой отличает долгую
        # работу от зависания. Лог движка сюда не входит: в него попадает каждый запрос
        # к API, в том числе наши же проверки готовности, и застой был бы не виден.
        beat = 0
        for p in ("/root/deploy.log", "/root/download.log"):
            try:
                beat += os.path.getsize(p)
            except OSError:
                pass
        try:
            out = subprocess.run(["nvidia-smi", "--query-gpu=memory.used",
                                  "--format=csv,noheader,nounits"],
                                 capture_output=True, text=True, timeout=5).stdout
            gpu = sum(int(x) for x in out.split())
            gpu_ok = 1 if out.strip() else 0
        except Exception:
            gpu, gpu_ok = 0, 0
        try:
            c = cpu()
        except Exception:
            c = 0
        # Что за модель здесь стоит: по этому UI переключается на заказ кнопкой
        # «Использовать». Берётся из env заказа; ключи (API_KEY, HF_TOKEN) не отдаём
        place = placement() if st in ("engine", "ready", "failed") else {}
        body = json.dumps({"stage": st, "bytes": n, "beat": beat, "gpu": gpu, "gpu_ok": gpu_ok,
                           "cpu": c, "fail": fail, **place,
                           "repo": os.environ.get("MODEL_REPO", ""),
                           "ctx": os.environ.get("CTX", ""),
                           "format": os.environ.get("WEIGHT_FORMAT", "")}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass

http.server.ThreadingHTTPServer(("0.0.0.0", int(os.environ.get("STATUS_PORT") or 5001)),
                                H).serve_forever()
PYSTATUS
  MODEL_DIR="${MODEL_DIR}" STATUS_PORT="__STATUS_PORT__" \
    setsid nohup python3 /root/status.py >/dev/null 2>&1 &
}
