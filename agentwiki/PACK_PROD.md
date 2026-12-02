# RAGFlow 離線打包流程（agentwiki/pack-prod.sh）

把 RAGFlow（官方 v1.0.0 原始碼 build 出的 app image）連同所有相依 image 與部署檔打包成單一
`.tar.gz`，搬到內網主機**離線部署**。目標機不需連網、不需原始碼。做法比照
`docmost/pack-prod.sh`（見 `docmost/PACK_PROD.md`）。

這個目錄是 AgentWiki 自己加的，其他檔案都是上游原樣。打包產物在 `<repo>/dist/`，已被上游的
`.gitignore` 忽略。

## 流程總覽

```
══════════════ 建置機（ragflow/ 原始碼，需連外網）══════════════
 分支 agentwiki/v1.0.0（= 官方 tag v1.0.0 + 本目錄）
   │
   ├─ 首次部署 ── agentwiki/pack-prod.sh
   │     → docker build app + pull 相依 image + save + 部署檔
   │     → dist/ragflow-prod-v1.0.0.tar.gz（+ .sha256、load-select.sh）  [完整包]
   │
   └─ 只換 app ── APP_ONLY=1 agentwiki/pack-prod.sh
         → dist/ragflow-prod-update-<ver>.tar.gz                         [更新包]
                              │  scp / USB
                              ▼
══════════════ 目標機（離線，Docker + Compose v2）══════════════
 ./load-select.sh <dir>   或手動：
   完整包 ─▶ tar -xzf → ./install.sh（前置檢查 → load → start → setup-models，一次做完）
   更新包 ─▶ tar -xzf → ./update.sh <既有部署目錄>
```

| 腳本 | 在哪台 | 做什麼 |
|---|---|---|
| `agentwiki/pack-prod.sh` | 建置機 | 打包完整包 / 更新包（`APP_ONLY=1`） |
| `agentwiki/ragflow-deploy.sh` | 目標機 | `/opt/AgentWiki` 佈局的自動部署（`install` / `check`：sha256、`.env` 放到 `shared/env`、解壓到 `ragflow/`、install.sh、部署紀錄）、`embedding`（改模型後跑 setup-models.sh）、`upload-limit`（單檔上傳上限）、`status`。包外 `dist/` 一份、包內一份。步驟見工作區根目錄 `RAGFLOW_OFFLINE_DEPLOY.md` 3.4、4.7 |
| `agentwiki/install.sh` | 目標機 | 完整包一鍵安裝：前置檢查、sha256、load.sh、start.sh、setup-models.sh（可重跑） |
| `agentwiki/load-select.sh` | 目標機 | 掃描 / 選擇 / 確認 / 載入 tar.gz（打包時會複製到 `dist/`） |
| `load.sh`（包內生成） | 目標機 | 完整包：`docker load` + 呼叫 gen-env.sh |
| `agentwiki/gen-env.sh` | 目標機 | 建立 `docker/.env`（官方範本 + `agentwiki/.env.example`）並自動產生帳密 |
| `agentwiki/setup-models.sh` | 目標機 | 啟動後建立服務帳號、embedding 模型供應商與 API key，印出 kb-stack 設定 |
| `agentwiki/repo-deploy.sh` | 有 repo 的主機 | 直接從 git repo 部署：`init` / `up` / `update`（git pull 後套用）/ `build` |
| `update.sh`（包內生成） | 目標機 | 更新包：換 app image，資料保留 |
| `start.sh` / `stop.sh` | 目標機 | 啟動並等到健康檢查通過 / 停止（volume 保留） |

## 一、建置機

前置需求：Docker Engine（含 BuildKit）、Compose v2、可連外網。build 會拉
`infiniflow/ragflow_deps:latest`（模型與字型資產，數 GB）、`infiniflow/github_action_runner`，
並下載 npm 與 Go 套件。

```bash
cd ragflow
git switch agentwiki/v1.0.0
git fetch upstream tag v1.0.0 --no-tags     # image 內的版本號靠這個 tag（git describe）
agentwiki/pack-prod.sh                      # 完整包，版本取最近的 v* tag
# 其他用法
SKIP_BUILD=1 agentwiki/pack-prod.sh         # 沿用本機已 build 的 agentwiki-ragflow:v1.0.0
APP_ONLY=1 agentwiki/pack-prod.sh           # 只打包 app image（更新包）
NEED_MIRROR=1 agentwiki/pack-prod.sh        # build 時改走官方 Dockerfile 內建的大陸鏡像
RAGFLOW_IMAGE=myrepo/ragflow:rc1 agentwiki/pack-prod.sh
```

腳本的步驟：

0. 自檢要出貨的腳本：`bash -n`、`.py` 語法、`tests/test_ragflow_deploy.sh`、`tests/test_migrate_datasets.py`
   （`SKIP_TESTS=1` 略過）。
   內網機上壞掉的腳本很難修，所以在這裡擋
