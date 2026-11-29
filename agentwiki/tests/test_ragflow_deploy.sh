#!/usr/bin/env bash
# ragflow-deploy.sh 的封閉測試：假的 docker / curl、假的完整包（install.sh 等換成記錄參數的樁），
# 不需要真的 RAGFlow。用法：bash agentwiki/tests/test_ragflow_deploy.sh
set -uo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
SCRIPT="$HERE/../ragflow-deploy.sh"
WORK="$(mktemp -d)"; trap 'rm -rf "$WORK"' EXIT
PASS=0; FAILN=0
ok(){ PASS=$((PASS+1)); echo "  ok   $1"; }
ng(){ FAILN=$((FAILN+1)); echo "  FAIL $1"; [ -n "${2:-}" ] && printf '%s\n' "$2" | sed 's/^/       /'; }

# ---- 假指令 ----
mkdir -p "$WORK/bin"
cat > "$WORK/bin/docker" <<'EOF'
#!/usr/bin/env bash
echo "docker $*" >> "$FAKE_LOG"
if [ "$1 $2" = "volume ls" ]; then [ -n "${FAKE_VOLS:-}" ] && printf '%s\n' $FAKE_VOLS; fi
case " $* " in *" printenv "*) [ -f "${FAKE_PRINTENV:-/nonexistent}" ] && cat "$FAKE_PRINTENV" ;; esac
exit 0
EOF
cat > "$WORK/bin/curl" <<'EOF'
#!/usr/bin/env bash
[ "${FAKE_CURL:-ok}" = "ok" ] || exit 7
echo '{"object":"list","data":[{"id":"BAAI/bge-m3","object":"model"}]}'
EOF
chmod +x "$WORK/bin/"*
export PATH="$WORK/bin:$PATH"

# ---- 假的完整包 ----
make_bundle(){  # $1 目的資料夾
  local s="$WORK/stage/ragflow-prod-v9.9.9"; rm -rf "$WORK/stage"; mkdir -p "$s/docker"
  # install.sh 樁：模擬 gen-env.sh（沿用 / 建立集中 .env、補空的密碼）+ 記錄參數
  cat > "$s/install.sh" <<'EOF'
#!/usr/bin/env bash
cd "$(dirname "$0")"
echo "install.sh $* STORE=$RAGFLOW_ENV_STORE" >> "$FAKE_LOG"
[ -f "$RAGFLOW_ENV_STORE" ] || printf 'COMPOSE_PROJECT_NAME=ragflow-v100\nELASTIC_PASSWORD=\n' > "$RAGFLOW_ENV_STORE"
ln -sfn "$RAGFLOW_ENV_STORE" docker/.env
sed -i -E 's/^(ELASTIC_PASSWORD|MYSQL_PASSWORD)=$/\1=generated/' "$RAGFLOW_ENV_STORE"
EOF
  printf '#!/usr/bin/env bash\necho "setup-models.sh $*" >> "$FAKE_LOG"\n' > "$s/setup-models.sh"
  printf '#!/usr/bin/env bash\necho "stop.sh" >> "$FAKE_LOG"\n' > "$s/stop.sh"
  chmod +x "$s/"*.sh
  printf 'VERSION=v9.9.9\nGIT_COMMIT=abc1234\n' > "$s/BUILD_INFO"
  mkdir -p "$1"
  tar -czf "$1/ragflow-prod-v9.9.9.tar.gz" -C "$WORK/stage" ragflow-prod-v9.9.9
  (cd "$1" && sha256sum ragflow-prod-v9.9.9.tar.gz > ragflow-prod-v9.9.9.tar.gz.sha256)
  cp "$SCRIPT" "$1/"
}
ENVSRC="$WORK/int_ragflow.env"
cat > "$ENVSRC" <<'EOF'
COMPOSE_PROJECT_NAME=ragflow-v100
DEFAULT_SUPERUSER_EMAIL=ops@example.com
ELASTIC_PASSWORD=fromfile1
MYSQL_PASSWORD=fromfile2
DEFAULT_SUPERUSER_PASSWORD=fromfile3
RAGFLOW_SERVICE_USER_PASSWORD=fromfile4
RAGFLOW_KB_API_KEY=ragflow-oldkey
RAGFLOW_NETWORK_SUBNET_PICKED=172.16.120.0/24
RAGFLOW_SETUP_EMBEDDING_BASE_URL=http://emb:28080/v1
RAGFLOW_SETUP_EMBEDDING_MODEL=BAAI/bge-m3
SVR_HTTP_PORT=19383
EOF

