#!/usr/bin/env bash
# RAGFlow 1.0 與 0.26（或 0.24）的效能比較：一般文件解析、複雜 PDF（版面、表格）解析、檢索。
# 全部走兩版各自的 HTTP API（bench.py），一次只跑一版，資源數字才不會互相干擾。
#
#   ./bench-compare.sh setup                          正式機一鍵初始化：掃描 docker 找出 1.0 與 0.2x 的網址、
#                                                     compose project，從 1.0 的 .env 與 kb-stack 找出 API key，
#                                                     寫進設定檔，建測試檔目錄，最後跑 check
#   ./bench-compare.sh space [--space <slug>]         不上傳任何檔案：挑附件最多、兩版都有的 kb-stack 空間，
#                                                     比兩版已解析結果的解析時間、chunks，並自動出題比檢索
#   ./bench-compare.sh fetch [--space <slug>]         從 kb-stack 容器取附件最多的空間的附件當測試檔
#                                                     （PDF → complex-pdf/，其他 → general/；不上傳、不改資料）
#   ./bench-compare.sh solo [general|complex-pdf|all] [--twice]
#                                                     只測 1.0：解析速度、吞吐量、資源、檢索，輸出 1.0 效能報表
#   ./bench-compare.sh init                           （手動設定時）建設定檔範本與測試檔目錄
#   ./bench-compare.sh check                          唯讀：印出實際用的網址 / key / project 與來源，
#                                                     測兩版連線與 key、數測試檔與問題
#   ./bench-compare.sh run [general|complex-pdf|all] [--twice]
#                                                     跑比較；--twice 再用相反順序跑一次（排除先後順序的影響）
#   ./bench-compare.sh report [目錄]                  印出最近一次（或指定那次）的 summary.md
#
# 選項：--conf <設定檔>（預設依序找 $RAGFLOW_BENCH_CONF、/opt/AgentWiki/shared/env/ragflow-bench.conf、
#       腳本旁的 bench.conf）。設定的每一項、key 從哪個 .env 取，見 bench.conf.example。
#
# 完整操作說明：BENCH_COMPARE.md
# 部署位置：腳本只認同目錄的 bench.py、bench-scan.py、bench.conf.example，放哪裡都可以執行：
#   正式機   /opt/AgentWiki/ragflow/ragflow-prod-v1.0.0/（RAGFlow 1.0 部署目錄，打包時已帶上）
#   開發機   <ragflow repo>/agentwiki/
#   要能跑 docker 指令才掃得到容器、記得到 CPU / 記憶體；0.2x 在別台時照樣能比耗時與檢索。
#
# 每個版本每一類會建一個暫用 dataset kbbench_<名稱>_<時間>，跑完刪除；不碰既有的 dataset。
# 結束代碼：0 = 成功；1 = 有版本出錯；2 = 設定或用法錯誤
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"

red(){ printf '\033[31m%s\033[0m\n' "$*" >&2; }
grn(){ printf '\033[32m%s\033[0m\n' "$*"; }
ylw(){ printf '\033[33m%s\033[0m\n' "$*"; }
bold(){ printf '\033[1m%s\033[0m\n' "$*"; }
mask(){ local v="$1"; [ "${#v}" -gt 8 ] && echo "${v:0:6}…${v: -2}" || echo "${v:+***}"; }
# 從 env 檔讀一個鍵（不 source：.env 裡可能有 shell 不認得的寫法）
envget(){ [ -n "$1" ] && [ -r "$1" ] || return 0; { grep -E "^$2=" "$1" || true; } | tail -1 | cut -d= -f2- | sed -e 's/^"\(.*\)"$/\1/' -e "s/^'\(.*\)'$/\1/"; }
port_of(){ local u="${1#*://}"; u="${u%%/*}"; case "$u" in *:*) echo "${u##*:}" ;; *) echo 80 ;; esac; }

BENCH_PY="${BENCH_PY:-$HERE/bench.py}"
SCAN_PY="$HERE/bench-scan.py"
CATS=(general complex-pdf)
declare -A LABEL=([general]="一般文件" [complex-pdf]="複雜 PDF（版面、表格）")