1. 先 build 衍生 runner `agentwiki-ragflow-runner:<版本>`（見下方「build runner 缺 native
   library」），再 `docker build` 出 `agentwiki-ragflow:<版本>`（另加 `:latest`）
2. 用 `docker compose config --images` 依 `docker/.env` 的 `COMPOSE_PROFILES` 算出相依 image，
   沒有就 `pull`。預設是 Elasticsearch + MySQL + MinIO（`pgsty/silo`）+ Kvrocks + NATS
3. 複製**進版控的** `docker/` 檔案（執行期資料不會被帶走），官方 `docker/.env` 改名成
   `.env.example`
4. `docker save` → `images.tar`
5. 產生部署端 `load.sh`／`update.sh` 與說明，寫入 `BUILD_INFO`（版本、git commit、是否有未提交修改、
   app image id、CPU 架構、打包時間）
6. 打包成 `dist/ragflow-prod-<版本>.tar.gz`，並產生 `.sha256`。同名舊包先移到 `dist/old-<時間>/`，
   不會被覆寫；打完列出包內清單，確認必要檔案都在、沒有夾帶 `docker/.env`

包內除了部署腳本，還帶目標機用得到的工具：`migrate-datasets.py` + `timewindow.py`（舊版 dataset
搬遷，見四之二）與 `bench.py`（見四之一）。只用 Python 標準函式庫。

## 二、目標機

一鍵安裝（tar.gz 與 `.sha256` 放在同一層，install.sh 會自己找來驗證）：

```bash
tar -xzf ragflow-prod-v1.0.0.tar.gz && cd ragflow-prod-v1.0.0
./install.sh --check                         # 只做前置檢查，不動任何東西
./install.sh --admin-email ops@example.com \
  --embedding-url http://<embedding主機>:<埠>/v1 --embedding-model bge-m3
```

| 前置檢查 | 沒過時 |
|---|---|
| docker、Compose v2、`vm.max_map_count >= 262144`、CPU 架構跟 `BUILD_INFO` 一致、sha256 | 停下並印出修正指令 |
| python3、Docker 目錄可用空間（images.tar 兩倍 + 20 GB）、記憶體 16 GB | 只警告 |

之後依序跑 `load.sh` → 把 `--embedding-*` 寫進 `docker/.env` → `start.sh` → `setup-models.sh`。
沒給 embedding 參數、`.env` 也沒填時，裝到啟動為止，之後再跑 `./setup-models.sh`。可以重跑：帳密、
服務帳號、模型、API key 都沿用。其他參數：`--public-host`、`--env-store`/`--no-env-store`、
`--skip-sha`、`--no-setup-models`、`-y`。

分步驟做（install.sh 做的就是這些）：

```bash
sha256sum -c ragflow-prod-v1.0.0.tar.gz.sha256
tar -xzf ragflow-prod-v1.0.0.tar.gz && cd ragflow-prod-v1.0.0
./load.sh                  # docker load + gen-env.sh：建立 docker/.env、自動產生帳密
./start.sh                 # 啟動，等到 /api/v1/system/healthz 通過
nano docker/.env           # 填 RAGFLOW_SETUP_EMBEDDING_BASE_URL / RAGFLOW_SETUP_EMBEDDING_MODEL
./setup-models.sh          # 服務帳號 + embedding 模型 + API key，最後印出 kb-stack 要填的三行
./gen-env.sh --show        # 之後要查帳密
```

### docker/.env 與帳密自動產生（`gen-env.sh`）

**.env 集中存放在 `/opt/AgentWiki/shared/env/ragflow.env`。** 主機上有 `/opt/AgentWiki` 時，gen-env.sh 把
真正的 `.env` 建在那裡（跟 `adapter.env`、`kb-stack.env` 同一處，換版不動），部署目錄的 `docker/.env`
只是指向它的 symlink。好處：

- 部署目錄或 repo 的 `runtime/` 整個被刪掉，帳密還在；重新解包或 `repo-deploy.sh init` 會自動接回同一份。
- 部署包與 `repo-deploy.sh` 兩種模式共用同一份 `.env`，切換時不會出現兩套帳密。
- 已經是一般檔的 `docker/.env`，下次跑 gen-env.sh（load.sh 會跑）時自動搬過去；集中位置已有內容不同的
  `.env` 時會停下來，不擅自取捨。

`/opt/AgentWiki/shared/env` 要是部署帳號寫得進去（沒有權限時 gen-env.sh 會印出 `sudo mkdir/chown`
指令）。指定其他位置用 `--env-store <絕對路徑>` 或 `RAGFLOW_ENV_STORE`，不要集中存放用 `--no-env-store`。
改帳密前的備份（`.bak-<時間>`）放在真正的檔案旁邊。