fresh(){  # 每個情境一個乾淨的 root
  ROOT="$WORK/root-$1"; B="$ROOT/bundles/ragflow-v9"; rm -rf "$ROOT"; make_bundle "$B"
  export FAKE_LOG="$WORK/log-$1"; : > "$FAKE_LOG"; unset FAKE_VOLS FAKE_CURL
}
run(){ OUT="$("$B/ragflow-deploy.sh" "$@" --root "$ROOT" 2>&1)"; RC=$?; }
STORE_OF(){ echo "$ROOT/shared/env/ragflow.env"; }

echo "1) 全新安裝 + --env-file：複製、清空密碼、解壓、呼叫 install.sh、寫紀錄"
fresh t1; run install --env-file "$ENVSRC" --public-host 10.0.0.9 -y
S="$(STORE_OF)"
[ "$RC" = 0 ] && ok "exit 0" || ng "exit $RC" "$OUT"
[ "$(stat -c %a "$S" 2>/dev/null)" = 600 ] && ok ".env 權限 600" || ng ".env 權限"
grep -qx 'DEFAULT_SUPERUSER_PASSWORD=' "$S" && grep -qx 'RAGFLOW_SERVICE_USER_PASSWORD=' "$S" \
  && grep -qx 'RAGFLOW_KB_API_KEY=' "$S" && grep -qx 'RAGFLOW_NETWORK_SUBNET_PICKED=' "$S" \
  && ok "密碼、API key、子網路已清空" || ng "清空" "$(cat "$S")"
grep -qx 'ELASTIC_PASSWORD=generated' "$S" && ok "install.sh（gen-env）重新產生了清空的密碼" || ng "重新產生"
grep -qx 'DEFAULT_SUPERUSER_EMAIL=ops@example.com' "$S" && grep -qx 'SVR_HTTP_PORT=19383' "$S" \
  && grep -qx 'RAGFLOW_SETUP_EMBEDDING_MODEL=BAAI/bge-m3' "$S" && ok "非密碼的設定保留" || ng "設定保留"
[ -L "$ROOT/ragflow/ragflow-prod-v9.9.9/docker/.env" ] && ok "解壓到 ragflow/，docker/.env 是 symlink" || ng "解壓"
grep -q 'install.sh --skip-sha -y --public-host 10.0.0.9 STORE='"$S" "$FAKE_LOG" && ok "install.sh 參數正確" \
  || ng "install.sh 參數" "$(cat "$FAKE_LOG")"
grep -qP '\tragflow-prod-v9.9.9\tRAGFLOW\tragflow-prod-v9.9.9.tar.gz\tragflow=abc1234$' "$ROOT/shared/state/deploy-history.log" \
  && ok "deploy-history.log 一行" || ng "deploy-history" "$(cat "$ROOT/shared/state/deploy-history.log" 2>&1)"
grep -q '✓ embedding 服務有模型「BAAI/bge-m3」' <<<"$OUT" && ok "檢查 embedding 服務的模型清單" || ng "embedding 檢查" "$OUT"

echo "2) --keep-secrets：密碼原樣沿用"
fresh t2; run install --env-file "$ENVSRC" --keep-secrets -y
cmp -s "$ENVSRC" <(grep -v '^$' "$(STORE_OF)") && ok "內容跟 --env-file 相同" || ng "keep-secrets" "$(diff "$ENVSRC" "$(STORE_OF)")"

echo "3) 已經裝過、--env-file 內容不同：拒絕，什麼都不改"
fresh t3; mkdir -p "$ROOT/shared/env"; echo 'ELASTIC_PASSWORD=existing' > "$(STORE_OF)"
run install --env-file "$ENVSRC" -y
[ "$RC" != 0 ] && grep -qx 'ELASTIC_PASSWORD=existing' "$(STORE_OF)" && [ ! -d "$ROOT/ragflow/ragflow-prod-v9.9.9" ] \
  && ! grep -q install.sh "$FAKE_LOG" && ok "拒絕且未修改" || ng "應拒絕" "$OUT"

echo "4) 有資料 volume 但沒有 .env、沒加 --keep-secrets：拒絕"
fresh t4; export FAKE_VOLS="ragflow-v100_mysql_data ragflow-v100_esdata01"
run install --env-file "$ENVSRC" -y
[ "$RC" != 0 ] && [ ! -f "$(STORE_OF)" ] && grep -q 'keep-secrets' <<<"$OUT" && ok "拒絕並提示 --keep-secrets" || ng "應拒絕" "$OUT"

