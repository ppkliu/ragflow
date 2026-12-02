# RAGFlow 1.0 與 0.26 效能比較操作說明（`bench-compare.sh`）

這份說明兩種比較方式，兩版都只透過各自的 HTTP API 測試：

- **`space`：比較 kb-stack 最大的空間，不上傳任何檔案。** 直接讀兩版已經解析好的同一個空間，比較解析時間、chunk 數，並自動出題比較檢索。
- **`run`：拿一批測試檔，分「一般文件」和「複雜 PDF（版面、表格）」兩類比較。** 會建暫用 dataset，跑完刪除。

## 測試目的：驗證 1.0 官方宣稱的改進，找出兩版各自的優劣

### 1.0 官方宣稱比 0.2x 改進的地方

以下整理自 RAGFlow 官方的 release notes 與部落格（查證日期 2026-12-02）。**這些都是官方自己公布的數字，沒有找到第三方的實測**，所以才需要用我們自己的附件量一次。

| 項目 | 官方說法 | 跟我們的用法有沒有關係 |
|---|---|---|
| 後端架構 | Python 改用 Go 重寫 | 間接有關，以下各項都來自這次重寫 |
| image 大小、啟動時間 | image 約小 10 倍，啟動約快 10 倍 | 有關，影響部署與更新；這組測試**不量**，見最後一欄 |
| 一般文件解析 | 改用 Rust 函式庫，**快一個數量級以上**（> 10 倍） | 有關，Word、Excel、PowerPoint、文字檔附件 |
| 複雜 PDF（版面分析、表格） | DeepDoc 改用 Go 重寫，**沒有給倍數** | 有關，這是 kb-stack 附件的主力 |
| 並行能力 | 約 **100 倍** | 對直接查 RAGFlow 的其他 agent 工具有影響；kb-stack 只拿 RAGFlow 解析，不走它的查詢 |
| 查詢延遲、記憶體用量 | 有明顯改善，沒有給倍數 | 有關 |
| metadata 過濾 | 下推到 Infinity 引擎，檢索更快 | **目前無關**：我們的 1.0 用的是 Elasticsearch（`ragflow-v100-es01-1`），不是 Infinity |
| 穩定性 | 修正大檔解析時伺服器卡住的問題 | 有關，0.24 曾有附件解析失敗 |
| 其他 | Agentic Chat；對話紀錄存 token 用量與耗時；FRAMES 多跳問答 91%（自報） | 跟 kb-stack 無關 |
| 硬體 | DeepDoc 的版面分析、OCR、表格辨識都用 CPU 推論 | 兩版要在同一台機器比，數字才有意義；正式機兩版本來就都只用 CPU |
| 升級方式 | 0.x 升 1.0 **不可逆** | 所以我們採兩版並存、搬資料，不原地升級 |