`docker/.env` 由三層組成：官方範本 `docker/.env.example` → AgentWiki 範本
`agentwiki.env.example`（repo 裡是 `agentwiki/.env.example`：project 名稱、埠號、帳密欄位）→
`gen-env.sh` 產生的帳密。load.sh 會自動呼叫 gen-env.sh，參數原樣轉過去。

| 用法 | 做什麼 |
|---|---|
| `./load.sh` 或 `./gen-env.sh` | `.env` 不存在就建立；空值或公開預設值（`infini_rag_flow`、`admin`）的帳密換成 24 字元隨機英數字；已設定的值不動，重跑不會變 |
| `--admin-email you@example.com` | 指定第一個超級管理員的 email（預設 `admin@ragflow.io`） |
| `--dry-run` | 只列出會改哪些鍵 |
| `--rotate` | 所有帳密重新產生（只在還沒有資料時允許） |
| `--show` | 印出目前的帳密 |
| `--env-store <路徑>` / `--no-env-store` | 指定 .env 集中存放位置 / 不集中存放 |

產生的帳密：`ELASTIC_PASSWORD`、`MYSQL_PASSWORD`、`MINIO_PASSWORD`、`REDIS_PASSWORD`、
`DEFAULT_SUPERUSER_PASSWORD`（舊名 `ADMIN_DEFAULT_PASSWORD` 寫成同一個值）。要用自己指定的值，
在 load.sh 之前填進 `agentwiki.env.example`，或之後直接改 `docker/.env`，gen-env.sh 不會覆寫有值的鍵。
只用英數字，是因為這些值會經過 compose 變數替換、YAML 與連線字串，特殊字元在這幾處的轉義規則各不相同。

- **帳密只在第一次啟動、資料初始化時生效。** 之後再改只會讓服務連不上自己的資料。gen-env.sh
  偵測到這個 compose project 已經有 volume 時，任何帳密都不會改，只列出仍是預設值的鍵。
- 改帳密前會把原本的 `.env` 備份成 `.env.bak-<時間>`；`.env` 與備份的權限都是 600。
- 在 repo 原始碼目錄執行會被擋下：那裡的 `docker/.env` 是上游進版控的範本，不是部署用的。
- **`vm.max_map_count` 至少 262144**，Elasticsearch 才起得來。start.sh 會檢查並印出修正指令。
- 第一次啟動時（官方 compose 帶 `--init-superuser`）用上面的 email 與密碼建立超級管理員。
  **它只能登入 Admin（19381）**：1.0 的 Web 登入與一般 API 都會擋掉超級管理員（`super admin should
  not login to this page`、`Super user shouldn't access the URL`）。Web 登入、dataset、模型與 API key
  都要用一般使用者，由下一節的 `setup-models.sh` 建立。

### 模型供應商不能從 .env 設定

1.0 開源版**沒有**從設定檔帶入模型供應商的功能。`docker/service_conf.yaml.template` 裡雖然還有
`user_default_llm`（0.x 時代可以寫 factory、api_key、base_url），但 1.0 的 Go 後端讀它的
`ParseDefaultModelsConfig` 在開源版是空函式（`internal/server/config/stub.go`，註解寫明 the OSS
build has none），只有企業版會讀。所以填了也不會生效、不會報錯。

供應商與模型一律在啟動後設定：Web 的「模型供應商」頁，或 REST API。這些設定存在 MySQL，跟著
volume 保留，換 app image 不用重設。`setup-models.sh` 把 REST API 的步驟串起來。

### 服務帳號、模型與 API key（`setup-models.sh`）

RAGFlow 起來之後，在 `docker/.env` 填兩個值再執行：

```bash
RAGFLOW_SETUP_EMBEDDING_BASE_URL=http://<embedding 主機>:<埠>/v1   # OpenAI 相容，要含 /v1
RAGFLOW_SETUP_EMBEDDING_MODEL=<模型名稱>                            # 跟 embedding 服務回報的一致
```
```bash
./setup-models.sh              # 也可以用 --base-url / --model 直接給；--dry-run 只印設定
```

| 步驟 | API | 已存在時 |
|---|---|---|
| 1. 超級管理員登入 Admin | `POST :19381/api/v1/admin/login` | — |
| 2. 服務帳號（預設 `kb-stack@agentwiki.local`） | `POST /api/v1/auth/login`，不存在就 `POST /api/v1/admin/users` | 密碼跟 `.env` 對不上就用 Admin API 重設成 `.env` 的值 |
| 3. 供應商 / instance / 模型 | `PUT /api/v1/providers`、`POST .../instances`、`POST .../instances/{i}/models` | 沿用；base URL 跟 `.env` 不一致就用 `PUT .../instances/{i}` 改成 `.env` 的值（`.env` 有填 key 時一併更新），其他模型保留 |
| 驗證 | `POST /api/v1/providers/{p}/connection`（Web「測試連線」同一支）：RAGFlow 容器實際打一次 embedding 服務 | — |
| 4. 預設 embedding 模型 | `PATCH /api/v1/models/default` | 覆寫 |
| 5. API key | `POST /api/v1/system/tokens` | 沿用 `.env` 記錄的 `RAGFLOW_KB_API_KEY` |
| 6. 輸出 | 印出並寫入 `kb-stack.ragflow.env`（600） | — |