echo "5) sha256 不符：拒絕"
fresh t5; sed -i 's/^./0/' "$B/ragflow-prod-v9.9.9.tar.gz.sha256"
run install --env-file "$ENVSRC" -y
[ "$RC" != 0 ] && grep -q 'sha256 不符' <<<"$OUT" && [ ! -f "$(STORE_OF)" ] && ok "拒絕" || ng "sha256" "$OUT"

echo "6) check：不建立任何目錄或檔案"
fresh t6; run check --env-file "$ENVSRC"
[ "$RC" = 0 ] && [ ! -e "$ROOT/ragflow" ] && [ ! -e "$ROOT/shared" ] && ! grep -q install.sh "$FAKE_LOG" \
  && ok "check 通過且零修改" || ng "check" "$OUT $(ls "$ROOT")"

echo "7) 重跑：部署目錄已存在 → 不重新解壓，.env 沿用"
fresh t7; run install --env-file "$ENVSRC" -y; first="$(cat "$(STORE_OF)")"
touch "$ROOT/ragflow/ragflow-prod-v9.9.9/marker"
# 同一行指令重跑：store 已被清空重產、跟 --env-file 不同，但來源是同一份 → 沿用
run install --env-file "$ENVSRC" -y
[ "$RC" = 0 ] && grep -q '之前就是從這份' <<<"$OUT" && ok "同一份 --env-file 重跑會沿用" || ng "重跑被擋" "$OUT"
# 換了一份內容不同的 --env-file → 擋
sed 's/ops@example.com/other@example.com/' "$ENVSRC" > "$WORK/other.env"
run install --env-file "$WORK/other.env" -y
[ "$RC" != 0 ] && ok "換一份不同的 --env-file 會被擋" || ng "應擋" "$OUT"
run install -y
[ "$RC" = 0 ] && [ -e "$ROOT/ragflow/ragflow-prod-v9.9.9/marker" ] && [ "$(cat "$(STORE_OF)")" = "$first" ] \
  && [ "$(grep -c '^install.sh' "$FAKE_LOG")" = 3 ] && ok "沒重新解壓、帳密不變、install.sh 重跑" || ng "重跑" "$OUT"

echo "8) --reinstall：stop.sh、舊目錄搬到 bak/、重新解壓"
run install --reinstall -y
[ "$RC" = 0 ] && grep -q '^stop.sh' "$FAKE_LOG" && ls -d "$ROOT"/bak/ragflow-ragflow-prod-v9.9.9-* >/dev/null 2>&1 \
  && [ ! -e "$ROOT/ragflow/ragflow-prod-v9.9.9/marker" ] && ok "reinstall" || ng "reinstall" "$OUT"

echo "9) embedding：寫進 .env（經 symlink）並呼叫 setup-models.sh"
run embedding --model new-model --url http://emb2:8001/v1 --max-tokens 2048 -y
S="$(STORE_OF)"
[ "$RC" = 0 ] && grep -qx 'RAGFLOW_SETUP_EMBEDDING_MODEL=new-model' "$S" \
  && grep -qx 'RAGFLOW_SETUP_EMBEDDING_BASE_URL=http://emb2:8001/v1' "$S" \
  && grep -qx 'RAGFLOW_SETUP_EMBEDDING_MAX_TOKENS=2048' "$S" && ok "寫入集中 .env" || ng "embedding 寫入" "$OUT"
[ -L "$ROOT/ragflow/ragflow-prod-v9.9.9/docker/.env" ] && ok "symlink 保留" || ng "symlink 被覆蓋"
grep -q '^setup-models.sh' "$FAKE_LOG" && ok "呼叫 setup-models.sh" || ng "setup-models"
grep -q '沒有列出「new-model」' <<<"$OUT" && grep -q 'RAGFLOW_EMBEDDING_MODEL' <<<"$OUT" \
  && ok "警告模型不在服務清單、提醒 kb-stack 要改" || ng "embedding 警告" "$OUT"

echo "10) 連不到 embedding 服務只警告，不擋"
fresh t10; export FAKE_CURL=fail; run install --env-file "$ENVSRC" -y
[ "$RC" = 0 ] && grep -q '連不到' <<<"$OUT" && ok "只警告" || ng "curl fail" "$OUT"