# ── 設定 ───────────────────────────────────────────────────────────
CONF=""
ARGS=()
while [ $# -gt 0 ]; do
  case "$1" in
    --conf) CONF="${2:-}"; shift 2 || { red "--conf 後面要接檔案"; exit 2; } ;;
    *) ARGS+=("$1"); shift ;;
  esac
done
set -- ${ARGS[@]+"${ARGS[@]}"}
if [ -z "$CONF" ]; then
  for c in "${RAGFLOW_BENCH_CONF:-}" /opt/AgentWiki/shared/env/ragflow-bench.conf "$HERE/bench.conf"; do
    [ -n "$c" ] && [ -f "$c" ] && { CONF="$c"; break; }
  done
fi
CONF_DEFAULT_NEW="/opt/AgentWiki/shared/env/ragflow-bench.conf"
[ -d /opt/AgentWiki/shared/env ] && [ -w /opt/AgentWiki/shared/env ] || CONF_DEFAULT_NEW="$HERE/bench.conf"

load_conf(){
  [ -n "$CONF" ] || { red "找不到設定檔。先跑：$0 init（或 --conf <檔>）"; exit 2; }
  local k v
  # 只收 KEY=VALUE，不執行設定檔裡的任何東西
  while IFS= read -r line || [ -n "$line" ]; do
    line="${line%%#*}"; line="${line%"${line##*[![:space:]]}"}"
    [[ "$line" =~ ^([A-Z0-9_]+)=(.*)$ ]] || continue
    k="${BASH_REMATCH[1]}"; v="${BASH_REMATCH[2]}"
    v="${v#\"}"; v="${v%\"}"; v="${v#\'}"; v="${v%\'}"
    # 環境變數優先（臨時改一項不必動檔案）
    [ -n "${!k:-}" ] || printf -v "$k" '%s' "$v"
  done < "$CONF"
  : "${V1_NAME:=v100}" "${V0_NAME:=v026}" "${KB_STACK_ENV:=$HERE/../../kb-stack/.env}"
  : "${NO_STATS:=0}" "${AUTO_QUESTIONS:=10}" "${CHUNK_METHOD:=naive}" "${TOP_K:=5}" "${RETRIEVAL_RUNS:=5}" "${TIMEOUT:=3600}" "${INTERVAL:=5}"
  : "${BENCH_FILES:=/opt/AgentWiki/shared/ragflow-bench/files}"
  if [ -z "${OUT:-}" ]; then
    if [ -d "$HERE/../../bak" ] && [ -w "$HERE/../../bak" ]; then OUT="$(cd "$HERE/../../bak" && pwd)/ragflow-bench"
    elif [ -d /opt/AgentWiki/shared ] && [ -w /opt/AgentWiki/shared ]; then OUT=/opt/AgentWiki/shared/ragflow-bench/reports
    else OUT="$HOME/ragflow-bench"; fi
  fi
}

# 解析每一項的實際值，並記下來源（check 會印）
declare -A SRC
resolve(){
  local p
  # 1.0
  if [ -z "${V1_URL:-}" ]; then
    p="$(envget "${V1_ENV:-}" SVR_HTTP_PORT)"
    if [ -n "$p" ]; then V1_URL="http://127.0.0.1:$p"; SRC[V1_URL]="$V1_ENV 的 SVR_HTTP_PORT"; fi
  else SRC[V1_URL]="設定檔"; fi
  if [ -z "${V1_KEY:-}" ]; then
    V1_KEY="$(envget "${V1_ENV:-}" RAGFLOW_KB_API_KEY)"; SRC[V1_KEY]="$V1_ENV 的 RAGFLOW_KB_API_KEY"
  else SRC[V1_KEY]="設定檔"; fi
  if [ -z "${V1_PROJECT:-}" ]; then
    V1_PROJECT="$(envget "${V1_ENV:-}" COMPOSE_PROJECT_NAME)"; SRC[V1_PROJECT]="$V1_ENV 的 COMPOSE_PROJECT_NAME"
    [ -n "$V1_PROJECT" ] || { V1_PROJECT=ragflow-v100; SRC[V1_PROJECT]="預設值"; }
  else SRC[V1_PROJECT]="設定檔"; fi

  # 0.26：key 檔 → kb-stack .env（同埠時）→ switch 前的 .env 備份
  local kb_url kb_key bk bk_url bk_key
  kb_url="$(envget "$KB_STACK_ENV" RAGFLOW_BASE_URL)"; kb_key="$(envget "$KB_STACK_ENV" RAGFLOW_API_KEY)"
  bk="$(cat "$(dirname "$KB_STACK_ENV")/../bak/ragflow-migrate/env-backup" 2>/dev/null || true)"
  bk_url="$(envget "$bk" RAGFLOW_BASE_URL)"; bk_key="$(envget "$bk" RAGFLOW_API_KEY)"
  local v1port; v1port="$(port_of "${V1_URL:-}")"
  if [ -z "${V0_URL:-}" ]; then
    if [ -n "$kb_url" ] && [ "$(port_of "$kb_url")" != "$v1port" ]; then
      V0_URL="$kb_url"; SRC[V0_URL]="$KB_STACK_ENV 的 RAGFLOW_BASE_URL"
    elif [ -n "$bk_url" ]; then
      V0_URL="$bk_url"; SRC[V0_URL]="switch 前的 .env 備份 $bk"
    fi
  else SRC[V0_URL]="設定檔"; fi
  if [ -n "${V0_KEY:-}" ]; then SRC[V0_KEY]="設定檔"
  elif [ -n "${V0_KEY_FILE:-}" ]; then
    [ -r "$V0_KEY_FILE" ] || { red "讀不到 V0_KEY_FILE=$V0_KEY_FILE"; exit 2; }
    V0_KEY="$(tr -d ' \r\n' < "$V0_KEY_FILE")"; SRC[V0_KEY]="$V0_KEY_FILE"
  elif [ -n "$kb_key" ] && [ -n "${V0_URL:-}" ] && [ "$(port_of "$kb_url")" = "$(port_of "$V0_URL")" ]; then
    V0_KEY="$kb_key"; SRC[V0_KEY]="$KB_STACK_ENV 的 RAGFLOW_API_KEY"
  elif [ -n "$bk_key" ] && [ -n "${V0_URL:-}" ] && [ "$(port_of "$bk_url")" = "$(port_of "$V0_URL")" ]; then
    V0_KEY="$bk_key"; SRC[V0_KEY]="switch 前的 .env 備份 $bk"
  fi
  if [ -z "${V0_PROJECT:-}" ]; then
    V0_PROJECT="$(envget "${V0_ENV:-}" COMPOSE_PROJECT_NAME)"
    if [ -n "$V0_PROJECT" ]; then SRC[V0_PROJECT]="$V0_ENV 的 COMPOSE_PROJECT_NAME"
    else
      V0_PROJECT="$(detect_v0_project)"; SRC[V0_PROJECT]="自動偵測（跑 infiniflow/ragflow 的另一個 compose project）"
    fi
  else SRC[V0_PROJECT]="設定檔"; fi
}

detect_v0_project(){
  command -v docker >/dev/null || return 0
  docker ps --format '{{.Image}}	{{.Label "com.docker.compose.project"}}' 2>/dev/null \
    | awk -F'\t' -v skip="$V1_PROJECT" '$1 ~ /infiniflow\/ragflow/ && $2 != "" && $2 != skip { print $2 }' \
    | sort -u | head -1 || true
}

# 版本與 key：版本端點 + 列 dataset（只讀）
probe(){  # probe <url> <key> → 印「版本」或錯誤；結束代碼 0 = 連得上且 key 有效
  BENCH_HERE="$HERE" python3 - "$1" "$2" <<'PY'
import os, sys
sys.path.insert(0, os.environ["BENCH_HERE"])
from bench import Api, detect
url, key = sys.argv[1:3]
api = Api(url, key)
try:
    dialect, ver = detect(api)
    st, p = api.call("GET", "/api/v1/datasets?page=1&page_size=1")
except OSError as e:
    print(f"連不上 {url}：{getattr(e, 'reason', e)}"); sys.exit(1)
if st >= 400 or p.get("code") != 0:
    print(f"{ver}（{dialect}），但 key 無效：HTTP {st} code={p.get('code')} {p.get('message')}"); sys.exit(1)
print(f"{ver}（{dialect} API），key 有效"); sys.exit(0)
PY
}

count_files(){ find "$1" -maxdepth 1 -type f ! -name questions.txt \( -iname '*.pdf' -o -iname '*.doc' -o -iname '*.docx' -o -iname '*.xls' -o -iname '*.xlsx' -o -iname '*.ppt' -o -iname '*.pptx' -o -iname '*.txt' -o -iname '*.md' -o -iname '*.csv' -o -iname '*.html' -o -iname '*.htm' -o -iname '*.json' -o -iname '*.png' -o -iname '*.jpg' -o -iname '*.jpeg' \) 2>/dev/null | wc -l; }
count_q(){ [ -f "$1" ] && { grep -vE '^\s*(#|$)' "$1" || true; } | wc -l || echo 0; }

# ── 動作 ───────────────────────────────────────────────────────────
cmd_init(){
  local conf="${CONF:-$CONF_DEFAULT_NEW}"
  if [ -f "$conf" ]; then echo "  設定檔已存在：$conf（不覆寫）"
  else
    cp "$HERE/bench.conf.example" "$conf"; chmod 600 "$conf"
    grn "  建好設定檔：$conf（權限 600）"
  fi
  CONF="$conf"; load_conf
  init_files
  cat <<EOF

接著：
  1. 編輯 $conf（V1_ENV 與 V0 的 key 來源，見檔內說明）；或改用 $0 setup 自動掃描填好
  2. 放測試檔：
       $BENCH_FILES/general/       docx、xlsx、pptx、txt、md、文字型 PDF，10–20 份
       $BENCH_FILES/complex-pdf/   多欄、表格、掃描檔 PDF，10–20 份
  3. 各寫 5–10 題到 questions.txt
  4. $0 check   →   $0 run all --twice
EOF
}

init_files(){
  local c
  for c in "${CATS[@]}"; do
    mkdir -p "$BENCH_FILES/$c" 2>/dev/null \
      || { red "建不了 $BENCH_FILES/$c：改設定檔的 BENCH_FILES 到可寫的目錄（或用有權限的帳號建好）"; exit 2; }
    [ -f "$BENCH_FILES/$c/questions.txt" ] || cat > "$BENCH_FILES/$c/questions.txt" <<EOF
# ${LABEL[$c]}的檢索題目：每行「問題 | 預期字詞1, 字詞2」
# 前 TOP_K 個 chunk 裡有任一個包含任一預期字詞就算命中。
# 預期字詞挑「只出現在答案那一段」的：數字、型號、表格裡的值、專有名詞；太常見的詞每題都會命中。
# 複雜 PDF 建議出表格裡的值（例如「某型號的額定電壓 | 220V」），最能看出表格有沒有被正確切出來。
#
# 範例（換成你們檔案裡的內容）：
# 請假超過三天要找誰核准 | 部門主管, 處長
# 2024 年第三季營收是多少 | 1,234
EOF
  done
  grn "  測試檔目錄：$BENCH_FILES/{general,complex-pdf}/"
}

cmd_setup(){
  local conf="${CONF:-$CONF_DEFAULT_NEW}" rc=0
  command -v docker >/dev/null || { red "setup 要掃描 docker，這台沒有 docker 指令"; exit 2; }
  # 既有設定檔手動填的 key 也交給掃描去試（重跑 setup 不會弄丟）
  if [ -f "$conf" ]; then CONF="$conf"; load_conf; export V0_KEY="${V0_KEY:-}" V1_KEY="${V1_KEY:-}"; fi
  bold "==> 掃描 docker 與 kb-stack，寫入 $conf"
  python3 "$SCAN_PY" discover --write "$conf" --template "$HERE/bench.conf.example" || rc=$?
  [ -f "$conf" ] || { red "沒有寫出設定檔"; exit 1; }
  # 重新讀剛寫好的設定檔（清掉上面為了掃描載入的舊值）
  unset V1_URL V1_KEY V1_PROJECT V0_URL V0_KEY V0_PROJECT V0_NAME KB_STACK_ENV
  CONF="$conf"; load_conf
  init_files
  echo
  cmd_check || rc=$?
  echo
  echo "接著：$0 space（不上傳檔案，比較附件最多的空間）；或放測試檔後 $0 run all --twice"
  return "$rc"
}

cmd_space(){
  load_conf; resolve
  local pass=() d
  while [ $# -gt 0 ]; do
    case "$1" in
      --space|--questions|--top-k|--runs) pass+=("$1" "${2:-}"); shift 2 || { red "$1 後面要接值"; exit 2; } ;;
      *) red "space 不認得：$1（--space <slug> --questions <n> --top-k <k> --runs <n>）"; exit 2 ;;
    esac
  done
  cmd_check > /dev/null 2>&1 || { red "設定有問題，先跑 $0 check"; exit 2; }
  d="$OUT/$(date +%Y%m%d-%H%M%S)-space"
  bold "==> 同一空間新舊版比較（不上傳檔案）→ $d"
  BENCH_K_V1="$V1_KEY" BENCH_K_V0="$V0_KEY" python3 "$SCAN_PY" space --v1 "$V1_URL" --v1-key env:BENCH_K_V1 \
    --v0 "$V0_URL" --v0-key env:BENCH_K_V0 --top-k "$TOP_K" --out "$d" ${pass[@]+"${pass[@]}"}
}