- 驗證不用 `POST /api/v1/embeddings`：它要求請求帶 `dimension`、模型登記 `max_dimension` 與
  `max_batch_size`，否則回 `input dimension <= 0`；帶了 `dimension` 又會變成 OpenAI 的 `dimensions`
  參數轉給 embedding 服務。
- 密碼一律以 base64 送出（登入、建帳號、改密碼）：RAGFlow 存的是 hash(base64(密碼))，送明文會得到
  `code=109 email and password do not match`。
- 服務帳號密碼留空時自動產生，與 API key 一起寫回 `docker/.env`（`RAGFLOW_SERVICE_USER_PASSWORD`、
  `RAGFLOW_KB_API_KEY`），`./gen-env.sh --show` 會列出。Web 也用這個帳號登入。
- 供應商預設 `OpenAI-API-Compatible`。它底層用 vLLM 的驅動，允許私有網段，所以 embedding 服務在
  內網 IP 不需要開 `ALLOW_ANY_HOST`。RAGFlow 會在 base URL 後面直接接 `embeddings`，所以要含 `/v1`。
- kb-stack 的 `RAGFLOW_EMBEDDING_MODEL` 在 1.0 是 **`<模型>@<instance>@<供應商>`**，例如
  `bge-m3@agentwiki@OpenAI-API-Compatible`（0.x 是 `<模型>@<廠商>`）。腳本會直接印出正確的值。
- 要換 embedding 服務的位址或 key：instance 已存在時腳本不會改，請到 Web 的模型供應商頁修改，或刪掉
  instance 後重跑。
- 需要 `python3`（只用標準函式庫）。

## 二之一、直接從 git repo 部署（`repo-deploy.sh`）

主機上有這個 repo、想 `git pull` 之後一個指令就套用，不必每次打包、解壓時用。image 不在 repo 裡，
仍然要先有：從部署包載入（`docker load -i <包>/images.tar`，最省事），或 `repo-deploy.sh build`
在本機 build（需要外網）。

```bash
cd AgentWiki/ragflow
agentwiki/repo-deploy.sh init --admin-email you@example.com   # 建 runtime/ 與 .env（帳密自動產生）
agentwiki/repo-deploy.sh up                                   # 同步部署檔並啟動
nano runtime/docker/.env                                      # 填 RAGFLOW_SETUP_EMBEDDING_*
agentwiki/repo-deploy.sh setup-models                         # 服務帳號、模型、API key

# 之後每次更新
agentwiki/repo-deploy.sh update     # git pull --ff-only → 同步 → 有變動才重啟受影響的服務
agentwiki/repo-deploy.sh status | logs [服務] | down

# 改了 .env 之後（真正的檔案在 /opt/AgentWiki/shared/env/ragflow.env）
agentwiki/repo-deploy.sh apply --dry-run   # 先看會做什麼
agentwiki/repo-deploy.sh apply             # 照做；--recreate 另外強制重建 ragflow-cpu
```

- **為什麼有 `runtime/`**（預設在 repo 根目錄，`RAGFLOW_RUNTIME_DIR` 可改）：repo 的 `docker/.env` 是
  上游範本（公開預設密碼），compose 又用 `env_file: .env` 把它灌進容器，不能原地改。部署檔同步到
  `runtime/`，結構跟部署包一樣，所以 `start.sh`、`gen-env.sh`、`setup-models.sh` 在兩種模式下行為相同。
  `runtime/` 自帶內容為 `*` 的 `.gitignore`：裡面有 `.env`、`.env.bak-*`（帳密備份）與
  `kb-stack.ragflow.env`（API key），上游 `.gitignore` 只忽略 `.env` 本身，其他會被 `git add` 掃到。
- **同步規則**：`git ls-files docker` 的檔案逐一比對，有變才覆寫，舊檔備份到
  `runtime/docker/.bak-<時間>/`；`runtime/docker/.env` 永遠不被覆寫。新版本加的設定鍵只補進 `.env`
  沒有的，既有值（尤其帳密）不動。
- **`update` 的重啟範圍**：`docker/` 沒變只更新腳本、不碰容器；有變就 `compose up -d`（重建設定有變的
  服務）；`entrypoint.sh` 或 `service_conf.yaml.template` 變了再重啟 `ragflow-cpu`，因為它們是掛進
  容器的檔案，compose 看不出內容變化。
