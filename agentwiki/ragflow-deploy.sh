#!/usr/bin/env bash
# 正式機：在 /opt/AgentWiki 佈局下自動部署 RAGFlow 完整包，或修改 embedding 模型。
# 跟 tar.gz 一起放在 /opt/AgentWiki/bundles/<資料夾>/，從那裡執行；也包在部署目錄裡，給 embedding 用。
#
# 子指令：
#   install    驗證 sha256 → 放好 .env → 檢查 embedding 服務 → 解壓到 ragflow/ → install.sh
#   check      只做檢查，列出 install 會做什麼，不改任何東西
#   embedding  修改已部署的 RAGFlow 用的 embedding（寫進 .env 再跑 setup-models.sh）
#   status     列出部署目錄、.env、容器狀態
#
# install / check 參數：
#   --bundle <tar.gz>        預設：腳本所在目錄唯一的 ragflow-prod-*.tar.gz（不含更新包）
#   --env-file <檔案>        事先準備好的 .env（例如 int_ragflow.env），放到 shared/env/ragflow.env。
#                            沒給時由 gen-env.sh 從包內範本建立
#   --keep-secrets           沿用 --env-file 裡的密碼（預設：全新安裝時清空，讓 gen-env.sh 重新產生）
#   --embedding-url <url>    OpenAI 相容 base URL，要含 /v1；覆蓋 .env 的值
#   --embedding-model <名稱> 跟 embedding 服務 /v1/models 回報的一致
#   --embedding-key <key>    embedding 服務的 key
#   --public-host <主機>     印給 kb-stack 的 RAGFLOW_BASE_URL 用這個主機名（預設本機第一個 IP）
#   --reinstall              部署目錄已存在時：stop.sh 後把它搬到 bak/，重新解壓（資料 volume 保留）
#   --root <目錄>            預設 /opt/AgentWiki
#   -y                       不詢問
#
# embedding 參數：--url、--model（至少給一個）、--key、--max-tokens、--dir <部署目錄>、-y
#
# 例：
#   ./ragflow-deploy.sh check   --env-file int_ragflow.env
#   ./ragflow-deploy.sh install --env-file int_ragflow.env --public-host 10.1.2.3
#   /opt/AgentWiki/ragflow/ragflow-prod-v1.0.0/ragflow-deploy.sh embedding \
#       --url http://<embedding主機>:<埠>/v1 --model BAAI/bge-m3
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"

bold(){ printf '\033[1m%s\033[0m\n' "$*"; }
grn(){ printf '\033[32m%s\033[0m\n' "$*"; }
ylw(){ printf '\033[33m%s\033[0m\n' "$*"; }
red(){ printf '\033[31m%s\033[0m\n' "$*" >&2; }
die(){ red "$*"; exit 1; }

# 全新安裝時清空的鍵：gen-env.sh 會重新產生前五個（ADMIN_DEFAULT_PASSWORD 跟著 DEFAULT_SUPERUSER_PASSWORD），
# setup-models.sh 會重新產生服務帳號密碼與 API key。子網路是上一台主機挑的，換主機要重挑。
FRESH_CLEAR=(ELASTIC_PASSWORD MYSQL_PASSWORD MINIO_PASSWORD REDIS_PASSWORD DEFAULT_SUPERUSER_PASSWORD
  ADMIN_DEFAULT_PASSWORD RAGFLOW_SERVICE_USER_PASSWORD RAGFLOW_KB_API_KEY RAGFLOW_NETWORK_SUBNET_PICKED)

getv(){ { grep -E "^$2=" "$1" 2>/dev/null || true; } | tail -1 | cut -d= -f2-; }
# 有就取代、沒有就附加；用 cat 覆寫，保留 symlink 與 600 權限
set_kv(){ local f="$1" k="$2" v="$3"; if grep -qE "^${k}=" "$f"; then
  awk -v k="$k" -v v="$v" -F= 'BEGIN{OFS="="} $1==k{print k"="v; next} {print}' "$f" > "$f.tmp" && cat "$f.tmp" > "$f" && rm -f "$f.tmp"
  else printf "%s=%s\n" "$k" "$v" >> "$f"; fi; }
confirm(){ [ "$ASSUME_YES" = "1" ] && return 0; [ -t 0 ] || die "非互動模式請加 -y"
  printf '%s [y/N] ' "$1"; read -r a; case "$a" in y|Y|yes|YES) return 0 ;; *) echo "取消"; exit 1 ;; esac; }

