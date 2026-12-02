#!/usr/bin/env python3
"""bench-compare.sh 的兩個自動化動作（只用 Python 標準函式庫）：

  discover   掃描這台的 docker：找出 RAGFlow 1.0 與 0.2x 的 API 網址、compose project，
             再從 1.0 自己的 .env / 容器環境變數，以及 kb-stack 的容器環境變數、.env、
             switch 前的 .env 備份收集 API key，逐一實際呼叫 API 確認哪一把配哪一版，
             寫成 bench-compare.sh 的設定檔（舊的先改名備份）。只讀 docker 與只讀 API。

  space      不上傳任何檔案，比較兩版裡「同一個 kb-stack 空間」的附件：
             自動挑附件最多、兩版都有的 space_* dataset，逐份比伺服器記錄的解析時間、
             解析成功與 chunk 數；再從舊版的 chunks 自動出題，兩版各檢索一次，
             看能不能找回那份附件（命中率、MRR、延遲）。
             1.0 那邊的 dataset 是 kb-stack 重新解析（ragflow-migrate.sh pilot / run）時建的。

  fetch      從 kb-stack 的容器取出 Docmost 附件當測試檔（不上傳、不改資料庫）：挑附件最多的空間，
             PDF 放 complex-pdf/、其他放 general/，依大小平均抽樣，用 docker cp 複製出來。
             讀的是 kb-worker-light 掛著的 Docmost storage 與 Docmost 資料庫，不必重建任何 image。

  bench-scan.py discover [--write <設定檔>] [--template <範本>]
  bench-scan.py fetch --out <BENCH_FILES> [--space <slug>] [--max 20] [--max-mb 50]
  bench-scan.py space --v1 <url> --v1-key env:K1 --v0 <url> --v0-key env:K0
                      [--space <slug|space_slug>] [--questions 20] [--top-k 5] [--runs 3] [--out <目錄>]

結束代碼：0 = 成功；1 = 有錯；2 = 用法錯誤；3 = 找不到兩版都有的空間（space）
"""
import argparse
import json
import os
import re
import statistics
import subprocess
import sys
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from bench import Api, detect, doc_state, http, log  # noqa: E402

KB_SERVICES = ("kb-worker-light", "kb-worker-heavy", "kb-worker-large", "kb-gateway")
PAGE = 100


# ================================================================ discover

def docker(*args):
    r = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        raise RuntimeError(r.stderr.strip() or f"docker {' '.join(args)} 失敗")
    return r.stdout


def containers():
    ids = docker("ps", "-q").split()
    return json.loads(docker("inspect", *ids)) if ids else []


def env_of(c):
    out = {}
    for x in (c.get("Config") or {}).get("Env") or []:
        k, _, v = x.partition("=")
        out[k] = v
    return out


def labels_of(c):
    return (c.get("Config") or {}).get("Labels") or {}


def read_env_file(path):
    out = {}
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, _, v = line.partition("=")
                out[k.strip()] = v.strip().strip('"').strip("'")
    except OSError:
        pass
    return out


def port_of(url):
    m = re.match(r"^\w+://[^/]*?:(\d+)", url or "")
    return int(m.group(1)) if m else (80 if url else None)


def looks_like_api(url):
    """沒帶 key 打列 dataset：API 會回 JSON（多半是驗證錯誤），網頁會回 HTML。"""
    try:
        st, p = http("GET", url + "/api/v1/datasets?page=1&page_size=1", timeout=5)
    except OSError:
        return False
    return isinstance(p, dict) and "code" in p


def key_works(url, key):
    try:
        st, p = http("GET", url + "/api/v1/datasets?page=1&page_size=1", key, timeout=10)
    except OSError:
        return False
    return st < 400 and isinstance(p, dict) and p.get("code") == 0


def image_version(image):
    m = re.search(r":v?(\d+\.\d+[\w.\-]*)$", image or "")
    return m.group(1) if m else None


def find_ragflows(cs):
    """→ [{project, name, image, url, dialect, version, env, workdir}]，每個 compose project 一個。"""
    found = {}
    for c in cs:
        image = (c.get("Config") or {}).get("Image") or ""
        lab = labels_of(c)
        if "ragflow" not in image.lower() or "runner" in image.lower():
            continue
        project = lab.get("com.docker.compose.project") or c.get("Name", "").lstrip("/")
        ports = []
        for cport, binds in ((c.get("NetworkSettings") or {}).get("Ports") or {}).items():
            for b in binds or []:
                if b.get("HostPort"):
                    ports.append((cport, int(b["HostPort"])))
        # 容器內 9380 是 API；網頁的 nginx 也會轉 /api，所以先試 9380 對應的埠
        ports.sort(key=lambda x: (x[0] != "9380/tcp", x[1]))
        url = None
        for _, hp in ports:
            u = f"http://127.0.0.1:{hp}"
            if looks_like_api(u):
                url = u
                break
        if not url:
            continue
        dialect, version = detect(Api(url, None))
        if version == "unknown":
            version = image_version(image) or "unknown"
            if version != "unknown":
                dialect = "v1" if version.split(".")[0] not in ("0",) else "v0"
        found.setdefault(project, {
            "project": project, "name": c.get("Name", "").lstrip("/"), "image": image, "url": url,
            "dialect": dialect, "version": version, "env": env_of(c),
            "workdir": lab.get("com.docker.compose.project.working_dir")})
    return list(found.values())