- **`apply` 怎麼決定動作**：拿 `.env` 跟上次 `up`/`update`/`apply` 成功時記下的快照
  （`runtime/.env.applied`，600）比對改了哪些鍵。`.env` 是建立容器時讀進去的，`docker restart`
  不會重讀，所以一律走 compose 重建：

  | 改到的鍵 | 動作 |
  |---|---|
  | `RAGFLOW_SETUP_*`、`RAGFLOW_SERVICE_USER_*`、`RAGFLOW_KB_API_KEY` | 不重啟，提示重跑 `setup-models` |
  | `RAGFLOW_NETWORK_SUBNET` | `down` → `up`，網路要重建 |
  | 各種密碼、`MINIO_USER`、`DEFAULT_SUPERUSER_EMAIL`、`COMPOSE_PROJECT_NAME` | **拒絕**：只在初始化時生效，改了只會連不上；`--force` 才照做 |
  | 其他（埠號、image 等） | `up`：compose 只重建設定有變的容器 |

  沒有快照時（舊部署第一次用）照 `up` 處理，成功後才開始記錄。
- **RAGFlow 本身（Go 程式與前端）在 image 裡**，`git pull` 換不掉。換版要 `repo-deploy.sh build`，
  或在建置機 build 後傳更新包、`docker load` 再 `repo-deploy.sh up`。
- **`dist/` 自帶內容為 `*` 的 `.gitignore`**（pack-prod.sh 建立），數 GB 的打包產物不依賴上游 `.gitignore` 才被排除。
- **不要在 `dist/` 裡解開部署包來跑。** pack-prod.sh 每次會清掉 `dist/ragflow-prod-<版本>/` 暫存目錄；
  它發現裡面有 `docker/.env` 時會拒絕打包，避免把正在用的帳密刪掉。部署請放 `dist/` 以外。
- **接手部署包裝好的資料**：`init --import-env /opt/.../docker/.env`，帳密與 project 名稱沿用。兩種模式
  用同一個 compose project 時，先 `./stop.sh` 停掉部署包那份，不要同時跑。

## 三、跟舊版 RAGFlow 並存

1.0 的 compose 沒有寫死 `container_name`，所以容器、volume、network 都跟著 compose project
名稱走。`agentwiki/.env.example` 把 project 設成 `ragflow-v100`，舊版官方部署通常是 `docker`，
兩者互不相干。

會撞的只有 host 埠號，`agentwiki/.env.example` 全部改開：

| 用途 | 變數 | 官方預設 | 這裡 |
|---|---|---|---|
| Web（nginx） | `SVR_WEB_HTTP_PORT` / `SVR_WEB_HTTPS_PORT` | 80 / 443 | 18080 / 18443 |
| API | `SVR_HTTP_PORT` | 9380 | 19380 |
| Admin | `ADMIN_SVR_HTTP_PORT` | 9381 | 19381 |
| Elasticsearch | `ES_PORT` | 1200 | 11200 |
| MySQL | `EXPOSE_MYSQL_PORT` | 3306 | 13306 |
| MinIO / Console | `MINIO_PORT` / `MINIO_CONSOLE_PORT` | 9000 / 9001 | 19000 / 19001 |
| Kvrocks | `KVROCKS_PORT` | 6379 | 26379 |
| NATS / 監控 | `EXPOSE_NATS_PORT` / `EXPOSE_NATS_MONITORING_PORT` | 4222 / 8222 | 14222 / 18222 |

這些變數都只用在 host 端：容器之間一律用服務名稱加容器內固定埠號連線（`service_conf.yaml.template`
寫死 `minio:9000`、`es01:9200`；Kvrocks 在 `ragflow-cpu` 的 environment 另外固定成 6379），改了
不影響內部連線。

**埠號被佔用時 start.sh 會自動避開。** 這個 project 沒有容器在跑時，start.sh 逐一檢查上表的埠號；被其他
程式（例如同一台上的舊版 RAGFlow）佔用的，往上找第一個沒人在聽、也沒被同一份 `.env` 其他鍵用掉的埠，
寫回 `.env`（原檔先備份成 `.bak-<時間>`，symlink 與 600 權限保留），再啟動。API 埠變了會提醒 kb-stack
的 `RAGFLOW_BASE_URL` 要跟著改，`setup-models.sh` 印出的是新值。要改回「只報錯停下」：`AUTO_PORTS=0 ./start.sh`。