CMD="${1:-}"; [ $# -gt 0 ] && shift
case "$CMD" in install|check|embedding|status) ;; -h|--help|"") sed -n '2,31p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
  *) die "不認得的子指令：$CMD（install / check / embedding / status）" ;; esac

ROOT=/opt/AgentWiki; BUNDLE_TGZ=""; ENV_SRC=""; KEEP_SECRETS=0; REINSTALL=0; ASSUME_YES=0
EMB_URL=""; EMB_MODEL=""; EMB_KEY=""; EMB_MAXTOK=""; PUBLIC_HOST=""; DIR=""
while [ $# -gt 0 ]; do
  case "$1" in
    --bundle) BUNDLE_TGZ="${2:?}"; shift ;;
    --env-file) ENV_SRC="${2:?}"; shift ;;
    --keep-secrets) KEEP_SECRETS=1 ;;
    --embedding-url|--url) EMB_URL="${2:?}"; shift ;;
    --embedding-model|--model) EMB_MODEL="${2:?}"; shift ;;
    --embedding-key|--key) EMB_KEY="${2:?}"; shift ;;
    --max-tokens) EMB_MAXTOK="${2:?}"; shift ;;
    --public-host) PUBLIC_HOST="${2:?}"; shift ;;
    --reinstall) REINSTALL=1 ;;
    --root) ROOT="${2:?}"; shift ;;
    --dir) DIR="${2:?}"; shift ;;
    -y) ASSUME_YES=1 ;;
    *) die "不認得的參數：$1（--help 看用法）" ;;
  esac
  shift
done
STORE="$ROOT/shared/env/ragflow.env"
# 記錄 store 是從哪一份 --env-file 複製來的（sha256）。重跑同一行指令時 store 已被清空重產、跟來源不同，
# 靠這個判斷「是同一份來源」而不是「有人換了一份」
STORE_SRC="$ROOT/shared/env/.ragflow.env.source"
HISTORY="$ROOT/shared/state/deploy-history.log"

# 部署目錄：--dir，或腳本自己就在部署目錄裡，或 ragflow/ 底下唯一一個有 docker/.env 的
find_deploy_dir(){
  if [ -n "$DIR" ]; then (cd "$DIR" && pwd); return; fi
  if [ -e "$HERE/docker/.env" ]; then echo "$HERE"; return; fi
  local c=() d
  for d in "$ROOT"/ragflow/ragflow-prod-*/; do [ -e "$d/docker/.env" ] && c+=("${d%/}"); done
  [ "${#c[@]}" -eq 1 ] || die "找不到唯一的部署目錄（${#c[@]} 個），請用 --dir 指定"
  echo "${c[0]}"
}

# ======================================================================== status
if [ "$CMD" = "status" ]; then
  D="$(find_deploy_dir)"; E="$D/docker/.env"
  echo "部署目錄 : $D"
  echo "docker/.env : $(readlink "$E" 2>/dev/null || echo '一般檔')"
  [ -f "$D/BUILD_INFO" ] && echo "版本 : $(getv "$D/BUILD_INFO" VERSION)  commit $(getv "$D/BUILD_INFO" GIT_COMMIT)"
  echo "embedding : $(getv "$E" RAGFLOW_SETUP_EMBEDDING_MODEL) ← $(getv "$E" RAGFLOW_SETUP_EMBEDDING_BASE_URL)"
  echo "kb-stack 識別 : $(getv "$E" RAGFLOW_SETUP_EMBEDDING_MODEL)@$(getv "$E" RAGFLOW_SETUP_INSTANCE)@$(getv "$E" RAGFLOW_SETUP_PROVIDER)"
  P="$(getv "$E" COMPOSE_PROJECT_NAME)"; P="${P:-ragflow-v100}"
  (cd "$D/docker" && docker compose -p "$P" --env-file .env -f docker-compose.yml ps)
  exit 0
fi