cmd_check(){
  load_conf; resolve
  local bad=0 c n q out
  bold "==> 設定檔：$CONF"
  bold "==> RAGFlow 1.0（$V1_NAME）"
  printf '  %-9s %s  ← %s\n' URL "${V1_URL:-（未設定）}" "${SRC[V1_URL]:-—}"
  printf '  %-9s %s  ← %s\n' key "$(mask "${V1_KEY:-}")" "${SRC[V1_KEY]:-—}"
  printf '  %-9s %s  ← %s\n' project "$V1_PROJECT" "${SRC[V1_PROJECT]}"
  if [ -n "${V1_URL:-}" ] && [ -n "${V1_KEY:-}" ]; then
    if out="$(probe "$V1_URL" "$V1_KEY")"; then grn "  ✓ $out"; else red "  ✗ $out"; bad=1; fi
  else red "  ✗ 缺 URL 或 key：設 V1_ENV 指到 1.0 的 docker/.env，或直接填 V1_URL / V1_KEY"; bad=1; fi
  if [ "${ONLY:-}" = v1 ]; then
    bold "==> 舊版：略過（solo，只測 1.0）"
  else
  bold "==> RAGFlow 0.26（$V0_NAME）"
  printf '  %-9s %s  ← %s\n' URL "${V0_URL:-（未設定）}" "${SRC[V0_URL]:-—}"
  printf '  %-9s %s  ← %s\n' key "$(mask "${V0_KEY:-}")" "${SRC[V0_KEY]:-—}"
  printf '  %-9s %s  ← %s\n' project "${V0_PROJECT:-（找不到：這台沒有 0.x，只比耗時與檢索）}" "${SRC[V0_PROJECT]:-—}"
  if [ -n "${V0_URL:-}" ] && [ -n "${V0_KEY:-}" ]; then
    if out="$(probe "$V0_URL" "$V0_KEY")"; then grn "  ✓ $out"; else red "  ✗ $out"; bad=1; fi
  else red "  ✗ 缺 URL 或 key：0.26 Web → 頭像 → API 建一把，填 V0_URL 與 V0_KEY（或 V0_KEY_FILE）"; bad=1; fi
  if [ -n "${V1_URL:-}" ] && [ "${V1_URL%/}" = "$(v="${V0_URL:-}"; echo "${v%/}")" ]; then red "  ✗ V1_URL 與 V0_URL 是同一個"; bad=1; fi
  fi
  bold "==> 測試檔（$BENCH_FILES）"
  for c in "${CATS[@]}"; do
    n="$(count_files "$BENCH_FILES/$c")"; q="$(count_q "$BENCH_FILES/$c/questions.txt")"
    printf '  %-12s %3s 份檔案、%3s 題  %s\n' "$c" "$n" "$q" "${LABEL[$c]}"
    [ "$n" -gt 0 ] || ylw "    沒有檔案：$0 fetch 從 kb-stack 取最大空間的附件，或自己放進去"
    [ "$q" -gt 0 ] || { [ "${AUTO_QUESTIONS:-0}" -gt 0 ] && echo "    沒有題目：自動從解析結果出 $AUTO_QUESTIONS 題" \
                        || ylw "    沒有題目：只量解析，不量檢索命中"; }
  done
  echo "  報告位置：$OUT/<時間>/"
  [ "$bad" = 0 ] && grn "設定 OK，可以 $0 run all" || { red "有問題，修好再跑"; return 2; }
}