**網段也自己指定，不跟 Docker 預設網段池搶。** Docker 預設池（172.17–31.0.0/16、192.168.0.0/16 切 /20）
約 31 個網路就用完，再建網路會失敗：`all predefined address pools have been fully subnetted`。共用的
測試機上很容易碰到。`RAGFLOW_NETWORK_SUBNET`（預設 `auto`）讓 start.sh 在 `172.16.100-254.0/24`
挑一段跟現有 Docker 網路與主機路由都不重疊的，記在 `RAGFLOW_NETWORK_SUBNET_PICKED`，用產生的
`docker/agentwiki-network.override.yml` 交給 compose。之後每次都沿用同一段：compose 看到網路設定變了會
重建網路。172.16.0.0/16 不在 Docker 預設池裡，也避開公司內網的 10.x。可以填固定網段，或 `none`
回到 Docker 預設池。網路已經存在時沿用它現有的網段。

主機上沒有舊版、想用官方埠號時，在 `load.sh` 之前把包內 `agentwiki.env.example` 的對應行刪掉即可。

## 四、kb-stack 要怎麼接

kb-stack 只透過 REST API 使用 RAGFlow。新部署接上前要先完成 kb-stack 的 1.0 相容修改
（`kb-stack/docs/RAGFLOW_V1_MIGRATION_PLAN.md`），再把 `RAGFLOW_BASE_URL` 指到
`http://<主機>:19380`（API 埠，或經 nginx 的 18080）、填新的 `RAGFLOW_API_KEY` 與
`RAGFLOW_EMBEDDING_MODEL`。三個值 `setup-models.sh` 都會印出，也寫在部署目錄的
`kb-stack.ragflow.env`。

這次是**全新安裝**：舊的 0.26.4 保留不動，新的 RAGFlow 與 Cognee 資料庫由 kb-wiki 的附件重新
解析、切片產生，不做 0.26.4 → 1.0 的資料遷移（那條路要依序經過 v0.27.2 與 v1.0.0-rc1，見
`kb-stack/docs/RAGFLOW_UPGRADE_ANALYSIS.md` 第五節）。

## 四之一、效能比較（`bench.py`）

同一批檔案依序丟給每個 RAGFlow（一次只跑一個），量上傳、解析牆鐘時間、每份文件的伺服器解析時間、
chunks 數與檢索延遲，期間用 `docker stats` 記錄該 compose project 每個容器的 CPU 與記憶體，最後輸出
比較報表。0.x 與 1.0 的 API 差異沿用 kb-stack 連接器的處理方式。只用 Python 標準函式庫，在主機上執行
（要能跑 docker 指令）。

```bash
export K100=$(grep -E '^RAGFLOW_KB_API_KEY=' /opt/AgentWiki/shared/env/ragflow.env | cut -d= -f2-)
export K024=<0.24 Web → 個人設定 → API 建的 key>
agentwiki/bench.py --files ~/bench-files \
  --target v100 http://127.0.0.1:<1.0 API 埠> env:K100 ragflow-v100 \
  --target v024 http://127.0.0.1:<0.24 API 埠> env:K024 ragflow_docker \
  --question "跟測試檔內容有關的問題"
```

- `--target 名稱 base_url key compose_project [embedding]`；key 寫成 `env:變數名` 從環境變數讀，不會留在
  `ps` 與 shell history。
- 輸出在 `~/ragflow-bench/<時間>/`：`report.md`（比較報表）、`result.json`、`samples.csv`（資源取樣）。
- 每個 target 建一個暫用 dataset `kbbench_<名稱>_<時間>`，跑完刪除（`--keep` 保留）。
- 計時用單調時鐘，主機校時（WSL 常見）不會讓耗時失真。
- 兩邊的解析器、並行 worker 數與 embedding 模型不同時，比的是「整套預設行為」。
- `--questions-file q.txt`：每行 `問題 | 預期字詞1, 字詞2`。除了量延遲，還會判斷前 `--top-k` 個 chunk 有沒有命中，
  報表列出命中率、第一名命中率和 MRR。

### 一鍵比較：`bench-compare.sh`（一般文件、複雜 PDF、檢索）

`bench.py` 的包裝。它會自動從部署好的 `.env` 找出兩版的網址、key 和 compose project，把測試檔分成兩類各跑一次，
最後輸出一張總表。全部走兩版各自的 HTTP API。

**放在哪裡、在哪裡跑**：腳本在 ragflow repo（`AgentWiki/ragflow`，分支 `agentwiki/v1.0.0`）的 `agentwiki/`。
在**裝 1.0 的那台主機**、從 repo 根目錄執行。要能跑 `docker` 指令，才記得到 CPU 和記憶體。
0.26 在別台也能比耗時和檢索，只是沒有它的資源數字。