# ======================================================================== embedding
probe_embedding(){  # $1 base URL, $2 model；只警告：主機連得到不代表容器連得到，反之亦然
  local url="${1%/}" model="$2" body
  command -v curl >/dev/null 2>&1 || { ylw "  ⚠ 沒有 curl，略過 embedding 服務檢查"; return 0; }
  if ! body="$(curl -fsS -m 10 "$url/models" 2>/dev/null)"; then
    ylw "  ⚠ 從這台主機連不到 $url/models（setup-models.sh 是從 RAGFlow 容器連，結果可能不同）"; return 0
  fi
  if printf '%s' "$body" | grep -qF "\"$model\""; then grn "  ✓ embedding 服務有模型「$model」"
  else ylw "  ⚠ $url/models 沒有列出「$model」，名稱要跟服務回報的一字不差：$(printf '%s' "$body" | head -c 300)"; fi
}

if [ "$CMD" = "embedding" ]; then
  [ -n "$EMB_URL$EMB_MODEL$EMB_KEY$EMB_MAXTOK" ] || die "至少給 --url / --model / --key / --max-tokens 其中一個"
  D="$(find_deploy_dir)"; E="$D/docker/.env"
  OLD_URL="$(getv "$E" RAGFLOW_SETUP_EMBEDDING_BASE_URL)"; OLD_MODEL="$(getv "$E" RAGFLOW_SETUP_EMBEDDING_MODEL)"
  NEW_URL="${EMB_URL:-$OLD_URL}"; NEW_MODEL="${EMB_MODEL:-$OLD_MODEL}"
  bold "==> embedding：$D"
  echo "  base URL : ${OLD_URL:-（空）} → $NEW_URL"
  echo "  model    : ${OLD_MODEL:-（空）} → $NEW_MODEL"
  probe_embedding "$NEW_URL" "$NEW_MODEL"
  confirm "寫進 $(readlink -f "$E") 並執行 setup-models.sh？"
  [ -n "$EMB_URL" ] && set_kv "$E" RAGFLOW_SETUP_EMBEDDING_BASE_URL "$EMB_URL"
  [ -n "$EMB_MODEL" ] && set_kv "$E" RAGFLOW_SETUP_EMBEDDING_MODEL "$EMB_MODEL"
  [ -n "$EMB_KEY" ] && set_kv "$E" RAGFLOW_SETUP_EMBEDDING_API_KEY "$EMB_KEY"
  [ -n "$EMB_MAXTOK" ] && set_kv "$E" RAGFLOW_SETUP_EMBEDDING_MAX_TOKENS "$EMB_MAXTOK"
  SM=(); [ -n "$PUBLIC_HOST" ] && SM+=(--public-host "$PUBLIC_HOST")
  (cd "$D" && ./setup-models.sh ${SM[@]+"${SM[@]}"})
  if [ -n "$EMB_MODEL" ] && [ "$EMB_MODEL" != "$OLD_MODEL" ]; then
    ylw "模型換了：新的 dataset 才會用「$EMB_MODEL」，已經建立、已經切好的 dataset 仍是舊模型。"
    ylw "kb-stack 的 RAGFLOW_EMBEDDING_MODEL 要改成上面印出的新值，並重建 kb-stack 容器（docker compose up -d）。"
  fi
  exit 0
fi

# ======================================================================== install / check
bold "==> 計畫（root：$ROOT）"
# ---- 找包 ----
if [ -z "$BUNDLE_TGZ" ]; then
  mapfile -t C < <(find "$HERE" -maxdepth 1 -name 'ragflow-prod-*.tar.gz' ! -name 'ragflow-prod-update-*' | sort)
  [ "${#C[@]}" -eq 1 ] || die "$HERE 裡有 ${#C[@]} 個 ragflow-prod-*.tar.gz，請用 --bundle 指定"
  BUNDLE_TGZ="${C[0]}"
fi
[ -f "$BUNDLE_TGZ" ] || die "找不到 $BUNDLE_TGZ"
BUNDLE_TGZ="$(cd "$(dirname "$BUNDLE_TGZ")" && pwd)/$(basename "$BUNDLE_TGZ")"
BUNDLE="$(basename "$BUNDLE_TGZ" .tar.gz)"
DEPLOY="$ROOT/ragflow/$BUNDLE"
echo "  包       : $BUNDLE_TGZ"
echo "  部署目錄 : $DEPLOY"
echo "  .env     : $STORE"

FAIL=0
# ---- sha256 ----
SHA="$BUNDLE_TGZ.sha256"
if [ -f "$SHA" ]; then
  if (cd "$(dirname "$SHA")" && sha256sum -c --quiet "$(basename "$SHA")" >/dev/null 2>&1); then grn "  ✓ sha256"
  else red "  ✗ sha256 不符：檔案在傳輸中損壞，請重傳"; FAIL=1; fi