def find_kbstack(cs):
    """kb-stack 現在用的 RAGFlow 網址與 key，加上 .env 與 switch 前的備份。
    → ([(網址, key, 來源)], [kb-stack 的 compose 工作目錄])"""
    out, workdirs = [], []
    for c in cs:
        lab = labels_of(c)
        if lab.get("com.docker.compose.service") not in KB_SERVICES:
            continue
        e = env_of(c)
        if e.get("RAGFLOW_API_KEY"):
            out.append((e.get("RAGFLOW_BASE_URL", ""), e["RAGFLOW_API_KEY"],
                        f"kb-stack 容器 {c.get('Name', '').lstrip('/')} 的 RAGFLOW_API_KEY"))
        wd = lab.get("com.docker.compose.project.working_dir")
        if wd and wd not in workdirs:
            workdirs.append(wd)
    for wd in workdirs:
        envf = os.path.join(wd, ".env")
        e = read_env_file(envf)
        if e.get("RAGFLOW_API_KEY"):
            out.append((e.get("RAGFLOW_BASE_URL", ""), e["RAGFLOW_API_KEY"], f"{os.path.realpath(envf)} 的 RAGFLOW_API_KEY"))
        # ragflow-migrate.sh switch 前的 .env 備份（工作區的 bak/，或單獨部署時的使用者目錄）
        for ptr in (os.path.join(wd, "..", "bak", "ragflow-migrate", "env-backup"),
                    os.path.join(wd, "data", "ragflow-migrate", "env-backup"),
                    os.path.expanduser("~/.local/state/kb-stack/ragflow-migrate/env-backup")):
            try:
                with open(ptr, encoding="utf-8") as fh:
                    bk = fh.read().strip()
            except OSError:
                continue
            e = read_env_file(bk)
            if e.get("RAGFLOW_API_KEY"):
                out.append((e.get("RAGFLOW_BASE_URL", ""), e["RAGFLOW_API_KEY"], f"switch 前的 .env 備份 {bk}"))
    return out, workdirs


def assign_keys(rfs, kb, extra):
    """每個 RAGFlow 試它自己的 key 與所有候選 key，第一把能列 dataset 的就是它的。"""
    for r in rfs:
        cands = []
        if r["env"].get("RAGFLOW_KB_API_KEY"):
            cands.append((r["env"]["RAGFLOW_KB_API_KEY"], f"容器 {r['name']} 的 RAGFLOW_KB_API_KEY"))
        if r.get("workdir"):
            envf = os.path.join(r["workdir"], ".env")
            k = read_env_file(envf).get("RAGFLOW_KB_API_KEY")
            if k:
                cands.append((k, f"{os.path.realpath(envf)} 的 RAGFLOW_KB_API_KEY"))
        # kb-stack 指著同一個埠的 key 優先試
        kb_sorted = sorted(kb, key=lambda x: port_of(x[0]) != port_of(r["url"]))
        cands += [(k, src) for _, k, src in kb_sorted] + list(extra)
        r["key"], r["key_source"] = None, None
        seen = set()
        for k, src in cands:
            if not k or k in seen:
                continue
            seen.add(k)
            if key_works(r["url"], k):
                r["key"], r["key_source"] = k, src
                if r["version"] == "unknown":
                    r["dialect"], r["version"] = detect(Api(r["url"], k))
                break
    return rfs


def write_conf(path, template, values, notes):
    try:
        with open(template, encoding="utf-8") as fh:
            lines = fh.read().splitlines()
    except OSError:
        lines = []
    done = set()
    out = [f"# 由 bench-compare.sh setup 於 {datetime.now():%Y-%m-%d %H:%M} 掃描 docker 自動產生；可以手動改"]
    out += [f"#   {n}" for n in notes] + [""]
    for line in lines:
        m = re.match(r"^([A-Z0-9_]+)=", line)
        if m and m.group(1) in values:
            k = m.group(1)
            v, src = values[k]
            out.append(f"{k}={v}" + (f"   # ← {src}" if src else ""))
            done.add(k)
        else:
            out.append(line)
    for k, (v, src) in values.items():
        if k not in done:
            out.append(f"{k}={v}" + (f"   # ← {src}" if src else ""))
    if os.path.exists(path):
        bk = f"{path}.bak-{datetime.now():%Y%m%d-%H%M%S}"
        os.rename(path, bk)
        log(f"舊設定檔改名為 {bk}")
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as fh:
        fh.write("\n".join(out) + "\n")