```bash
cd /path/to/AgentWiki/ragflow
./agentwiki/bench-compare.sh init        # 建設定檔與測試檔目錄
vi /opt/AgentWiki/shared/env/ragflow-bench.conf
# 放測試檔（各 10–20 份）並寫題目：
#   /opt/AgentWiki/shared/ragflow-bench/files/general/       docx、xlsx、pptx、txt、md、文字型 PDF
#   /opt/AgentWiki/shared/ragflow-bench/files/complex-pdf/   多欄、表格、掃描檔 PDF
#   兩個目錄各一份 questions.txt：每行「問題 | 預期字詞」，5–10 題
./agentwiki/bench-compare.sh check       # 唯讀：每個值實際用了什麼、從哪裡來，兩版連線與 key 是否有效
./agentwiki/bench-compare.sh run all --twice   # --twice：再用相反順序跑一次，排除先後順序的影響
./agentwiki/bench-compare.sh report      # 最近一次的總表
```

**需要的設定，以及 key 從哪裡取**（設定檔範本是 `agentwiki/bench.conf.example`，留空的值會自動找）：

| 項目 | 1.0 | 0.26（測試機是 0.24） |
|---|---|---|
| API 網址 | `/opt/AgentWiki/shared/env/ragflow.env` 的 `SVR_HTTP_PORT`，自動組成 `http://127.0.0.1:<埠>`（測試機 19383） | `V0_URL`。沒填時，用 kb-stack `.env` 的 `RAGFLOW_BASE_URL`，條件是它還指著舊版 |
| API key | 同一個檔的 `RAGFLOW_KB_API_KEY`，`setup-models.sh` 建的服務帳號 key | 依序找：① `V0_KEY` 或 `V0_KEY_FILE`；② kb-stack `.env` 的 `RAGFLOW_API_KEY`，只在跟 `V0_URL` 同埠時用；③ kb-stack 已經 `ragflow-migrate.sh switch` 時，用 switch 前的 `.env` 備份（路徑記在 `AgentWiki/bak/ragflow-migrate/env-backup`）；④ 都沒有時，到 0.26 Web → 右上頭像 → API 建一把 |
| compose project（記資源用量） | 同一個檔的 `COMPOSE_PROJECT_NAME`，預設 `ragflow-v100` | `V0_PROJECT`，或從 `V0_ENV`（0.26 安裝目錄的 `docker/.env`）讀。都沒有時，自動找跑著 `infiniflow/ragflow` image 的另一個 project |
| embedding | `V1_EMBEDDING`，空白表示用帳號預設 | `V0_EMBEDDING`。要公平比較命中率，兩版最好用同一個 embedding 服務 |

`1.0 的 docker/.env` 指的就是這個檔：`repo-deploy.sh` 部署時，`<repo>/runtime/docker/.env` 是指向它的 symlink。

- **設定檔含 key**，預設放在 `/opt/AgentWiki/shared/env/ragflow-bench.conf`，權限 600。放在 repo 裡的話用 `agentwiki/bench.conf`，已列在 `.gitignore`。
  環境變數會蓋過設定檔，臨時改一項不必改檔。`check` 印出的 key 會遮住。
- **報告**在 `AgentWiki/bak/ragflow-bench/<時間>/`，不在工作區時是 `~/ragflow-bench/`：
  - `summary.md` 是兩類 × 兩版的總表，附比值，時間類小於 1 代表 1.0 比較快。
  - 各類子目錄的 `report.md` 有各檔案、各容器和每一題檢索的細節。
- **題目怎麼出**：預期字詞要選「只出現在答案那一段」的，例如數字、型號、表格裡的值；太常見的詞每題都會命中。
  複雜 PDF 建議出表格裡的值，最能看出表格有沒有被正確切出來。
- 每個版本、每一類各建一個暫用 dataset `kbbench_*`，跑完就刪，不會動到既有的 dataset。
  跑之前先確認沒有搬移排程正在跑（`ragflow-migrate.sh schedule status`），不然解析會互搶 CPU。
- 測試：`python3 agentwiki/tests/test_bench_compare.py`。用假的 0.26 和 1.0 伺服器測，不需要真的 RAGFlow 或 docker。
- 完整操作說明（檔案位置、key 與 .env、題目怎麼出、報告怎麼看、常見問題）：`agentwiki/BENCH_COMPARE.md`。
- **正式機**：包裡已經帶了 `bench-compare.sh`、`bench-scan.py`、`bench.conf.example` 和 `BENCH_COMPARE.md`，部署後就在 `/opt/AgentWiki/ragflow/ragflow-prod-v1.0.0/`。
  - `./bench-compare.sh setup`：掃描 docker，從 1.0 的 `.env` 和 kb-stack 容器找出兩版的 key，寫進設定檔。
  - `./bench-compare.sh space`：不上傳檔案，比較附件最多的空間，前提是 kb-stack 已經把這個空間用 1.0 重新解析過一次。

## 四之二、把舊版的 dataset 搬過來（`migrate-datasets.py`）