run_one(){  # run_one <類別> <目錄> <先跑的 v1|v0>
  local c="$1" dir="$2" first="$3" rc=0 q=()
  local qf="$BENCH_FILES/$c/questions.txt"
  if [ "$(count_q "$qf")" -gt 0 ]; then q=(--questions-file "$qf")
  elif [ "${AUTO_QUESTIONS:-0}" -gt 0 ]; then q=(--auto-questions "$AUTO_QUESTIONS"); fi
  local -a T1=(--target "$V1_NAME" "$V1_URL" env:BENCH_K_V1 "$V1_PROJECT") T0=(--target "$V0_NAME" "${V0_URL:-}" env:BENCH_K_V0 "${V0_PROJECT:-none}")
  [ -n "${V1_EMBEDDING:-}" ] && T1+=("$V1_EMBEDDING")
  [ -n "${V0_EMBEDDING:-}" ] && T0+=("$V0_EMBEDDING")
  local -a order
  if [ "${ONLY:-}" = v1 ]; then order=("${T1[@]}")
  elif [ "$first" = v1 ]; then order=("${T1[@]}" "${T0[@]}"); else order=("${T0[@]}" "${T1[@]}"); fi
  bold "==> ${LABEL[$c]}（$(count_files "$BENCH_FILES/$c") 份）→ $dir"
  BENCH_K_V1="$V1_KEY" BENCH_K_V0="${V0_KEY:-}" python3 "$BENCH_PY" --files "$BENCH_FILES/$c" "${order[@]}" \
    --label "${LABEL[$c]}" --chunk-method "$CHUNK_METHOD" --top-k "$TOP_K" --retrieval-runs "$RETRIEVAL_RUNS" \
    --timeout "$TIMEOUT" --interval "$INTERVAL" --out "$dir" ${q[@]+"${q[@]}"} \
    $([ "${NO_STATS:-0}" = 1 ] && echo --no-stats) || rc=$?
  return "$rc"
}