def cmd_discover(args):
    try:
        cs = containers()
    except (OSError, RuntimeError) as e:
        print(f"✗ 讀不到 docker：{e}（執行帳號要能跑 docker 指令）", file=sys.stderr)
        return 1
    rfs = find_ragflows(cs)
    kb, kb_dirs = find_kbstack(cs)
    extra = []
    for k in ("V0_KEY", "V1_KEY"):   # 既有設定檔手動填的 key 也試（重跑 setup 不會弄丟）
        if os.environ.get(k):
            extra.append((os.environ[k], f"原設定檔的 {k}"))
    assign_keys(rfs, kb, extra)

    log(f"掃到 {len(rfs)} 套 RAGFlow、{len(kb)} 個 kb-stack 的 key 來源")
    for r in rfs:
        log(f"  {r['project']:20} {r['version']:12} {r['dialect']}  {r['url']}  image {r['image']}"
            f"  key：{r['key_source'] or '✗ 沒有可用的'}")
    v1 = [r for r in rfs if r["dialect"] == "v1"]
    v0 = [r for r in rfs if r["dialect"] == "v0"]
    # 多套舊版時，kb-stack 正在（或 switch 前）用的那套優先
    kb_ports = [port_of(u) for u, _, _ in kb]
    v0.sort(key=lambda r: (port_of(r["url"]) not in kb_ports, r["project"]))
    values, notes = {}, []
    if kb_dirs:
        values["KB_STACK_ENV"] = (os.path.join(kb_dirs[0], ".env"), "docker 掃描：kb-stack 的 compose 目錄")
    if v1:
        r = v1[0]
        values.update({"V1_URL": (r["url"], f"docker 掃描：{r['name']}（{r['version']}）"),
                       "V1_KEY": (r["key"] or "", r["key_source"] or "✗ 沒找到，見說明"),
                       "V1_PROJECT": (r["project"], "docker 掃描")})
        if len(v1) > 1:
            notes.append("另有 1.0：" + "、".join(f"{x['project']} {x['url']}" for x in v1[1:]))
    else:
        notes.append("這台沒有在跑的 RAGFlow 1.0")
    if v0:
        r = v0[0]
        values.update({"V0_URL": (r["url"], f"docker 掃描：{r['name']}（{r['version']}）"),
                       "V0_KEY": (r["key"] or "", r["key_source"] or "✗ 沒找到，見說明"),
                       "V0_PROJECT": (r["project"], "docker 掃描"),
                       "V0_NAME": ("v" + re.sub(r"\D", "", r["version"])[:3] if r["version"] != "unknown" else "v0", "")})
        if len(v0) > 1:
            notes.append("另有舊版：" + "、".join(f"{x['project']} {x['url']}" for x in v0[1:]))
    else:
        # 舊版在別台：kb-stack 記的網址還是可以用（只是沒有資源數字）
        remote = [(u, k, s) for u, k, s in kb if u and port_of(u) not in {port_of(x["url"]) for x in rfs}]
        for u, k, s in remote:
            if key_works(u.rstrip("/"), k):
                values.update({"V0_URL": (u.rstrip("/"), f"{s} 旁的 RAGFLOW_BASE_URL（不在這台）"), "V0_KEY": (k, s)})
                break
        if "V0_URL" not in values:
            notes.append("這台沒有舊版 RAGFlow，kb-stack 也沒有可用的舊版網址：手動填 V0_URL / V0_KEY")
    for k in ("V1_KEY", "V0_KEY"):
        if k in values and not values[k][0]:
            notes.append(f"{k} 沒找到能用的 key：到該版 Web → 右上頭像 → API 建一把，填進 {k}")

    if args.write:
        write_conf(args.write, args.template, values, notes)
        log(f"已寫入 {args.write}（權限 600）")
    for n in notes:
        log(f"  ⚠ {n}")
    ok = values.get("V1_KEY", ("", ""))[0] and values.get("V0_KEY", ("", ""))[0]
    return 0 if ok else 1


# ================================================================ fetch

FETCH_EXTS = ("pdf", "doc", "docx", "xls", "xlsx", "ppt", "pptx", "txt", "md", "html", "htm", "csv")
# 在 kb-worker-light 裡跑：只讀 Docmost 資料庫，路徑經 LocalAttachmentStorage.resolve 擋穿越
FETCH_NODE = r"""
const R = process.env.KB_APP_ROOT || '/app';
const { config } = await import(`${R}/src/config.mjs`);
const { getDocmostPool, closePools } = await import(`${R}/src/db/pool.mjs`);
const { LocalAttachmentStorage } = await import(`${R}/src/sources/storage.mjs`);
const root = config.docmostStorageRoot;
const st = root ? new LocalAttachmentStorage({ root }) : null;
const { rows } = await getDocmostPool().query(`
  SELECT s.slug, s.name AS space_name, a.id, a.file_name, a.file_path, a.file_size, a.file_ext
    FROM attachments a JOIN pages p ON p.id = a.page_id JOIN spaces s ON s.id = p.space_id
   WHERE a.deleted_at IS NULL AND p.deleted_at IS NULL`);
const out = rows.map((r) => {
  let path = null;
  try { path = st ? st.resolve(r.file_path) : null; } catch { path = null; }
  const ext = String(r.file_ext || String(r.file_name).split('.').pop() || '').replace(/^\./, '').toLowerCase();
  return { space: r.slug, spaceName: r.space_name, id: r.id, name: r.file_name, size: Number(r.file_size) || 0, ext, path };
});
await closePools();
// ★ 不能 console.log 後馬上 process.exit：stdout 是 pipe 時寫入是非同步的，
//   超過 pipe 緩衝（約 64KB）的部分會被截掉。等寫完再結束。
await new Promise((resolve) => process.stdout.write('@@FETCH@@' + JSON.stringify({ root: root || null, rows: out }) + '\n', resolve));
"""