else ylw "  ⚠ 找不到 $(basename "$SHA")，無法驗證"; fi
[ "$(tar -tzf "$BUNDLE_TGZ" 2>/dev/null | head -1)" = "$BUNDLE/" ] || { red "  ✗ 包的頂層目錄不是 $BUNDLE/"; FAIL=1; }

# ---- .env ----
if [ -n "$ENV_SRC" ]; then
  [ -f "$ENV_SRC" ] || die "找不到 --env-file $ENV_SRC"
  ENV_SRC="$(cd "$(dirname "$ENV_SRC")" && pwd)/$(basename "$ENV_SRC")"
fi
PROJECT_FROM="${ENV_SRC:-$STORE}"
PROJECT="$(getv "$PROJECT_FROM" COMPOSE_PROJECT_NAME)"; PROJECT="${PROJECT:-ragflow-v100}"
VOLS="$(docker volume ls -q --filter "label=com.docker.compose.project=$PROJECT" 2>/dev/null || true)"
HAS_DATA=0; [ -n "$VOLS" ] && HAS_DATA=1
echo "  compose project : $PROJECT（既有資料 volume：$( [ "$HAS_DATA" = 1 ] && echo "$(echo "$VOLS" | wc -l) 個" || echo 無)）"

ENV_ACTION="none"
if [ -f "$STORE" ]; then
  if [ -n "$ENV_SRC" ] && ! cmp -s "$ENV_SRC" "$STORE" \
     && [ "$(cat "$STORE_SRC" 2>/dev/null)" = "$(sha256sum "$ENV_SRC" | cut -d' ' -f1)" ]; then
    echo "  .env 動作 : 沿用既有的 $STORE（之前就是從這份 $(basename "$ENV_SRC") 建立的，帳密不變）"
  elif [ -n "$ENV_SRC" ] && ! cmp -s "$ENV_SRC" "$STORE"; then
    red "  ✗ $STORE 已存在且內容跟 $ENV_SRC 不同。這台已經裝過，不覆寫帳密。"
    red "    要沿用現有的就拿掉 --env-file；確定要換，先自己把 $STORE 搬到 $ROOT/bak/"
    FAIL=1
  else echo "  .env 動作 : 沿用既有的 $STORE（帳密不變）"; fi
elif [ -n "$ENV_SRC" ]; then
  if [ "$HAS_DATA" = 1 ] && [ "$KEEP_SECRETS" = 0 ]; then
    red "  ✗ 已有 $PROJECT 的資料 volume，但沒有 $STORE。密碼只在初始化時生效，清空重產會連不上既有資料。"
    red "    $ENV_SRC 就是當初那份的話加 --keep-secrets；否則先處理既有資料"
    FAIL=1
  elif [ "$KEEP_SECRETS" = 1 ]; then ENV_ACTION="copy"; echo "  .env 動作 : 複製 $ENV_SRC（沿用裡面的密碼）"
  else ENV_ACTION="copy-fresh"; echo "  .env 動作 : 複製 $ENV_SRC，清空密碼與 API key 讓這台重新產生（--keep-secrets 可保留）"; fi
else
  echo "  .env 動作 : 由 gen-env.sh 從包內範本建立（帳密自動產生）"
fi

# ---- 部署目錄 ----
DIR_ACTION="extract"
if [ -d "$DEPLOY" ]; then
  if [ "$REINSTALL" = 1 ]; then DIR_ACTION="reinstall"; echo "  部署目錄已存在：stop.sh → 搬到 $ROOT/bak/ → 重新解壓（資料 volume 保留）"
  else DIR_ACTION="reuse"; echo "  部署目錄已存在：不重新解壓，直接在裡面重跑 install.sh（--reinstall 可重新解壓）"; fi
fi

# ---- embedding ----
EFF_URL="${EMB_URL:-$(getv "${ENV_SRC:-$STORE}" RAGFLOW_SETUP_EMBEDDING_BASE_URL)}"
EFF_MODEL="${EMB_MODEL:-$(getv "${ENV_SRC:-$STORE}" RAGFLOW_SETUP_EMBEDDING_MODEL)}"
if [ -n "$EFF_URL" ] && [ -n "$EFF_MODEL" ]; then
  echo "  embedding : $EFF_MODEL ← $EFF_URL"
  probe_embedding "$EFF_URL" "$EFF_MODEL"