echo "11) upload-limit：不給 --size 只顯示，不改 .env、不碰容器"
fresh t11; run install --env-file "$ENVSRC" -y; S="$(STORE_OF)"; before="$(cat "$S")"; : > "$FAKE_LOG"
run upload-limit
[ "$RC" = 0 ] && [ "$(cat "$S")" = "$before" ] && grep -q '128 MiB （預設）' <<<"$OUT" && grep -q '1024 MiB （預設）' <<<"$OUT" \
  && ! grep -q ' up -d' "$FAKE_LOG" && ok "顯示預設值、零修改" || ng "只顯示" "$OUT"

echo "12) upload-limit --size 512M：寫單檔上限、總上限不夠才調、備份、只重建 API 容器並確認"
export FAKE_PRINTENV="$WORK/printenv-t11"; echo 536870912 > "$FAKE_PRINTENV"; export UL_POLL_SEC=0
run upload-limit --size 512M -y
[ "$RC" = 0 ] && grep -qx 'MAX_DOCUMENT_UPLOAD_SIZE=536870912' "$S" && ! grep -q '^MAX_MULTIPART_CONTENT_LENGTH=' "$S" \
  && ok "寫入 512 MiB，1 GiB 總上限夠放不改" || ng "512M" "$OUT $(cat "$S")"
[ -L "$ROOT/ragflow/ragflow-prod-v9.9.9/docker/.env" ] && [ "$(stat -c %a "$S")" = 600 ] && ok "symlink 與 600 保留" || ng "symlink/權限"
BK="$(ls "$S".bak-* 2>/dev/null | head -1)"
[ -n "$BK" ] && [ "$(cat "$BK")" = "$before" ] && [ "$(stat -c %a "$BK")" = 600 ] && ok "改之前的 .env 備份（600）" || ng "備份" "$(ls "$ROOT/shared/env")"
grep -q 'compose -p ragflow-v100 --env-file .env -f docker-compose.yml up -d --no-deps ragflow-cpu' "$FAKE_LOG" \
  && ok "只重建 ragflow-cpu" || ng "重建" "$(cat "$FAKE_LOG")"
grep -q '✓ 容器讀到的單檔上限：512 MiB' <<<"$OUT" && grep -q 'mirror backfill --reset' <<<"$OUT" \
  && ok "確認容器讀到新值、提示重送" || ng "確認" "$OUT"

echo "13) upload-limit 同一個值、容器也是：什麼都不做"
: > "$FAKE_LOG"; n="$(ls "$S".bak-* | wc -l)"
run upload-limit --size 536870912 -y
[ "$RC" = 0 ] && grep -q '什麼都不用做' <<<"$OUT" && ! grep -q ' up -d' "$FAKE_LOG" && [ "$(ls "$S".bak-* | wc -l)" = "$n" ] \
  && ok "不寫、不重建、不再備份" || ng "冪等" "$OUT"

echo "14) upload-limit --size 2G：總上限一起調大、警告 nginx；--no-restart 不碰容器"
: > "$FAKE_LOG"; run upload-limit --size 2G --no-restart -y
[ "$RC" = 0 ] && grep -qx 'MAX_DOCUMENT_UPLOAD_SIZE=2147483648' "$S" && grep -qx 'MAX_MULTIPART_CONTENT_LENGTH=2164260864' "$S" \
  && ok "總上限 = 單檔 + 16 MiB" || ng "2G" "$OUT $(cat "$S")"
grep -q '1024M' <<<"$OUT" && ! grep -q ' up -d' "$FAKE_LOG" && grep -q 'up -d --no-deps ragflow-cpu' <<<"$OUT" \
  && ok "nginx 警告、沒重建、印出手動指令" || ng "no-restart" "$OUT"

echo "15) upload-limit 舊名 MAX_CONTENT_LENGTH 也算數；看不懂的大小拒絕"
fresh t15; run install --env-file "$ENVSRC" -y; S="$(STORE_OF)"; echo 'MAX_CONTENT_LENGTH=209715200' >> "$S"
run upload-limit --size 512M --no-restart -y
grep -qx 'MAX_MULTIPART_CONTENT_LENGTH=553648128' "$S" && ok "舊名 200 MiB 不夠 → 調到 528 MiB" || ng "舊名" "$OUT"
before="$(cat "$S")"; run upload-limit --size 1.5G -y
[ "$RC" != 0 ] && grep -q '看不懂' <<<"$OUT" && [ "$(cat "$S")" = "$before" ] && ok "1.5G 拒絕、不改" || ng "拒絕" "$OUT"

echo
echo "通過 $PASS，失敗 $FAILN"
[ "$FAILN" = 0 ]