def parse_fetch_output(raw):
    """kb-worker 的輸出 → 附件清單；前面可能夾著日誌行。截斷或沒有標記時丟出看得懂的錯誤。"""
    line = next((x for x in raw.splitlines() if x.startswith("@@FETCH@@")), None)
    if not line:
        raise RuntimeError(f"kb-worker-light 沒有回傳附件清單：{raw[-500:]}")
    try:
        return json.loads(line[len("@@FETCH@@"):])
    except ValueError as e:
        raise RuntimeError(f"附件清單不完整（{len(line)} 字元，可能被截斷）：{e}") from e


def kb_worker(cs):
    for c in cs:
        if labels_of(c).get("com.docker.compose.service") == "kb-worker-light":
            return c.get("Name", "").lstrip("/")
    return None


def sample(items, n):
    """依大小排序後平均抽 n 個：大檔小檔都有。"""
    items = sorted(items, key=lambda x: (x["size"], x["name"]))
    if len(items) <= n:
        return items
    step = len(items) / n
    return [items[int(i * step)] for i in range(n)]


def safe_name(name, used):
    base = os.path.basename(str(name).replace("\\", "/")) or "file"
    base = re.sub(r"[\x00-\x1f]", "_", base)
    cand, i = base, 1
    while cand in used or cand == "questions.txt":
        stem, ext = os.path.splitext(base)
        cand, i = f"{stem}_{i}{ext}", i + 1
    used.add(cand)
    return cand


def cmd_fetch(args):
    try:
        cs = containers()
    except (OSError, RuntimeError) as e:
        print(f"✗ 讀不到 docker：{e}", file=sys.stderr)
        return 1
    ctr = kb_worker(cs)
    if not ctr:
        print("✗ 找不到 kb-stack 的 kb-worker-light 容器（它掛著 Docmost 的附件）", file=sys.stderr)
        return 1
    raw = docker("exec", "-w", "/app", ctr, "node", "--input-type=module", "-e", FETCH_NODE)
    data = parse_fetch_output(raw)
    if not data.get("root"):
        print("✗ kb-stack 沒有設 DOCMOST_STORAGE_ROOT，讀不到附件檔案", file=sys.stderr)
        return 1
    limit = args.max_mb * 1048576
    # ~$ 開頭是 Office 開檔時留下的鎖定檔（不是文件，兩版都會解析失敗）；. 開頭是隱藏檔
    rows = [r for r in data["rows"] if r["ext"] in FETCH_EXTS and r["path"] and 0 < r["size"] <= limit
            and not os.path.basename(str(r["name"])).startswith(("~$", "."))]
    by = {}
    for r in rows:
        by.setdefault(r["space"], []).append(r)
    if args.space:
        slug = args.space[len("space_"):] if args.space.startswith("space_") else args.space
        if slug not in by:
            print(f"✗ 空間 {slug} 沒有可用的附件（{', '.join(FETCH_EXTS)}，≤ {args.max_mb} MB）", file=sys.stderr)
            return 1
        why = "指定"
    else:
        if not by:
            print("✗ Docmost 裡沒有可用的附件", file=sys.stderr)
            return 1
        slug = max(by, key=lambda k: (len(by[k]), sum(x["size"] for x in by[k])))
        why = f"{len(by)} 個空間裡附件最多的"
    files = by[slug]
    pick = {"complex-pdf": sample([x for x in files if x["ext"] == "pdf"], args.max),
            "general": sample([x for x in files if x["ext"] != "pdf"], args.max)}
    log(f"空間 {slug}（{files[0].get('spaceName') or ''}，{why}）：可用附件 {len(files)} 份，"
        f"抽 PDF {len(pick['complex-pdf'])}、其他 {len(pick['general'])} 份")

    # 舊的測試檔搬到 old-<時間>/，不刪
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    for cat in pick:
        d = os.path.join(args.out, cat)
        os.makedirs(d, exist_ok=True)
        old = [n for n in os.listdir(d) if n != "questions.txt" and os.path.isfile(os.path.join(d, n))]
        if old:
            dst = os.path.join(args.out, f"old-{stamp}", cat)
            os.makedirs(dst, exist_ok=True)
            for n in old:
                os.rename(os.path.join(d, n), os.path.join(dst, n))
            log(f"  {cat}/ 原有 {len(old)} 份搬到 {dst}")
    manifest = {"space": slug, "why": why, "fetched_at": stamp, "files": []}
    failed = 0
    for cat, items in pick.items():
        used = set()
        for r in items:
            name = safe_name(r["name"], used)
            dest = os.path.join(args.out, cat, name)
            try:
                docker("cp", f"{ctr}:{r['path']}", dest)
            except RuntimeError as e:
                failed += 1
                log(f"  ✗ {r['name']}：{e}")
                continue
            manifest["files"].append({"category": cat, "file": name, "attachment_id": r["id"], "bytes": r["size"]})
    with open(os.path.join(args.out, "manifest.json"), "w", encoding="utf-8") as fh:
        json.dump(manifest, fh, ensure_ascii=False, indent=2)
    n = len(manifest["files"])
    log(f"複製 {n} 份到 {args.out}（清單 manifest.json）" + (f"，{failed} 份失敗" if failed else ""))
    return 0 if n else 1