cmd_run(){
  load_conf; resolve
  local which="all" twice=0
  while [ $# -gt 0 ]; do
    case "$1" in
      general|complex-pdf|all) which="$1" ;;
      --twice) twice=1 ;;
      *) red "run 不認得：$1（general | complex-pdf | all，--twice）"; exit 2 ;;
    esac
    shift
  done
  cmd_check > /dev/null 2>&1 || { red "設定有問題，先跑 $0 check"; exit 2; }
  local cats=("${CATS[@]}"); [ "$which" = all ] || cats=("$which")
  # 一份測試檔都沒有時不要產生空的總表（看起來像跑完了）
  local have=0 c
  for c in "${cats[@]}"; do [ "$(count_files "$BENCH_FILES/$c")" -gt 0 ] && have=1; done
  if [ "$have" = 0 ]; then
    red "測試檔目錄沒有檔案，沒有東西可以比："
    for c in "${cats[@]}"; do red "    $BENCH_FILES/$c/   （${LABEL[$c]}）"; done
    red "  $0 fetch 會從 kb-stack 取出附件最多的空間的附件放進去（不上傳、不改資料）；或自己放檔案"
    exit 2
  fi
  local stamp; stamp="$(date +%Y%m%d-%H%M%S)"
  local root="$OUT/$stamp" rc=0
  mkdir -p "$root"
  for c in "${cats[@]}"; do
    [ "$(count_files "$BENCH_FILES/$c")" -gt 0 ] || { ylw "  略過 $c：$BENCH_FILES/$c/ 沒有檔案"; continue; }
    run_one "$c" "$root/$c" v1 || rc=1
    # 只測 1.0 時第二次是同樣條件再跑一次（看數字穩不穩）；比較時是相反順序
    [ "$twice" = 1 ] && { run_one "$c" "$root/$c-$([ "${ONLY:-}" = v1 ] && echo repeat || echo reversed)" v0 || rc=1; }
  done
  summarize "$root"
  [ "$rc" = 0 ] && grn "完成：$root/summary.md" || ylw "有版本出錯，見各 report.md：$root"
  return "$rc"
}