來源：
- [RAGFlow Releases](https://ragflow.io/docs/release_notes)
- [Release v1.0.0 · infiniflow/ragflow](https://github.com/infiniflow/ragflow/releases/tag/v1.0.0)
- [Rewriting a Million Lines of Code in Go: The RAGFlow 1.0 Rebuild](https://ragflow.io/blog/rewriting-a-million-lines-of-code-in-go-the-ragflow-1.0-rebuild)
- [RAGFlow 1.0: What's New and How to Upgrade from 0.x](https://blog.elest.io/ragflow-1-0-whats-new-and-how-to-upgrade-from-0-x/)

### 每個測試項比的是什麼

| 測試項（`summary.md` 的列） | 比的是哪一方面 | 對應的官方說法 | 怎麼看出優劣 |
|---|---|---|---|
| 解析成功 | 穩定性：同一批附件，哪一版解析失敗比較少 | 大檔不再卡住 | 1.0 的成功數不能比 0.26 少；有失敗看 `report.md` 的錯誤訊息 |
| 一般文件：單份解析時間、MB/分 | 一般文件的解析速度 | Rust 函式庫快 10 倍以上 | 比值接近 0.1 代表官方說法成立；在 0.5 以上表示我們的附件沒有那麼大的差距 |
| 複雜 PDF：單份解析時間、MB/分 | PDF 版面、表格、OCR 的解析速度 | DeepDoc Go 重寫（沒給倍數） | 這一項沒有官方數字，**量出來的就是答案**；也決定全量重新解析要跑多久 |
| 全部解析完成（牆鐘） | 整批的處理能力，包含排隊與並行 | 並行與解析速度 | 跟單份時間一起看：單份差不多、牆鐘比較短，代表並行處理比較好 |
| chunks | 切法有沒有改變 | 沒有對應，屬於品質檢查 | 比值在 0.5–2 之間算正常；差很多時看是哪幾份，PDF 的表格切壞時這裡最明顯 |
| 檢索命中率、第一名命中、MRR | 解析品質加檢索：抽出的文字找不找得回來 | 沒有對應，屬於品質檢查 | 1.0 不應該比 0.26 明顯低（例如掉超過 5 個百分點）；看的時候注意下面的「自動出題偏差」 |
| 檢索延遲（平均、p95） | 單一查詢的回應速度 | 查詢延遲改善 | 比值 < 1 代表 1.0 比較快。**這是單一連線**，不是官方說的 100 倍並行 |
| 整組記憶體尖峰、各容器 CPU | 資源用量：機器撐不撐得住 | 記憶體用量改善 | 扣掉閒置基準後比較；決定全量搬移時要不要錯開其他服務 |
| 依副檔名的每 MB 秒數 | 哪一類檔案進步或退步 | 一般文件 vs 複雜 PDF 的差別 | 乘上 kb-stack `ragflow-migrate.sh plan` 列出的總 MB，就能估算全量要跑多久 |

**判斷的參考**（建議值，依需要調整）：時間類比值 < 0.8 算 1.0 明顯較快，0.8–1.2 算差不多，> 1.2 算 1.0 比較慢；命中率差 5 個百分點以內算持平。

**這組測試量不到的官方說法**，需要另外確認：
- image 大小與啟動時間：`docker images` 看大小；`docker restart <容器>` 後計時，看多久能回應 API。
- 100 倍並行：要另外做多連線壓測，目前的工具只量單一連線的延遲。
- Infinity 的 metadata 過濾：我們用 Elasticsearch，不適用。
- Agentic Chat：跟 kb-stack 無關。

## 〇、正式機快速開始

### 要部署哪些檔案、放在哪裡

這五個檔案要**放在同一個資料夾**。正式機用 **RAGFlow 1.0 的部署目錄**：

```text
/opt/AgentWiki/ragflow/ragflow-prod-v1.0.0/
├── bench-compare.sh       主程式（setup / space / run / check / report）
├── bench-scan.py          掃描 docker、找 key、比較最大的空間
├── bench.py               上傳測試檔量測（run 用）
├── bench.conf.example     設定檔範本
└── BENCH_COMPARE.md       這份說明
```

- **新打包的 1.0 已經帶上這五個檔案**，`pack-prod.sh` 的完整包和更新包都有，`install` 或 `update` 之後就在上面那個目錄裡。
- **已經部署、但包裡還沒有這幾個檔案的主機**，從 ragflow repo 的 `agentwiki/` 複製過去就好：
  ```bash
  # 開發機（ragflow repo，分支 agentwiki/v1.0.0）
  cd /path/to/AgentWiki/ragflow/agentwiki
  scp bench-compare.sh bench-scan.py bench.py bench.conf.example BENCH_COMPARE.md \
      <正式機>:/opt/AgentWiki/ragflow/ragflow-prod-v1.0.0/
  # 正式機
  chmod +x /opt/AgentWiki/ragflow/ragflow-prod-v1.0.0/bench-compare.sh /opt/AgentWiki/ragflow/ragflow-prod-v1.0.0/bench-scan.py
  ```
- 腳本只看自己同目錄的另外幾個檔案，所以放在其他資料夾也能跑。
- 需要 `python3`（只用標準函式庫）。執行帳號要能跑 `docker` 指令，`setup` 才掃得到容器。

執行後產生的檔案：

| 檔案 | 位置 |
|---|---|
| 設定檔（含 key，權限 600） | `/opt/AgentWiki/shared/env/ragflow-bench.conf` |
| 報告 | `/opt/AgentWiki/shared/ragflow-bench/reports/<時間>/` |
| 測試檔（`run` 才用得到） | `/opt/AgentWiki/shared/ragflow-bench/files/{general,complex-pdf}/` |

### 只測 1.0（舊版不在這台，或還不需要比較時）

不需要舊版的網址或 key，也不用手動準備測試檔，三個指令就能產出 1.0 效能報表：

```bash
cd /opt/AgentWiki/ragflow/ragflow-prod-v1.0.0
./bench-compare.sh setup                # 找出 1.0 的網址與 key。沒找到舊版只會警告，不影響 1.0
./bench-compare.sh fetch                # 從 kb-stack 取附件最多的空間的附件當測試檔
./bench-compare.sh solo all --twice     # 只測 1.0：解析、吞吐量、CPU 和記憶體、檢索；--twice 同條件再跑一次
```

**`fetch` 怎麼取檔：**
- 透過 kb-stack 的 `kb-worker-light` 容器讀 Docmost 資料庫，以及它掛載的附件 storage。用的都是 image 裡原本就有的程式，**不必重建 image**。
- 挑出附件最多的空間；要指定空間就加 `--space <slug>`。
- PDF 放到 `complex-pdf/`，其他格式（Word、Excel、PowerPoint、文字）放到 `general/`。
- 每類依檔案大小平均抽 20 份（`--max`），超過 50 MB 的不取（`--max-mb`）。
- 用 `docker cp` 複製到 `BENCH_FILES` 底下，清單寫在 `manifest.json`。原本就在目錄裡的測試檔會搬到 `old-<時間>/`，不會刪除。
- **只讀**：不改 Docmost 或 kb-stack 的任何資料，也不上傳到任何 RAGFlow。

**`solo` 量什麼：**
- 只對 1.0 上傳測試檔，建的是暫用 dataset，跑完就刪除。
- 沒有 `questions.txt` 時，會從解析出來的 chunks 自動出 10 題（`AUTO_QUESTIONS`），量檢索「找不找得回原文」。
- 總表 `summary.md` 的標題是「RAGFlow 1.0 效能報表」，內容包括：
  - 測試檔來自哪個空間
  - 各類別的解析成功數、牆鐘時間、單份解析時間的平均與 p95、吞吐量 MB/分、chunk 數
  - 檢索延遲與命中率、記憶體尖峰
  - **依副檔名**列出平均秒數、最長秒數、每 MB 秒數
- 每 MB 秒數乘上 kb-stack `ragflow-migrate.sh plan` 列出的總 MB，就能估算全量要跑多久。

### 用 kb-stack 附件比較兩版（`fetch` + `run`）

兩版都在同一台主機時，用這個方式比較，最接近真實情況：用的是真實附件、同一台機器、同一份題目。

```bash
cd /opt/AgentWiki/ragflow/ragflow-prod-v1.0.0
./bench-compare.sh check                    # 1.0 和 0.26 兩段都要 ✓ key 有效
./bench-compare.sh fetch --max 5            # 先試跑：每類 5 份
./bench-compare.sh run all                  # 試跑，確認流程沒有錯誤
./bench-compare.sh fetch                    # 正式：每類 20 份（舊檔搬到 old-<時間>/）
nohup ./bench-compare.sh run all --twice > ~/bench-run.log 2>&1 &
tail -f ~/bench-run.log                     # Ctrl+C 只停止觀看，不會中斷測試
./bench-compare.sh report
```

**架構與流程：**

```text
kb-worker-light 容器（kb-stack）
  │ ① fetch：讀 Docmost 資料庫與附件 storage（唯讀），挑附件最多的空間
  │    依大小平均抽樣：PDF → complex-pdf/，其他 → general/（每類 20 份）
  ▼ docker cp
/opt/AgentWiki/shared/ragflow-bench/files/{general,complex-pdf}/ + manifest.json
  │ ② run all --twice：每一類各跑一次 bench.py，一次只測一版
  ▼
1.0（例如 :19385）                               0.26（例如 :19380）
  建暫用 dataset kbbench_v100_*                 建暫用 dataset kbbench_v026_*
  上傳 → 觸發解析 → 輪詢到全部完成              同一批檔案、同樣流程
  自動出題 → 檢索（每題問 5 次）                用同一份題目檢索
  背景 docker stats 記 CPU 和記憶體             記 0.26 的容器
  刪除暫用 dataset                              刪除暫用 dataset
  │
  ▼ 第二輪 -reversed：同樣流程，但先跑 0.26、再跑 1.0
summary.md（兩類 × 兩版 × 兩輪，附比值）＋ 各類 report.md
```

**目的**：用真實附件，在同樣條件下量出 1.0 比 0.26 快多少、吃多少資源、檢索有沒有變差。這是後面幾件事的依據：決定要不要全量搬、估算全量要跑多久、判斷機器撐不撐得住。各測試項比的是什麼，見上面的「每個測試項比的是什麼」。

**為什麼這樣設計：**

| 設計 | 原因 |
|---|---|
| 一次只跑一版 | 兩版在同一台，同時跑會互搶 CPU，數字就不準 |
| 同一批檔案、同一份題目 | 兩版的差異才只來自 RAGFlow 本身 |
| `--twice` 對調順序 | 排除先跑、後跑造成的影響，例如快取、暖機、背景負載 |
| 跑完刪掉暫用 dataset | 不影響兩台原本的資料，也不影響正在查 RAGFlow 的其他程式 |
| 測試檔從 kb-stack 取 | 不用手動挑檔；抽到的就是知識庫實際會處理的附件 |

**判讀時要注意的兩個限制：**

1. **自動出題會偏向出題的那一版。** 沒有 `questions.txt` 時，題目是從「第一個跑的版本」解析出來的原文裡取的：
   - 正常順序先跑 1.0，題目來自 1.0 的文字，1.0 比較容易找回原文。
   - `-reversed` 先跑 0.26，題目來自 0.26，偏差方向剛好相反。

   所以**命中率要看兩輪的平均**，或自己寫 `questions.txt`（第五節），不能只看其中一輪。延遲與解析時間不受這個影響。
2. **`fetch` 用副檔名分類。** 只要是 PDF 都放進 `complex-pdf/`，其中也有純文字的 PDF。所以「複雜 PDF」那一欄其實是「所有 PDF」的數字。真正的掃描檔、表格檔，要看各類 `report.md` 裡逐份的秒數；或者自己挑檔案放進 `complex-pdf/`，取代 `fetch` 抽到的檔案。

**時間與負載**：40 份附件、兩版、兩輪，總共要解析四輪，大約一到兩小時，掃描檔最慢。測試期間主機的 CPU 負載高，建議在離峰時段跑，並先確認沒有搬移排程正在執行。

### 三個指令

```bash
cd /opt/AgentWiki/ragflow/ragflow-prod-v1.0.0
./bench-compare.sh setup      # 一鍵初始化：掃描 docker，找出兩版的網址與 key，寫進設定檔，最後跑 check
./bench-compare.sh space      # 不上傳檔案：比較附件最多、兩版都有資料的空間
./bench-compare.sh report     # 只有 run 才會產生總表；space 的報告直接看它印出的路徑
```

### `setup` 怎麼找到 key（從 kb-stack 取得 0.2x 的 key）

`setup` 只讀 docker 和 API，不會改動任何服務：

1. `docker ps` 加 `docker inspect`，找出 image 名稱含 `ragflow` 的容器，依 compose project 分組。
   - 看容器的埠對應，從容器內 9380 對應出去的那個埠開始試，找出哪個埠是 API。
   - 1.0 的版本可以直接問 API；0.2x 的版本先從 image tag 判斷。
2. 收集 key 候選：
   - **1.0**：1.0 容器的環境變數 `RAGFLOW_KB_API_KEY`。這個值來自 `/opt/AgentWiki/shared/env/ragflow.env`，所以容器沒重建過也讀得到。
   - **0.2x，從 kb-stack 取得**，依序找：
     1. **kb-stack 容器**（`kb-worker-light`、`heavy`、`large`、`kb-gateway`）的環境變數 `RAGFLOW_API_KEY` 和 `RAGFLOW_BASE_URL`。這是 kb-stack 現在真的在用的值。
     2. kb-stack 的 compose 目錄下的 `.env`（從容器 label 找出位置；正式機通常是 symlink，指向 `/opt/AgentWiki/shared/env/kb-stack.env`）。
     3. 用過 `ragflow-migrate.sh switch` 時，switch 前的 `.env` 備份（路徑記在 `<AgentWiki>/bak/ragflow-migrate/env-backup`）。
3. **把每一把 key 拿到每一版上實際呼叫一次 API**（列 dataset，只讀），能用的那一把才寫進設定檔。所以不必事先知道哪把 key 屬於哪一版。
4. 寫出設定檔，每個值後面都註明來源。原本的設定檔會先改名成 `.bak-<時間>` 保留。

找不到能用的 key 時，設定檔裡會註明。這時到該版的網頁 → 右上頭像 → API 建一把，填進 `V0_KEY` 或 `V1_KEY`，再跑一次 `setup`。手動填的 key 會被保留下來，重新掃描時也會一起試。

0.2x 不在這台主機時，`setup` 會改用 kb-stack 記錄的舊版網址。這種情況量不到舊版的 CPU 和記憶體，其他數字照常。

### `space`：比較最大的空間，不上傳檔案

```bash
./bench-compare.sh space                    # 自動挑空間
./bench-compare.sh space --space <slug>     # 指定空間（slug、space_<slug>，或兩版都有的任何 dataset 名稱）
./bench-compare.sh space --questions 40     # 從幾份附件出題，預設 20 份
```

1. **挑空間**：在兩版都有附件的 `space_*` dataset 裡，挑舊版附件最多的那個；附件數一樣時，比 chunk 數。兩版沒有共同的 `space_*` 時，改挑兩版都有、文件最多的其他 dataset，例如用 `migrate-datasets.py` 搬過去的那些。暫用的 `kbbench_*`、`kbstack_*` 不列入。
2. **比解析**：兩邊的附件用檔名加大小配對，比較每一份的伺服器解析時間、成功與否、chunk 數。報告會列出總比值、逐份比值的中位數、依副檔名的統計，以及 1.0 還缺哪些附件。
3. **比檢索**：從舊版每份附件最長的 chunk 自動出兩種題目：
   - 原文片段（verbatim）：看文字有沒有正確抽出來，例如 OCR、表格。
   - 關鍵字（keyword）：取數字、型號這類詞。

   兩版各檢索一次，前 5 個結果裡有那份附件，就算命中。報告列出命中率、MRR、延遲，以及只有其中一版找到的題目。
4. **全程只讀**：不建 dataset、不上傳、不觸發解析。

**前提：1.0 裡要有這個空間的資料。** 那是 kb-stack 用 1.0 重新解析時建立的（`kb-stack/scripts/ragflow-migrate.sh pilot` 或 `run`）。1.0 裡還沒有任何空間的資料時，`space` 會結束（代碼 3），並印出要先跑的指令：

```bash
cd <kb-stack> && ./scripts/ragflow-migrate.sh switch && ./scripts/ragflow-migrate.sh pilot --space <slug>
```

**顯示「找不到兩版都有文件的 dataset」時**，`space` 會列出兩邊各自的 key 看得到哪些 dataset，可以照下表判斷原因：

| 看到的情況 | 原因與處理 |
|---|---|
| 舊版列出的 dataset 裡沒有任何 `space_*` | kb-stack 建的 dataset，只有建立它的那個帳號看得到。確認設定檔的 `V0_KEY` 就是 kb-stack 容器裡的 `RAGFLOW_API_KEY`：`docker exec <kb-worker-light 容器> printenv KB_DEEP_PARSE_BACKEND RAGFLOW_BASE_URL RAGFLOW_API_KEY`。如果 `KB_DEEP_PARSE_BACKEND` 不是 `ragflow`，或 `RAGFLOW_BASE_URL` 指向別台，這台舊版本來就不會有 kb-stack 的空間 |
| 舊版有 `space_*`，1.0 沒有 | 還沒讓 kb-stack 用 1.0 解析過。可以跑上面的 `switch` 加 `pilot`，或打開 kb-stack 的鏡像 `RAGFLOW_MIRROR_BASE_URL`。也可能是 1.0 的 key 屬於別的帳號 |
| 兩邊都是空的，或都只有別人的 dataset | 兩把 key 都不是 kb-stack 用的帳號，重跑 `setup`，或手動改 key |
| 只想比其他程式的 dataset | 用 `--space <dataset 名稱>`，兩版都要有同名的 dataset |

kb-stack 重新解析時，舊版的文件會留在舊版裡（kb-stack 只刪新版那邊的舊文件），所以兩版都有同一批附件可以比。

**兩個時間的意義不同：**
- 舊版的解析時間，是當初解析時記錄的。
- 1.0 的解析時間，是重新解析時記錄的。

兩次的機器負載可能不一樣。要在完全相同的條件下比，改用下面的 `run`，拿同一批測試檔依序丟給兩版。

---

以下是 `run`（上傳測試檔比較）與手動設定的詳細說明。

## 一、檔案與位置總覽

| 用途 | 位置 | 說明 |
|---|---|---|
| 比較腳本 | 正式機 `/opt/AgentWiki/ragflow/ragflow-prod-v1.0.0/bench-compare.sh`；開發機 `<ragflow repo>/agentwiki/bench-compare.sh` | ragflow repo 是 `AgentWiki/ragflow`，分支 `agentwiki/v1.0.0` |
| 掃描與空間比較 | 同目錄的 `bench-scan.py` | `setup`、`space` 會呼叫它 |
| 底層量測程式 | 同目錄的 `bench.py` | `run` 會呼叫它，不必直接執行 |
| 設定檔範本 | 同目錄的 `bench.conf.example` | 進版控，不含 key |
| **設定檔（含 key）** | `/opt/AgentWiki/shared/env/ragflow-bench.conf` | `init` 建立，權限 600，不進版控 |
| **測試檔：一般文件** | `/opt/AgentWiki/shared/ragflow-bench/files/general/` | docx、xlsx、pptx、txt、md、html、文字型 PDF |
| **測試檔：複雜 PDF** | `/opt/AgentWiki/shared/ragflow-bench/files/complex-pdf/` | 多欄版面、表格、掃描檔 PDF |
| **檢索題目** | 上面兩個目錄裡各一份 `questions.txt` | 每行寫成 `問題 \| 預期字詞` |
| **1.0 的 .env** | `/opt/AgentWiki/shared/env/ragflow.env` | 1.0 的網址埠號、API key、compose project 都從這裡讀 |
| **kb-stack 的 .env** | `<AgentWiki>/kb-stack/.env` | kb-stack 還接著 0.26 時，0.26 的網址和 key 從這裡讀 |
| switch 前的 .env 備份 | 路徑記在 `<AgentWiki>/bak/ragflow-migrate/env-backup` | kb-stack 已經切到 1.0 之後，0.26 的 key 改從這份備份讀 |
| **報告** | 正式機 `/opt/AgentWiki/shared/ragflow-bench/reports/<時間>/`；開發機 `<AgentWiki>/bak/ragflow-bench/<時間>/` | `summary.md` 是總表，`<類別>/report.md` 是細節；`space` 是 `<時間>-space/report.md` |

設定檔或測試檔想放別處時，改設定檔裡的 `BENCH_FILES`、`OUT`，或執行時加 `--conf <檔>`。

## 二、在哪台主機執行

- 在**裝 1.0 的那台主機**上執行。正式機在 1.0 部署目錄下執行，開發機在 ragflow repo 裡執行 `agentwiki/bench-compare.sh`。
- 執行帳號要能用 `docker` 指令，才量得到 CPU 和記憶體。
- 0.26 在別台主機也能比較耗時和檢索，只是報告裡沒有 0.26 的資源用量。
- 需要 `python3`，只用標準函式庫，不必另外安裝套件。

## 三、API key 與 .env 設定

**正式機先用 `./bench-compare.sh setup` 自動掃描**（見第〇節），下面是手動設定時要知道的細節。

### 1.0：通常不必設定

`/opt/AgentWiki/shared/env/ragflow.env` 有下面這幾個鍵，腳本會自動讀取：

| .env 的鍵 | 用在哪裡 | 內容 |
|---|---|---|
| `SVR_HTTP_PORT` | API 網址 | 組成 `http://127.0.0.1:<埠>`，測試機是 19383 |
| `RAGFLOW_KB_API_KEY` | API key | `agentwiki/setup-models.sh` 建立的服務帳號 key |
| `COMPOSE_PROJECT_NAME` | 資源取樣 | 找出要記錄的容器，預設是 `ragflow-v100` |

這個檔就是 1.0 的 `docker/.env`：`repo-deploy.sh` 部署時，`<ragflow repo>/runtime/docker/.env` 是指向它的 symlink。
如果 `RAGFLOW_KB_API_KEY` 是空的，代表還沒跑過 `agentwiki/repo-deploy.sh setup-models`，先跑一次。

### 0.26：依序找下面四個來源，找到就停

| 順序 | 來源 | 何時適用 |
|---|---|---|
| ① | 設定檔的 `V0_KEY`，或 `V0_KEY_FILE` 指向的檔案（檔案只放一行 key） | 自己指定，最明確 |
| ② | `kb-stack/.env` 的 `RAGFLOW_API_KEY` | 只在 kb-stack 還接著 0.26 時使用，也就是它的 `RAGFLOW_BASE_URL` 跟 `V0_URL` 同一個埠 |
| ③ | switch 前的 `.env` 備份裡的 `RAGFLOW_API_KEY` | kb-stack 已經用 `ragflow-migrate.sh switch` 切到 1.0 之後 |
| ④ | 自己建一把 key | 上面三個都沒有時：到 0.26 網頁 → 右上頭像 → API → 建立新的 key，填進 `V0_KEY` |

0.26 的網址填在 `V0_URL`，例如 `http://<0.26 主機>:<API 埠>`。不填時，就用 ② 或 ③ 裡的 `RAGFLOW_BASE_URL`。

**這把 key 決定看得到誰的資料，但這個測試不受影響。** 測試只在自己建的暫用 dataset 裡上傳和檢索，用哪個帳號的 key 都可以。

### 設定檔範例

`/opt/AgentWiki/shared/env/ragflow-bench.conf`：

```bash
# 1.0：大多留空，從 ragflow.env 自動讀
V1_ENV=/opt/AgentWiki/shared/env/ragflow.env
V1_URL=
V1_KEY=

# 0.26：kb-stack 還接著 0.26 時可以都留空；否則填網址，再填 key 或 key 檔
V0_URL=http://<0.26 主機>:<API 埠>
V0_KEY=
V0_KEY_FILE=/opt/AgentWiki/shared/env/ragflow-v026.key   # 檔案裡只放一行 key，權限 600
V0_PROJECT=                                               # 0.26 跟 1.0 在同一台時才需要；空白就自動偵測

# 要公平比較檢索命中率，兩版最好用同一個 embedding 服務（空白 = 帳號預設）
V1_EMBEDDING=
V0_EMBEDDING=

BENCH_FILES=/opt/AgentWiki/shared/ragflow-bench/files
```

- 環境變數會蓋過設定檔，臨時改一項不必改檔，例如 `V0_URL=http://... ./agentwiki/bench-compare.sh check`。
- 設定檔裡有 key，權限保持 600，也不要放進 git。repo 裡的 `agentwiki/bench.conf` 已經列在 `.gitignore`。

## 四、操作步驟

這一節是在**開發機**上、用**手動挑選的測試檔**跑的步驟，路徑是 ragflow repo 的 `agentwiki/`。
正式機的腳本在 `/opt/AgentWiki/ragflow/ragflow-prod-v1.0.0/`，指令一樣，只是不用加 `agentwiki/`；要用 kb-stack 附件當測試檔，見第〇節的「用 kb-stack 附件比較兩版」。

```bash
cd /path/to/AgentWiki/ragflow
git pull                                   # 確認有 agentwiki/bench-compare.sh

# 1) 建立設定檔與測試檔目錄（已存在的不會覆寫）
./agentwiki/bench-compare.sh init

# 2) 編輯設定檔：主要是填 0.26 的 V0_URL 與 key 來源
vi /opt/AgentWiki/shared/env/ragflow-bench.conf

# 3) 放測試檔（見第五節）
cp <挑好的一般文件> /opt/AgentWiki/shared/ragflow-bench/files/general/
cp <挑好的複雜 PDF> /opt/AgentWiki/shared/ragflow-bench/files/complex-pdf/
vi /opt/AgentWiki/shared/ragflow-bench/files/general/questions.txt
vi /opt/AgentWiki/shared/ragflow-bench/files/complex-pdf/questions.txt

# 4) 檢查（唯讀）：每個值實際用了什麼、從哪裡讀來的，兩版的連線與 key 是否有效，檔案數與題數
./agentwiki/bench-compare.sh check

# 5) 確認沒有搬移排程正在跑，否則解析會互搶 CPU
../kb-stack/scripts/ragflow-migrate.sh schedule status

# 6) 執行。--twice 會再用相反順序跑一次，排除先後順序的影響
./agentwiki/bench-compare.sh run all --twice
#    只跑一類：run general 或 run complex-pdf

# 7) 看結果
./agentwiki/bench-compare.sh report
```

時間大概多久：每個版本、每一類都會等全部檔案解析完。20 份檔案通常要幾分鐘到幾十分鐘，掃描檔最久。
用 SSH 執行時，建議放到背景跑：

```bash
nohup ./agentwiki/bench-compare.sh run all --twice > ~/bench-compare.log 2>&1 &
tail -f ~/bench-compare.log
```

## 五、測試檔與題目怎麼準備

**測試檔**：每一類放 10–20 份，從實際的附件裡挑，才有代表性。

| 目錄 | 放什麼 |
|---|---|
| `general/` | Word、Excel、PowerPoint、純文字、Markdown、文字型 PDF（可以選取文字的那種） |
| `complex-pdf/` | 多欄排版、有表格、有圖表的 PDF；至少放幾份掃描檔（需要 OCR） |

- 同一批檔案兩版都會用到，不要中途增減。
- 檔名不要叫 `questions.txt`，這個檔名保留給題目，不會被當成測試檔上傳。

**題目**（`questions.txt`）：每行寫成 `問題 | 預期字詞1, 字詞2`，`#` 開頭的行是註解。

```text
# 一般文件
請假超過三天要找誰核准 | 部門主管, 處長
2024 年第三季營收是多少 | 1,234

# 複雜 PDF：最好問表格裡的值
X1 型號的額定電壓 | 220V
保固期是幾個月 | 24 個月
```

- 檢索回來的前 5 個 chunk 裡，只要有一個含任一預期字詞就算命中。前幾個由設定檔的 `TOP_K` 決定。
- 預期字詞要選**只出現在答案那一段**的，例如數字、型號、表格裡的值、專有名詞。太常見的詞每題都會命中，看不出差別。
- 每一類寫 5–10 題。沒有 `|` 的題目只量延遲，不算命中。

## 六、報告怎麼看

`<AgentWiki>/bak/ragflow-bench/<時間>/summary.md` 是總表，兩類 × 兩版，每一項都附比值（1.0 ÷ 0.26）：

| 項目 | 怎麼判斷 |
|---|---|
| 解析成功 | 兩版都應該全部成功；有失敗時，看細節報告裡的錯誤訊息 |
| 全部解析完成（牆鐘） | 比值 < 1 表示 1.0 比較快，是整體效能最直接的數字 |
| 單份解析時間 平均 / p95 | p95 是最慢那幾份，掃描檔通常落在這裡 |
| 吞吐量 MB/分 | 拿來估算全量資料要跑多久 |
| chunks | 兩版差很多時，看細節報告裡是哪幾份檔案切法不同 |
| 檢索延遲 平均 / p95 | 比值 < 1 表示 1.0 比較快 |
| 檢索命中率 / 第一名 / MRR | 越高越好。複雜 PDF 的表格題掉分，代表表格沒有切好 |
| 整組記憶體尖峰 | 該版所有容器記憶體加總的最高值；0.26 不在這台時沒有 |

- 帶 `-reversed` 的那組是相反順序再跑一次的結果。兩次的比值接近才可信。
- 各類的細節在 `<類別>/report.md`：每份檔案的解析時間、chunk 數、錯誤，每個容器的 CPU 和記憶體，每一題的命中名次與第一名 chunk。
- 原始資料在 `result.json`、`summary.json`，資源取樣在 `samples.csv`，可以丟進試算表畫圖。

## 七、常見問題

| 狀況 | 處理 |
|---|---|
| `check` 顯示 1.0「缺 URL 或 key」 | `V1_ENV` 指錯檔，或還沒跑 `setup-models`（`RAGFLOW_KB_API_KEY` 是空的） |
| `check` 顯示 0.26「缺 URL 或 key」 | kb-stack 已經切到 1.0，又找不到 switch 前的備份。到 0.26 網頁建一把 key，填 `V0_URL` 和 `V0_KEY` |
| `key 無效` | key 填錯，或那個帳號被停用了；重新建一把 |
| `連不上` | 網址或埠號錯了；也確認防火牆有沒有開那個埠 |
| 報告寫「資源取樣：compose project…沒有在跑的容器」 | 那一版不在這台，或 `V0_PROJECT` 填錯。耗時與檢索的數字不受影響 |
| 跑完之後 RAGFlow 裡留著 `kbbench_*` 的 dataset | 正常情況下會自動刪除；中途被中斷時會留下來，到網頁手動刪掉 |
| 兩次（含 `-reversed`）的結果差很多 | 量測期間有其他負載，例如搬移排程或其他程式在查詢 RAGFlow。換個時段重跑 |

測試（不需要真的 RAGFlow 或 docker）：`python3 agentwiki/tests/test_bench_compare.py`