# ================================================================ space

def all_pages(api, path, what):
    out, page = [], 1
    while True:
        sep = "&" if "?" in path else "?"
        data = api.ok("GET", f"{path}{sep}page={page}&page_size={PAGE}", what=what)
        rows = data if isinstance(data, list) else (data or {}).get("docs") or (data or {}).get("datasets") or []
        out += rows
        if len(rows) < PAGE:
            return out
        page += 1


def num(d, *keys):
    for k in keys:
        if isinstance(d.get(k), (int, float)):
            return d[k]
    return 0


def duration(d):
    for k in ("process_duration", "process_duation"):
        v = d.get(k)
        if isinstance(v, (int, float)) and v > 0:
            return float(v)
    return None


def pct(values, q):
    v = sorted(values)
    if not v:
        return None
    k = (len(v) - 1) * q
    lo, hi = int(k), min(int(k) + 1, len(v) - 1)
    return v[lo] + (v[hi] - v[lo]) * (k - lo)


TEMP_PREFIXES = ("kbbench_", "kbstack_")


def pick_space(d0, d1, wanted):
    """→ (舊版 dataset, 1.0 dataset 或 None, 說明)。

    先找 kb-stack 的 space_*；兩版都沒有共同的 space_* 時，退一步找兩版都有的其他 dataset
    （例如用 migrate-datasets.py 搬過去的），都不比暫用的 kbbench_* / kbstack_*。"""
    by1 = {d["name"]: d for d in d1}
    docs = lambda d: num(d, "document_count", "doc_num")  # noqa: E731
    size = lambda d: (docs(d), num(d, "chunk_count", "chunk_num"))  # noqa: E731
    if wanted:
        for name in (wanted, f"space_{wanted}"):
            hit = [d for d in d0 if d.get("name") == name]
            if hit:
                return hit[0], by1.get(name), "指定"
        raise SystemExit(f"舊版沒有 dataset {wanted}（也沒有 space_{wanted}）")
    spaces = [d for d in d0 if str(d.get("name", "")).startswith("space_")]
    both = [d for d in spaces if d["name"] in by1 and docs(d) > 0 and docs(by1[d["name"]]) > 0]
    if both:
        best = max(both, key=size)
        return best, by1[best["name"]], f"兩版都有的 {len(both)} 個 kb-stack 空間裡附件最多的"
    others = [d for d in d0 if d.get("name") in by1 and not str(d.get("name", "")).startswith(TEMP_PREFIXES)
              and docs(d) > 0 and docs(by1[d["name"]]) > 0]
    if others:
        best = max(others, key=size)
        return best, by1[best["name"]], ("兩版沒有共同的 kb-stack 空間（space_*），改用兩版都有的 "
                                         f"{len(others)} 個 dataset 裡文件最多的")
    best = max(spaces, key=size, default=None)
    return best, None, "1.0 還沒有任何空間的資料"


def explain_nothing(d0, d1, ver0, ver1):
    """一個可比的 dataset 都沒有：把兩邊這把 key 看得到什麼印出來，讓人判斷是 key 的帳號不對還是真的沒資料。"""
    def show(label, ds):
        rows = sorted(ds, key=lambda d: -num(d, "document_count", "doc_num"))
        print(f"  {label}這把 key 看得到 {len(rows)} 個 dataset" + ("：" if rows else "（空的）"), file=sys.stderr)
        for d in rows[:15]:
            print(f"    {d.get('name', '')[:50]:50} {num(d, 'document_count', 'doc_num'):>6} 份", file=sys.stderr)
        if len(rows) > 15:
            print(f"    …另外 {len(rows) - 15} 個", file=sys.stderr)
    print("找不到兩版都有文件的 dataset，沒有東西可以比。", file=sys.stderr)
    show(f"舊版 {ver0} ", d0)
    show(f"1.0 {ver1} ", d1)
    print("""
  怎麼判斷：
  - 舊版看不到 space_*：kb-stack 建的 dataset 只有「kb-stack 用的那把 key 的帳號」看得到。
    確認設定檔的 V0_KEY 就是 kb-stack 容器裡的 RAGFLOW_API_KEY，而且 kb-stack 接的是這台：
      docker exec <kb-worker-light 容器> printenv KB_DEEP_PARSE_BACKEND RAGFLOW_BASE_URL RAGFLOW_API_KEY
    KB_DEEP_PARSE_BACKEND 不是 ragflow、或 RAGFLOW_BASE_URL 指向別台，這台舊版就不會有 kb-stack 的空間。
  - 舊版有 space_*、1.0 沒有：還沒讓 kb-stack 用 1.0 解析過（ragflow-migrate.sh switch + pilot，
    或開 RAGFLOW_MIRROR_BASE_URL 鏡像），或 1.0 的 key 不是 kb-stack 建 dataset 的那個帳號。
  - 要比其他程式的 dataset：--space <dataset 名稱>（兩版都要有同名的）。
  - 不想等 kb-stack：放測試檔到 BENCH_FILES，改用 bench-compare.sh run。""", file=sys.stderr)