舊版是 0.24 或 0.26 都可以，跟 1.0 的 API 差異由工具自動處理。兩版的儲存格式不同，不能直接拷 ES 或 MinIO，
所以作法是**下載原檔，在 1.0 建同名 dataset，重新上傳、重新解析**。解析設定會一起帶過去。

```bash
export SRC_KEY=<舊版帳號的 API key> DST_KEY=<1.0 對應帳號的 API key>
A="--src http://<舊版主機>:<埠> --src-key env:SRC_KEY --dst http://<1.0 主機>:19383 --dst-key env:DST_KEY"
agentwiki/migrate-datasets.py list --src http://<舊版主機>:<埠> --src-key env:SRC_KEY
agentwiki/migrate-datasets.py plan   $A --all      # 不寫入
agentwiki/migrate-datasets.py run    $A --all      # 可以重跑，中斷了接著做
agentwiki/migrate-datasets.py verify $A --all --include-kb
```

- kb-stack 的 `space_*` 預設略過，那些要用 kb-stack 的 `scripts/ragflow-migrate.sh` 重建。
- 一把 key 只看得到一個帳號的 dataset，每個帳號各跑一次。
- 報告在 `AgentWiki/bak/ragflow-migrate/datasets-<時間>/`，含兩邊的比對結果和 **dataset id 對照表**（`id-map.json`）。
  其他工具用 dataset id 查詢的，切到 1.0 時照這張表改設定。
- **只在離峰時段搬**：`run ... --window "mon-fri 22:30-07:00; sat-sun all"` 時段外不跑，快結束時等手上這批解析完就暫停。
  `schedule-install <run 的參數>` 會裝一行 crontab 自動接著做，做完自動移除；`schedule-status`、`schedule-remove`。
  排程的 key 要用 `file:<路徑>`，因為 cron 讀不到環境變數。時段寫法見 `agentwiki/timewindow.py`。
- 測試：`python3 agentwiki/tests/test_migrate_datasets.py`，用假的 0.26 和假的 1.0 伺服器測，不需要真的 RAGFlow。
- 完整流程，以及 RAGFlow 在整個系統裡的角色，見 kb-stack 的 `docs/RAGFLOW_V1_MIGRATION_PLAN.md`
  第〇之一、七、八節。

## 五、注意事項

- **build runner 缺 native library（2026-11-19 實際踩到）。** 官方 Dockerfile 的 go-builder 階段
  `FROM infiniflow/github_action_runner:latest`，`build.sh --go` 預期 office_oxide、pdfium-static、
  pdf_oxide 與 onnxruntime 1.29.0 已經預先放在 runner 的 `/opt/ragflow-native-libs/`。v1.0.0
  發佈後 runner 被重建（2026-11-09 那版只剩 onnxruntime，而且是 1.23.2），直接 build 會依序失敗在
  `Error: office_oxide native library not found` 與 `no ONNX Runtime 1.29.0 static lib`。
  `agentwiki/runner.Dockerfile` 在官方 runner 上用官方的 `tools/scripts/download_dev_deps.py`
  （經 `agentwiki/seed_native_libs.py` 只取這四個 native 依賴，版本、URL 與 sha256 驗證都沿用官方
  腳本，office_oxide 版本讀自 `go.mod`）補齊，pack-prod.sh 再用
  `docker build --build-context infiniflow/github_action_runner:latest=docker-image://agentwiki-ragflow-runner:<版本>`
  讓官方 Dockerfile 改用它。上游檔案一行都沒改。下載走 github.com，連不到時加
  `GH_PROXY=https://gh-proxy.com/`。
- **build 的輸入沒有完全釘版本。** 官方 Dockerfile 用的是 `infiniflow/ragflow_deps:latest` 與
  `infiniflow/github_action_runner:latest`，不同時間 build 可能拿到不同的模型資產或工具版本。
  要可重現，就保留打出來的 tar.gz，換版前不要重 build 同一個版本號。
- **架構要一致**：x86_64 打的包不能在 arm64 跑。
- **image 內的版本號**來自 build 當下的 `git describe`。在 `agentwiki/v1.0.0` 分支加了 commit
  之後再 build，會變成 `v1.0.0-<n>-g<hash>`，代表「v1.0.0 加上本地修改」。
- **DOC_ENGINE**：預設 Elasticsearch。要改 Infinity，在建置機改 `docker/.env` 的 `DOC_ENGINE`
  再打包，相依 image 清單會自動跟著變；目標機的 `docker/.env` 也要一致。
- **`.env` 不入包**：只帶 `.env.example`，真正的密碼在目標機填。
- **升級分支**：之後要換到新的官方版本，從新的 tag 開 `agentwiki/v<版本>` 分支，再把這個目錄
  cherry-pick 過去。這個目錄不碰任何上游檔案，所以不會有衝突。