summarize(){
  python3 - "$1" "$V1_NAME" "$V0_NAME" "${ONLY:-}" "$BENCH_FILES" <<'PY' > "$1/summary.md"
import json, os, sys
root, n1, n0, only, files_dir = sys.argv[1:6]
solo = only == "v1"
src = ""
try:
    m = json.load(open(os.path.join(files_dir, "manifest.json"), encoding="utf-8"))
    src = f"- 測試檔：kb-stack 空間 `{m['space']}` 的附件（{m['why']}，{m['fetched_at']} 取出，{len(m['files'])} 份；清單 `{files_dir}/manifest.json`）"
except (OSError, ValueError, KeyError):
    src = f"- 測試檔：`{files_dir}`"
if solo:
    L = ["# RAGFlow 1.0 效能報表", "", f"- 結果目錄：`{root}`", src, ""]
else:
    L = [f"# RAGFlow 1.0 與舊版效能比較總表", "", f"- 結果目錄：`{root}`", src,
         f"- 比值 = {n1} ÷ {n0}；時間類 < 1 代表 1.0 比較快", ""]
def g(d, k):
    v = d.get(k)
    return v if isinstance(v, (int, float)) else None
def ratio(a, b):
    return f"{a / b:.2f}" if a is not None and b else "—"
def f(v, unit="", nd=1):
    return "—" if v is None else f"{v:,.{nd}f}{unit}"
def pc(v):
    return "—" if v is None else f"{v:.0%}"
rows = [("全部解析完成（牆鐘）", "wall", " s", 1, True), ("單份解析時間 平均", "dur_avg", " s", 1, True),
        ("單份解析時間 p95", "dur_p95", " s", 1, True), ("吞吐量 MB/分", "mb_per_min", "", 2, False),
        ("chunks", "chunks", "", 0, False), ("檢索延遲 平均", "ret_avg", " ms", 0, True),
        ("檢索延遲 p95", "ret_p95", " ms", 0, True), ("整組記憶體尖峰", "mem_total_peak", " GiB", 2, False)]
for sub in sorted(os.listdir(root)):
    p = os.path.join(root, sub, "summary.json")
    if not os.path.isfile(p):
        continue
    s = json.load(open(p, encoding="utf-8"))
    a, b = s.get(n1, {}), s.get(n0, {})
    hitrow = lambda d: f"{pc(g(d,'hit'))} / {pc(g(d,'hit1'))} / {f(g(d,'mrr'),'',2)}"  # noqa: E731
    if solo:
        L += [f"## {sub}", "", f"| 項目 | {n1}（{a.get('version','?')}） |", "|---|---:|", f"| 解析成功 | {a.get('ok','—')} |",
              f"| 測試檔大小 | {f(g(a, 'mb'), ' MB')} |"]
        for label, k, unit, nd, _ in rows:
            L.append(f"| {label} | {f(g(a, k), unit, nd)} |")
        L.append(f"| 檢索命中率 / 第一名 / MRR（{a.get('judged', 0)} 題） | {hitrow(a)} |")
    else:
        L += [f"## {sub}", "", f"| 項目 | {n1}（{a.get('version','?')}） | {n0}（{b.get('version','?')}） | 比值 |", "|---|---:|---:|---:|",
              f"| 解析成功 | {a.get('ok','—')} | {b.get('ok','—')} | |"]
        for label, k, unit, nd, _ in rows:
            L.append(f"| {label} | {f(g(a, k), unit, nd)} | {f(g(b, k), unit, nd)} | {ratio(g(a, k), g(b, k))} |")
        L.append(f"| 檢索命中率 / 第一名 / MRR | {hitrow(a)} | {hitrow(b)} | |")
    # 依副檔名：每份解析秒數與每 MB 秒數（伺服器記錄的 process_duration）
    try:
        res = json.load(open(os.path.join(root, sub, "result.json"), encoding="utf-8"))
    except (OSError, ValueError):
        res = []
    for r in res:
        if solo and r.get("name") != n1:
            continue
        by = {}
        for x in r.get("files", []):
            if x.get("state") == "done" and isinstance(x.get("process_duration_s"), (int, float)):
                by.setdefault(os.path.splitext(x["file"])[1].lower().lstrip(".") or "?", []).append(x)
        if by:
            L += ["", f"{r['name']} 依副檔名：", "", "| 副檔名 | 份數 | MB | 平均秒數 | 最長秒數 | 每 MB 秒數 |", "|---|---:|---:|---:|---:|---:|"]
            for e, xs in sorted(by.items(), key=lambda kv: -len(kv[1])):
                mb = sum(x["bytes"] for x in xs) / 1048576
                d = [x["process_duration_s"] for x in xs]
                L.append(f"| .{e} | {len(xs)} | {mb:,.1f} | {sum(d)/len(d):,.1f} | {max(d):,.1f} | {(sum(d)/mb if mb else 0):,.1f} |")
        bad = [x for x in r.get("files", []) if x.get("state") not in ("done",)]
        if bad:
            L += ["", f"{r['name']} 沒有成功的檔案：" + "、".join(f"`{x['file']}`（{x.get('state')}）" for x in bad[:15])]
    for name, d in ((n1, a),) if solo else ((n1, a), (n0, b)):
        for e in d.get("errors") or []:
            L.append(f"\n> {name} 錯誤：{e}")
    L += ["", f"細節（各檔案、各容器、每題檢索）：`{os.path.join(root, sub, 'report.md')}`", ""]
L += ["## 怎麼讀", ""] + ([
      "- `-repeat` 是同樣條件再跑一次的結果；兩次接近才可信，差很多代表有背景負載干擾。",
      "- 牆鐘是觸發解析到最後一份完成（含排隊）；單份解析時間是 RAGFlow 記在每份文件上的處理時間。",
      "- 每 MB 秒數可以拿來估全量：乘上 kb-stack `ragflow-migrate.sh plan` 列出的總 MB。",
      "- 檢索命中：沒有 questions.txt 時，題目是從解析出來的 chunks 自動取原文片段，量的是「找不找得回原文」。",
      ""] if solo else [
      "- `-reversed` 是相反順序再跑一次的結果；兩次比值接近才可信，差很多代表有快取或背景負載干擾。",
      "- 一般文件看「單份解析時間」與吞吐量；複雜 PDF 另外看 chunks 數與命中率 —— 表格切壞時 chunks 數會怪、命中率會掉。",
      "- 兩版 embedding 不同時，命中率差異也包含 embedding 的差異。",
      "- 0.x 不在這台時沒有它的記憶體數字。", ""])
print("\n".join(L))
PY
  cat "$1/summary.md"
}