def gen_questions(api0, ds0, docs, n):
    """從舊版每份附件最長的 chunk 出題：原文片段（verbatim）與關鍵字（keyword）各一題，答案是那份附件。"""
    qs = []
    for d in docs[:n]:
        try:
            data = api0.ok("GET", f"/api/v1/datasets/{ds0}/documents/{d['id']}/chunks?page=1&page_size=30", what="讀 chunks")
        except RuntimeError:
            continue
        chunks = (data or {}).get("chunks") or []
        text = max((c.get("content") or "" for c in chunks), key=len, default="")
        text = re.sub(r"\s+", " ", text).strip()
        if len(text) < 20:
            continue
        mid = len(text) // 2
        frag = text[max(0, mid - 20): mid + 20].strip()
        qs.append({"type": "verbatim", "question": frag, "doc": d["name"]})
        toks = sorted({t for t in re.findall(r"[A-Za-z]*\d[\w.\-/]*|[A-Za-z][A-Za-z\-]{5,}", text) if len(t) >= 3},
                      key=lambda t: (-len(t), t))[:3]
        if toks:
            qs.append({"type": "keyword", "question": " ".join(toks), "doc": d["name"]})
    return qs


def ask(api, ds_id, q, top_k, id2name):
    body = {"question": q, "dataset_ids": [ds_id], "top_k": max(top_k, 30), "page_size": top_k}
    t0 = datetime.now()
    st, p = api.call("POST", "/api/v1/retrieval", body)
    ms = (datetime.now() - t0).total_seconds() * 1000
    data = p.get("data") or {}
    chunks = data.get("chunks", []) if isinstance(data, dict) else []
    names = []
    for c in chunks[:top_k]:
        did = c.get("document_id") or c.get("doc_id")
        names.append(id2name.get(did) or c.get("document_keyword") or c.get("document_name") or c.get("docnm_kwd"))
    return st < 400 and p.get("code") == 0, ms, names