else
  ylw "  ⚠ 沒有 embedding 設定：會裝到啟動為止，之後用 ./ragflow-deploy.sh embedding --url ... --model ... 補"
fi

# ---- 權限 ----
# check 不建立任何東西：目錄不存在時看最近一層存在的上層目錄寫不寫得進去
for d in "$ROOT/ragflow" "$ROOT/shared/env"; do
  p="$d"; while [ ! -d "$p" ]; do p="$(dirname "$p")"; done
  if [ ! -w "$p" ]; then
    if [ "$p" = "$d" ]; then red "  ✗ $d 寫不進去：sudo chown $(id -un) $d"
    else red "  ✗ 無法建立 $d：sudo mkdir -p $d && sudo chown $(id -un) $d"; fi
    FAIL=1
  fi
done

[ "$FAIL" = 0 ] || die "檢查沒過，什麼都沒改。"
if [ "$CMD" = "check" ]; then
  grn "檢查通過（check 不做任何修改）。系統層面的前置條件（vm.max_map_count、架構、磁碟）由 install.sh 檢查。"
  exit 0
fi
confirm "照上面的計畫安裝？"

# ======================================================================== 執行
bold "==> [1/4] .env"
mkdir -p "$ROOT/shared/env"
case "$ENV_ACTION" in
  copy|copy-fresh)
    install -m 600 "$ENV_SRC" "$STORE"
    sha256sum "$ENV_SRC" | cut -d' ' -f1 > "$STORE_SRC"
    if [ "$ENV_ACTION" = "copy-fresh" ]; then
      for k in "${FRESH_CLEAR[@]}"; do grep -qE "^${k}=" "$STORE" && set_kv "$STORE" "$k" ""; done
      echo "  已清空：${FRESH_CLEAR[*]}"
    fi
    grn "  $STORE（600）" ;;
  *) echo "  不變" ;;
esac

bold "==> [2/4] 部署目錄"
mkdir -p "$ROOT/ragflow"
if [ "$DIR_ACTION" = "reinstall" ]; then
  [ -x "$DEPLOY/stop.sh" ] && [ -e "$DEPLOY/docker/.env" ] && (cd "$DEPLOY" && ./stop.sh) || true
  BK="$ROOT/bak/ragflow-$BUNDLE-$(date +%Y%m%d-%H%M%S)"; mkdir -p "$ROOT/bak"
  mv "$DEPLOY" "$BK"; echo "  舊目錄搬到 $BK"
fi
if [ "$DIR_ACTION" != "reuse" ]; then
  tar -xzf "$BUNDLE_TGZ" -C "$ROOT/ragflow/"
  grn "  解壓到 $DEPLOY"
else echo "  沿用 $DEPLOY"; fi

bold "==> [3/4] install.sh"
IA=(--skip-sha -y)
[ -n "$EMB_URL" ] && IA+=(--embedding-url "$EMB_URL")
[ -n "$EMB_MODEL" ] && IA+=(--embedding-model "$EMB_MODEL")
[ -n "$EMB_KEY" ] && IA+=(--embedding-key "$EMB_KEY")
[ -n "$PUBLIC_HOST" ] && IA+=(--public-host "$PUBLIC_HOST")
# 讓 gen-env.sh 用這個 root 的集中位置（--root 不是 /opt/AgentWiki 時也一致）
(cd "$DEPLOY" && RAGFLOW_ENV_STORE="$STORE" ./install.sh "${IA[@]}")

bold "==> [4/4] 部署紀錄"
if mkdir -p "$(dirname "$HISTORY")" 2>/dev/null && [ -w "$(dirname "$HISTORY")" ]; then
  printf '%s\t%s\t%s\t%s\t%s\n' "$(date -u +%FT%TZ)" "$BUNDLE" "RAGFLOW" "$(basename "$BUNDLE_TGZ")" \
    "ragflow=$(getv "$DEPLOY/BUILD_INFO" GIT_COMMIT)" >> "$HISTORY"
  echo "  寫入 $HISTORY"
else ylw "  ⚠ $HISTORY 寫不進去，略過"; fi
grn "完成。帳密：$DEPLOY/gen-env.sh --show；狀態：$DEPLOY/ragflow-deploy.sh status"