cmd_fetch(){
  load_conf
  local pass=()
  while [ $# -gt 0 ]; do
    case "$1" in
      --space|--max|--max-mb) pass+=("$1" "${2:-}"); shift 2 || { red "$1 後面要接值"; exit 2; } ;;
      *) red "fetch 不認得：$1（--space <slug> --max <每類幾份> --max-mb <單檔上限>）"; exit 2 ;;
    esac
  done
  command -v docker >/dev/null || { red "fetch 要用 docker 從 kb-stack 容器取檔，這台沒有 docker 指令"; exit 2; }
  bold "==> 從 kb-stack 取 Docmost 附件當測試檔 → $BENCH_FILES"
  python3 "$SCAN_PY" fetch --out "$BENCH_FILES" ${pass[@]+"${pass[@]}"} || exit 1
  init_files > /dev/null
  echo "接著：$0 solo all（只測 1.0）或 $0 run all（跟舊版比）"
}

cmd_report(){
  load_conf
  local d="${1:-}"
  [ -n "$d" ] || d="$(ls -1d "$OUT"/*/ 2>/dev/null | sort | tail -1)"
  [ -n "$d" ] && [ -f "${d%/}/summary.md" ] || { red "找不到報告（$OUT）"; exit 1; }
  cat "${d%/}/summary.md"
}

cmd="${1:-help}"; [ $# -gt 0 ] && shift
case "$cmd" in
  init)   cmd_init ;;
  setup)  cmd_setup ;;
  space)  cmd_space "$@" ;;
  check)  cmd_check ;;
  run)    cmd_run "$@" ;;
  solo)   ONLY=v1; cmd_run "$@" ;;
  fetch)  cmd_fetch "$@" ;;
  report) cmd_report "$@" ;;
  help|-h|--help) awk 'NR > 1 && !/^#/ { exit } NR > 1 { sub(/^# ?/, ""); print }' "$0" ;;
  *) red "不認得的動作：$cmd（help 看用法）"; exit 2 ;;
esac