def cmd_space(args):
    def key(v):
        return os.environ.get(v[4:], "") if v and v.startswith("env:") else v
    api1, api0 = Api(args.v1, key(args.v1_key)), Api(args.v0, key(args.v0_key))
    _, ver1 = detect(api1)
    _, ver0 = detect(api0)
    d0 = all_pages(api0, "/api/v1/datasets", "列舊版 dataset")
    d1 = all_pages(api1, "/api/v1/datasets", "列 1.0 dataset")
    ds0, ds1, why = pick_space(d0, d1, args.space)
    if not ds0 or (not ds1 and not args.space and not str(ds0.get("name", "")).startswith("space_")):
        explain_nothing(d0, d1, ver0, ver1)
        return 3
    slug = ds0["name"][len("space_"):] if ds0["name"].startswith("space_") else ds0["name"]
    log(f"比對 {ds0['name']}（{why}）：舊版 {num(ds0, 'document_count', 'doc_num')} 份")
    if not ds1 and not ds0["name"].startswith("space_"):
        print(f"1.0 沒有 {ds0['name']}：先用 migrate-datasets.py 搬過去，或指定兩版都有的 dataset", file=sys.stderr)
        return 3
    if not ds1:
        print(f"\n1.0 還沒有 {ds0['name']}。這個比對不上傳檔案，要先讓 kb-stack 把這個空間用 1.0 重新解析一次：\n"
              f"  cd kb-stack && ./scripts/ragflow-migrate.sh switch && ./scripts/ragflow-migrate.sh pilot --space {slug}\n"
              f"（pilot 本身也會量效能；不想動 kb-stack 時改用 bench-compare.sh run 拿測試檔比）", file=sys.stderr)
        return 3
    docs0 = all_pages(api0, f"/api/v1/datasets/{ds0['id']}/documents", "列舊版文件")
    docs1 = all_pages(api1, f"/api/v1/datasets/{ds1['id']}/documents", "列 1.0 文件")
    idx1 = {}
    for d in docs1:
        idx1.setdefault(d.get("name"), []).append(d)

    rows = []
    for d in sorted(docs0, key=lambda x: x.get("name") or ""):
        cand = idx1.get(d.get("name"), [])
        t = next((x for x in cand if not d.get("size") or not x.get("size") or x["size"] == d["size"]), None)
        rows.append({"file": d.get("name"), "ext": os.path.splitext(d.get("name") or "")[1].lower().lstrip(".") or "?",
                     "bytes": num(d, "size"),
                     "v0_state": doc_state(d), "v0_s": duration(d), "v0_chunks": num(d, "chunk_count", "chunk_num"),
                     "v1_state": doc_state(t) if t else "missing", "v1_s": duration(t) if t else None,
                     "v1_chunks": num(t, "chunk_count", "chunk_num") if t else None})
    pairs = [r for r in rows if r["v0_state"] == r["v1_state"] == "done" and r["v0_s"] and r["v1_s"]]

    # 檢索：只用兩版都解析成功的附件出題
    both_done = [d for d in sorted(docs0, key=lambda x: x.get("name") or "")
                 if any(r["file"] == d.get("name") and r["v0_state"] == r["v1_state"] == "done" for r in rows)]
    # 平均分散挑，不要都挑同一類
    step = max(1, len(both_done) // max(1, args.questions))
    qs = gen_questions(api0, ds0["id"], both_done[::step], args.questions)
    id0 = {d["id"]: d.get("name") for d in docs0}
    id1 = {d["id"]: d.get("name") for d in docs1}
    ret = {"v0": [], "v1": []}
    for q in qs:
        for side, api, ds, idmap in (("v1", api1, ds1["id"], id1), ("v0", api0, ds0["id"], id0)):
            lat = []
            for i in range(args.runs):
                ok, ms, names = ask(api, ds, q["question"], args.top_k, idmap)
                lat.append(ms)
                if i == 0:
                    rank = next((j + 1 for j, n in enumerate(names) if n == q["doc"]), None)
                    ret[side].append({**q, "ok": ok, "rank": rank})
            ret[side][-1]["ms"] = statistics.mean(lat)

    out = args.out or os.path.join(os.path.expanduser("~"), "ragflow-bench", datetime.now().strftime("%Y%m%d-%H%M%S"))
    os.makedirs(out, exist_ok=True)
    result = {"space": ds0["name"], "why": why, "v1": {"url": args.v1, "version": ver1, "dataset": ds1["id"]},
              "v0": {"url": args.v0, "version": ver0, "dataset": ds0["id"]}, "rows": rows, "retrieval": ret}
    with open(os.path.join(out, "result.json"), "w", encoding="utf-8") as fh:
        json.dump(result, fh, ensure_ascii=False, indent=2)
    path = write_space_report(out, result, pairs, args)
    log(f"報告：{path}")
    return 0


def write_space_report(out, r, pairs, args):
    rows = r["rows"]
    f = lambda v, u="", nd=1: "—" if v is None else f"{v:,.{nd}f}{u}"  # noqa: E731

    def side(k):
        s = [x[f"{k}_s"] for x in pairs]
        done = sum(1 for x in rows if x[f"{k}_state"] == "done")
        return done, s

    n1, s1 = side("v1")
    n0, s0 = side("v0")
    L = [f"# 同一空間新舊版比較：{r['space']}（{datetime.now():%Y-%m-%d %H:%M}）", "",
         f"- 空間怎麼挑的：{r['why']}；兩版各自已經解析好的結果，**沒有上傳任何檔案**",
         f"- 1.0：{r['v1']['version']}（{r['v1']['url']}）；舊版：{r['v0']['version']}（{r['v0']['url']}）",
         "- 舊版的解析時間是當初解析時記下的，1.0 的是 kb-stack 重新解析時記下的；當時的機器負載可能不同", "",
         "## 解析", "", "| 項目 | 1.0 | 舊版 | 比值（1.0 ÷ 舊版） |", "|---|---:|---:|---:|",
         f"| 解析成功 | {n1} / {len(rows)} | {n0} / {len(rows)} | |",
         f"| 1.0 缺少的附件 | {sum(1 for x in rows if x['v1_state'] == 'missing')} | | |"]
    if pairs:
        ratios = sorted(a / b for a, b in zip(s1, s0) if b)
        L += [f"| 單份解析時間 平均（{len(pairs)} 份兩版都成功） | {f(statistics.mean(s1), ' s')} | {f(statistics.mean(s0), ' s')} "
              f"| {f(statistics.mean(s1) / statistics.mean(s0), '', 2)} |",
              f"| 單份解析時間 p95 | {f(pct(s1, .95), ' s')} | {f(pct(s0, .95), ' s')} | |",
              f"| 總解析時間 | {f(sum(s1), ' s')} | {f(sum(s0), ' s')} | {f(sum(s1) / sum(s0), '', 2)} |",
              f"| 逐份比值的中位數 | | | {f(pct(ratios, .5), '', 2)} |",
              f"| 變快 / 變慢的份數 | {sum(1 for a, b in zip(s1, s0) if a < b)} / {sum(1 for a, b in zip(s1, s0) if a > b)} | | |"]
        c1 = sum(x["v1_chunks"] or 0 for x in pairs)
        c0 = sum(x["v0_chunks"] or 0 for x in pairs)
        L.append(f"| chunks（兩版都成功的） | {c1:,} | {c0:,} | {f(c1 / c0, '', 2) if c0 else '—'} |")
    L.append("")
    exts = sorted({x["ext"] for x in pairs})
    if exts:
        L += ["### 依副檔名（兩版都成功的）", "", "| 副檔名 | 份數 | MB | 1.0 平均 | 舊版平均 | 比值 |", "|---|---:|---:|---:|---:|---:|"]
        for e in exts:
            xs = [x for x in pairs if x["ext"] == e]
            a = statistics.mean(x["v1_s"] for x in xs)
            b = statistics.mean(x["v0_s"] for x in xs)
            L.append(f"| .{e} | {len(xs)} | {sum(x['bytes'] for x in xs) / 1048576:,.1f} | {f(a, ' s')} | {f(b, ' s')} | {f(a / b, '', 2)} |")
        L.append("")
    ret = r["retrieval"]
    if ret["v1"]:
        L += ["## 檢索", "", f"題目從舊版每份附件最長的 chunk 自動產生：原文片段（verbatim）與關鍵字（keyword）各一題，"
              f"答案是那份附件；前 {args.top_k} 個結果裡有那份附件的 chunk 就算命中。", "",
              "| 題型 | 題數 | 1.0 命中率 | 舊版命中率 | 1.0 MRR | 舊版 MRR | 1.0 延遲平均 | 舊版延遲平均 |",
              "|---|---:|---:|---:|---:|---:|---:|---:|"]
        for t in ("verbatim", "keyword", None):
            a = [x for x in ret["v1"] if t is None or x["type"] == t]
            b = [x for x in ret["v0"] if t is None or x["type"] == t]
            if not a:
                continue
            hit = lambda xs: sum(1 for x in xs if x["rank"]) / len(xs)  # noqa: E731
            mrr = lambda xs: sum(1 / x["rank"] for x in xs if x["rank"]) / len(xs)  # noqa: E731
            L.append(f"| {t or '**全部**'} | {len(a)} | {hit(a):.0%} | {hit(b):.0%} | {mrr(a):.2f} | {mrr(b):.2f} "
                     f"| {statistics.mean(x['ms'] for x in a):,.0f} ms | {statistics.mean(x['ms'] for x in b):,.0f} ms |")
        L.append("")
        miss = [(x, y) for x, y in zip(ret["v1"], ret["v0"]) if bool(x["rank"]) != bool(y["rank"])]
        if miss:
            L += ["只有一版找到的題目：", "", "| 題型 | 題目 | 答案附件 | 1.0 名次 | 舊版名次 |", "|---|---|---|---|---|"]
            for x, y in miss[:30]:
                L.append(f"| {x['type']} | {x['question'][:50].replace('|', '/')} | {x['doc']} | {x['rank'] or '✗'} | {y['rank'] or '✗'} |")
            L.append("")
    L += ["## 各附件", "", "| 附件 | MB | 1.0 狀態 | 1.0 秒 | 1.0 chunks | 舊版狀態 | 舊版秒 | 舊版 chunks |",
          "|---|---:|---|---:|---:|---|---:|---:|"]
    for x in rows:
        L.append(f"| {x['file']} | {x['bytes'] / 1048576:,.2f} | {x['v1_state']} | {f(x['v1_s'])} | {x['v1_chunks'] if x['v1_chunks'] is not None else '—'} "
                 f"| {x['v0_state']} | {f(x['v0_s'])} | {x['v0_chunks']} |")
    L += ["", "## 怎麼讀", "",
          "- 比值 < 1 代表 1.0 比較快。逐份比值的中位數不受個別大檔影響，總解析時間的比值看整體。",
          "- 1.0 缺少的附件：kb-stack 還沒用 1.0 重新解析到（pilot / run 沒跑完）或解析失敗降級。",
          "- chunks 差很多時，看各附件表是哪幾份；1.0 預設的切法與舊版不同。",
          "- verbatim 題看文字有沒有正確抽出來（掃描檔的 OCR、表格），keyword 題看數字、型號這類關鍵字找不找得到。",
          "- 兩版的 embedding 不同時，命中率差異也包含 embedding 的差異。", ""]
    path = os.path.join(out, "report.md")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(L))
    return path


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0], epilog=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="action", required=True)
    d = sub.add_parser("discover")
    d.add_argument("--write")
    d.add_argument("--template", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "bench.conf.example"))
    f = sub.add_parser("fetch")
    f.add_argument("--out", required=True)
    f.add_argument("--space")
    f.add_argument("--max", type=int, default=20)
    f.add_argument("--max-mb", type=int, default=50)
    s = sub.add_parser("space")
    for k in ("--v1", "--v1-key", "--v0", "--v0-key"):
        s.add_argument(k, required=True)
    s.add_argument("--space")
    s.add_argument("--questions", type=int, default=20)
    s.add_argument("--top-k", type=int, default=5)
    s.add_argument("--runs", type=int, default=3)
    s.add_argument("--out")
    args = ap.parse_args(argv)
    try:
        return {"discover": cmd_discover, "fetch": cmd_fetch, "space": cmd_space}[args.action](args)
    except RuntimeError as e:
        print(f"✗ {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
