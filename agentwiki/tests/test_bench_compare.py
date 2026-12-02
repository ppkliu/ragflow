"""bench-compare.sh 與 bench.py 檢索命中的測試：兩台假 RAGFlow（0.26 與 1.0 方言），不需要真的 RAGFlow 與 docker。

  python3 agentwiki/tests/test_bench_compare.py

假伺服器：建 dataset、上傳、觸發解析（立刻完成）、列文件、retrieval（回傳內容含問題字詞的檔案）。
"""
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.normpath(os.path.join(HERE, "..", ".."))
SCRIPT = os.path.join(REPO, "agentwiki", "bench-compare.sh")
spec = importlib.util.spec_from_file_location("bench", os.path.join(REPO, "agentwiki", "bench.py"))
bench = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bench)
sys.path.insert(0, os.path.join(REPO, "agentwiki"))
spec2 = importlib.util.spec_from_file_location("bench_scan", os.path.join(REPO, "agentwiki", "bench-scan.py"))
scan = importlib.util.module_from_spec(spec2)
spec2.loader.exec_module(scan)


class Fake:
    def __init__(self, dialect, version, key):
        self.dialect, self.version, self.key = dialect, version, key
        self.datasets, self.docs, self.n = {}, {}, 0
        self.fail_doc_list = 0     # 列文件前幾次回 500（模擬解析中忙到查不到）

    def nid(self):
        self.n += 1
        return f"{self.dialect}{self.n:04d}"

    def seed(self, ds_name, docs):
        """已經解析好的 dataset：docs = [(檔名, 內容, 狀態, 解析秒數, chunks)]"""
        i = self.nid()
        self.datasets[i] = {"id": i, "name": ds_name}
        self.docs[i] = []
        key = "ingestion_status" if self.dialect == "v1" else "run"
        for name, content, state, secs, chunks in docs:
            self.docs[i].append({"id": self.nid(), "name": name, "content": content, "size": len(content.encode()),
                                 key: state, "process_duration": secs, "chunk_count": chunks})
        return i


def handler(fake):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def reply(self, payload, status=200):
            b = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)

        def body(self):
            n = int(self.headers.get("Content-Length") or 0)
            return self.rfile.read(n) if n else b""

        def go(self, m):
            path = urlparse(self.path).path
            raw = self.body()
            if path == "/api/v1/system/version" and fake.dialect == "v1":
                return self.reply({"code": 0, "data": {"version": fake.version}})
            if self.headers.get("Authorization") != f"Bearer {fake.key}":
                return self.reply({"code": 109, "message": "Authentication error: API key is invalid!"})
            if path == "/v1/system/version" and fake.dialect == "v0":
                return self.reply({"code": 0, "data": fake.version})
            parts = path.strip("/").split("/")
            if path == "/api/v1/datasets" and m == "GET":
                rows = [{**d, "document_count": len(fake.docs.get(d["id"], []))} for d in fake.datasets.values()]
                return self.reply({"code": 0, "data": rows})
            if len(parts) == 7 and parts[6] == "chunks" and m == "GET":
                d = next(x for x in fake.docs[parts[3]] if x["id"] == parts[5])
                return self.reply({"code": 0, "data": {"chunks": [{"content": d["content"]}], "total": 1}})
            if path == "/api/v1/datasets" and m == "POST":
                b = json.loads(raw)
                if fake.dialect == "v1" and "parse_type" not in b:
                    return self.reply({"code": 101, "message": "parse_type required"})
                i = fake.nid()
                fake.datasets[i] = {"id": i, "name": b["name"]}
                fake.docs[i] = []
                return self.reply({"code": 0, "data": fake.datasets[i]})
            if path == "/api/v1/datasets" and m == "DELETE":
                for i in json.loads(raw)["ids"]:
                    fake.datasets.pop(i, None)
                return self.reply({"code": 0})
            if len(parts) == 5 and parts[4] == "documents" and m == "POST":
                name = raw.split(b'filename="')[1].split(b'"')[0].decode()
                content = raw.split(b"\r\n\r\n", 1)[1].rsplit(b"\r\n--", 1)[0].decode()
                i = fake.nid()
                key = "ingestion_status" if fake.dialect == "v1" else "run"
                fake.docs[parts[3]].append({"id": i, "name": name, "content": content, key: "UNSTART"})
                return self.reply({"code": 0, "data": [{"id": i}]})
            if len(parts) == 5 and parts[4] == "documents" and m == "GET" and fake.fail_doc_list > 0:
                fake.fail_doc_list -= 1
                return self.reply({"code": 500, "message": "busy"}, 500)
            if len(parts) == 5 and parts[4] == "documents" and m == "GET":
                return self.reply({"code": 0, "data": {"docs": fake.docs[parts[3]], "total": len(fake.docs[parts[3]])}})
            if len(parts) == 5 and parts[4] == "chunks" and m == "POST":
                for d in fake.docs[parts[3]]:
                    d["ingestion_status" if fake.dialect == "v1" else "run"] = "COMPLETED" if fake.dialect == "v1" else "DONE"
                    d.update({"chunk_count": 2, "token_count": 50, "process_duration": 1.5})
                return self.reply({"code": 0})
            if path == "/api/v1/retrieval":
                b = json.loads(raw)
                docs = [d for ds in b["dataset_ids"] for d in fake.docs.get(ds, [])]
                words = b["question"].split()
                hits = [d for d in docs if any(w in d["content"] for w in words)]
                rest = [d for d in docs if d not in hits]
                # 1.0 把對的放第一、0.26 放第二：命中率一樣、MRR 不同
                order = hits + rest if fake.dialect == "v1" else rest[:1] + hits + rest[1:]
                return self.reply({"code": 0, "data": {"chunks": [{"content": d["content"], "document_id": d["id"]}
                                                                  for d in order]}})
            return self.reply({"code": 404, "message": f"no route {m} {path}"}, 404)

        def do_GET(self):
            self.go("GET")

        def do_POST(self):
            self.go("POST")

        def do_DELETE(self):
            self.go("DELETE")

    return H


def serve(fake):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler(fake))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, srv.server_address[1]


class HitTest(unittest.TestCase):
    def test_html_table_chunks_are_compared_as_plain_text(self):
        self.assertEqual(bench.plain("<table><tr><td>工頻磁場</td><td>PASS</td></tr></table> &gt; 6.2"),
                         "工頻磁場 PASS > 6.2")
        chunks = [{"content": "<tr><td>Port</td><td>NA</td></tr>"},
                  {"content": "<td>0.282</td><td>41.897</td><td>32.261</td>"}]
        self.assertEqual(bench.first_hit(chunks, ["41.897 32.261"], 5), 2, "同樣的值，一邊是表格標記也要命中")

    def test_first_hit_and_questions_file(self):
        chunks = [{"content": "無關"}, {"content_with_weight": "額定電壓 220 V"}]
        self.assertEqual(bench.first_hit(chunks, ["220V"], 5), 2, "忽略空白")
        self.assertIsNone(bench.first_hit(chunks, ["220V"], 1), "只看前 top_k 個")
        self.assertIsNone(bench.first_hit([], ["x"], 5))
        d = tempfile.mkdtemp()
        try:
            qf = os.path.join(d, "q.txt")
            with open(qf, "w", encoding="utf-8") as f:
                f.write("# 註解\n\n電壓多少 | 220V，110V\n只量延遲\n")
            args = bench.argparse.Namespace(question=["命令列"], questions_file=qf)
            self.assertEqual(bench.load_questions(args),
                             [("命令列", []), ("電壓多少", ["220V", "110V"]), ("只量延遲", [])])
        finally:
            shutil.rmtree(d)


class Base(unittest.TestCase):
    """兩台假 RAGFlow、測試檔與設定檔；不含測試，給各組測試繼承。"""
    def setUp(self):
        self.v1, self.v0 = Fake("v1", "v1.0.0", "k1-secret-key"), Fake("v0", "v0.26.4", "k0-secret-key")
        self.s1, self.p1 = serve(self.v1)
        self.s0, self.p0 = serve(self.v0)
        self.tmp = tempfile.mkdtemp()
        t = self.tmp
        # 1.0 的 docker/.env：埠、key、project 都從這裡讀
        self.v1env = os.path.join(t, "ragflow.env")
        with open(self.v1env, "w") as f:
            f.write(f"SVR_HTTP_PORT={self.p1}\nRAGFLOW_KB_API_KEY=k1-secret-key\nCOMPOSE_PROJECT_NAME=ragflow-v100\n")
        # kb-stack 還接著舊版：0.26 的網址與 key 從它的 .env 讀
        self.kbenv = os.path.join(t, "kb.env")
        with open(self.kbenv, "w") as f:
            f.write(f"RAGFLOW_BASE_URL=http://127.0.0.1:{self.p0}\nRAGFLOW_API_KEY=k0-secret-key\n")
        self.files = os.path.join(t, "files")
        for c, name, text in (("general", "a.txt", "請假 三天 部門主管 核准"), ("general", "b.md", "其他 內容"),
                              ("complex-pdf", "t.txt", "型號 X1 額定電壓 220V")):
            os.makedirs(os.path.join(self.files, c), exist_ok=True)
            with open(os.path.join(self.files, c, name), "w", encoding="utf-8") as f:
                f.write(text)
        with open(os.path.join(self.files, "general", "questions.txt"), "w", encoding="utf-8") as f:
            f.write("# 題目\n請假 | 部門主管\n找不到的題目 | 不存在的字\n")
        self.out = os.path.join(t, "out")
        self.conf = os.path.join(t, "bench.conf")
        self.write_conf()

    def write_conf(self, **extra):
        kv = {"V1_ENV": self.v1env, "KB_STACK_ENV": self.kbenv, "BENCH_FILES": self.files, "OUT": self.out,
              "NO_STATS": "1", "RETRIEVAL_RUNS": "2", "INTERVAL": "0.1", **extra}
        with open(self.conf, "w") as f:
            f.write("# 測試\n" + "".join(f"{k}={v}  # 註解\n" for k, v in kv.items()))

    def tearDown(self):
        for s in (self.s1, self.s0):
            s.shutdown()
            s.server_close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def sh(self, *args, env=None):
        e = {k: v for k, v in os.environ.items() if not k.startswith(("V0_", "V1_", "RAGFLOW_BENCH"))}
        e.update(env or {})
        r = subprocess.run(["bash", SCRIPT, "--conf", self.conf, *args], cwd=REPO, capture_output=True,
                           text=True, env=e, timeout=120)
        return r.returncode, r.stdout + r.stderr


class CompareTest(Base):
    def test_check_resolves_keys_and_sources(self):
        code, out = self.sh("check")
        self.assertEqual(code, 0, out)
        self.assertIn(f"http://127.0.0.1:{self.p1}", out)
        self.assertIn("RAGFLOW_KB_API_KEY", out)
        self.assertIn(f"{self.kbenv} 的 RAGFLOW_API_KEY", out)
        self.assertIn("v1.0.0（v1 API），key 有效", out)
        self.assertIn("v0.26.4（v0 API），key 有效", out)
        self.assertNotIn("k1-secret-key", out, "key 要遮住")
        self.assertNotIn("k0-secret-key", out)

    def test_check_reports_bad_key_and_switched_kb_stack(self):
        # kb-stack 已經 switch 到 1.0：它的 .env 指向 1.0 的埠，不能拿來當 0.26 的 key
        with open(self.kbenv, "w") as f:
            f.write(f"RAGFLOW_BASE_URL=http://127.0.0.1:{self.p1}\nRAGFLOW_API_KEY=k1-secret-key\n")
        code, out = self.sh("check")
        self.assertEqual(code, 2)
        self.assertIn("缺 URL 或 key", out)
        # 補上 key 檔但 key 錯
        kf = os.path.join(self.tmp, "v0.key")
        with open(kf, "w") as f:
            f.write("wrong\n")
        self.write_conf(V0_URL=f"http://127.0.0.1:{self.p0}", V0_KEY_FILE=kf)
        code, out = self.sh("check")
        self.assertEqual(code, 2)
        self.assertIn("key 無效", out)

    def test_run_all_twice_writes_summary(self):
        code, out = self.sh("run", "all", "--twice")
        self.assertEqual(code, 0, out)
        [stamp] = os.listdir(self.out)
        root = os.path.join(self.out, stamp)
        self.assertEqual(sorted(x for x in os.listdir(root) if os.path.isdir(os.path.join(root, x))),
                         ["complex-pdf", "complex-pdf-reversed", "general", "general-reversed"])
        with open(os.path.join(root, "general", "summary.json"), encoding="utf-8") as f:
            s = json.load(f)
        self.assertEqual(s["v100"]["hit"], 0.5, "兩題中一題有預期字詞")
        self.assertEqual(s["v100"]["mrr"], 0.5)
        self.assertEqual(s["v026"]["mrr"], 0.25, "0.26 把答案排第二")
        with open(os.path.join(root, "general", "report.md"), encoding="utf-8") as f:
            report = f.read()
        self.assertIn("RAGFlow 效能比較：一般文件", report)
        self.assertIn("檢索命中率", report)
        with open(os.path.join(root, "summary.md"), encoding="utf-8") as f:
            summary = f.read()
        self.assertIn("## general-reversed", summary)
        self.assertIn("v100（v1.0.0）", summary)
        self.assertIn("v026（v0.26.4）", summary)
        self.assertEqual(self.v1.datasets, {}, "暫用 dataset 跑完要刪")
        self.assertEqual(self.v0.datasets, {})
        code, rep = self.sh("report")
        self.assertEqual(code, 0)
        self.assertIn("比較總表", rep)

    def test_run_without_files_says_where_to_put_them(self):
        empty = os.path.join(self.tmp, "empty")
        self.write_conf(BENCH_FILES=empty)
        code, out = self.sh("run", "all")
        self.assertEqual(code, 2)
        self.assertIn(f"{empty}/general/", out)
        self.assertIn(f"{empty}/complex-pdf/", out)
        self.assertIn("fetch", out)
        self.assertFalse(os.path.exists(self.out), "不能寫出空的總表")

    def test_busy_server_status_errors_do_not_abort_the_run(self):
        # 正式機實際發生過：0.26 解析 PDF 時忙到查詢逾時，整個版本被記成 timed out
        self.v0.fail_doc_list = 3
        code, out = self.sh("run", "general")
        self.assertEqual(code, 0, out)
        [stamp] = os.listdir(self.out)
        with open(os.path.join(self.out, stamp, "general", "summary.json"), encoding="utf-8") as f:
            s = json.load(f)
        self.assertEqual(s["v026"]["ok"], "2 / 2")
        self.assertEqual(s["v026"]["errors"], [])
        self.assertIn("查詢狀態失敗（第 1 次）", out)

    def test_errors_name_the_step(self):
        self.v0.key = "rotated"   # 建 dataset 那一步就失敗
        self.write_conf(V0_URL=f"http://127.0.0.1:{self.p0}", V0_KEY="k0-secret-key")
        res = bench.run_target({"name": "v026", "url": f"http://127.0.0.1:{self.p0}", "key": "k0-secret-key",
                                "project": "x", "embedding": None}, [os.path.join(self.files, "general", "a.txt")],
                               bench.argparse.Namespace(no_stats=True, chunk_method="naive", timeout=5, poll=0,
                                                        question=None, questions_file=None, auto_questions=0,
                                                        cooldown=0, keep=False, top_k=5, retrieval_runs=1),
                               "t")
        self.assertTrue(res["errors"][0].startswith("建立 dataset："), res["errors"])

    def test_run_refuses_when_check_fails(self):
        self.write_conf(V1_KEY="bad")
        code, out = self.sh("run", "general")
        self.assertEqual(code, 2)
        self.assertIn("設定有問題", out)
        self.assertFalse(os.path.exists(self.out))


def fake_docker(tmp, inspect, exec_out=None):
    """PATH 裡的假 docker：ps -q 與 inspect 回傳給定的容器；exec 印 exec_out；
    cp <容器>:<路徑> <目的> 把主機上的同一個路徑複製過去（測試裡「容器內路徑」就是主機的暫存檔）。"""
    bindir = os.path.join(tmp, "bin")
    os.makedirs(bindir, exist_ok=True)
    data = os.path.join(tmp, "inspect.json")
    with open(data, "w") as f:
        json.dump(inspect, f)
    ex = os.path.join(tmp, "exec.out")
    with open(ex, "w") as f:
        f.write(exec_out or "")
    with open(os.path.join(bindir, "docker"), "w") as f:
        f.write("#!/bin/sh\n"
                f'case "$1" in ps) python3 -c "import json;[print(c[\'Id\']) for c in json.load(open(\'{data}\'))]" ;;\n'
                f'  inspect) cat "{data}" ;;\n'
                f'  exec) cat "{ex}" ;;\n'
                '  cp) src="${2#*:}"; cp "$src" "$3" ;;\n'
                '  *) exit 0 ;; esac\n')
    os.chmod(os.path.join(bindir, "docker"), 0o755)
    return bindir


def container(cid, name, image, project, service, env, ports=None, workdir=None):
    lab = {"com.docker.compose.project": project, "com.docker.compose.service": service}
    if workdir:
        lab["com.docker.compose.project.working_dir"] = workdir
    return {"Id": cid, "Name": "/" + name, "Config": {"Image": image, "Env": [f"{k}={v}" for k, v in env.items()],
                                                       "Labels": lab},
            "NetworkSettings": {"Ports": {cp: [{"HostIp": "0.0.0.0", "HostPort": str(hp)}] for cp, hp in (ports or {}).items()}}}


class SetupTest(Base):
    def test_setup_scans_docker_and_writes_conf(self):
        kbdir = os.path.join(self.tmp, "kb-stack")
        os.makedirs(kbdir)
        bindir = fake_docker(self.tmp, [
            container("a1", "ragflow-v100-ragflow-1", "agentwiki-ragflow:v1.0.0", "ragflow-v100", "ragflow",
                      {"RAGFLOW_KB_API_KEY": "k1-secret-key"}, {"80/tcp": 1, "9380/tcp": self.p1}),
            container("a2", "docker-ragflow-1", "infiniflow/ragflow:v0.26.4", "docker", "ragflow-cpu",
                      {}, {"9380/tcp": self.p0}),
            container("a3", "docker-es01-1", "elasticsearch:8.11.3", "docker", "es01", {}),
            container("a4", "kb-stack-kb-worker-light-1", "kb-stack:latest", "kb-stack", "kb-worker-light",
                      {"RAGFLOW_BASE_URL": f"http://192.0.2.9:{self.p0}", "RAGFLOW_API_KEY": "k0-secret-key"},
                      workdir=kbdir),
        ])
        conf = os.path.join(self.tmp, "new.conf")
        with open(conf, "w") as f:
            f.write("OLD=1\n")
        env = {"PATH": bindir + os.pathsep + os.environ["PATH"], "BENCH_FILES": self.files, "OUT": self.out}
        r = subprocess.run(["bash", SCRIPT, "--conf", conf, "setup"], cwd=self.tmp, capture_output=True, text=True,
                           env={**{k: v for k, v in os.environ.items() if not k.startswith(("V0_", "V1_"))}, **env},
                           timeout=120)
        out = r.stdout + r.stderr
        self.assertEqual(r.returncode, 0, out)
        with open(conf) as f:
            text = f.read()
        self.assertIn(f"V1_URL=http://127.0.0.1:{self.p1}", text)
        self.assertIn("V1_KEY=k1-secret-key", text)
        self.assertIn("V1_PROJECT=ragflow-v100", text)
        self.assertIn(f"V0_URL=http://127.0.0.1:{self.p0}", text)
        self.assertIn("V0_KEY=k0-secret-key", text)
        self.assertIn("kb-stack 容器 kb-stack-kb-worker-light-1 的 RAGFLOW_API_KEY", text)
        self.assertIn("V0_PROJECT=docker", text)
        self.assertIn("V0_NAME=v026", text)
        self.assertEqual(oct(os.stat(conf).st_mode & 0o777), "0o600")
        self.assertTrue(any(x.startswith("new.conf.bak-") for x in os.listdir(self.tmp)), "舊設定檔要留備份")
        self.assertIn("設定 OK", out)
        self.assertNotIn("k0-secret-key", out, "終端機上不印 key")


class SpaceTest(Base):
    def seed(self, v1_docs=True):
        big = [("a.pdf", "第一份 型號 AX-2000 額定電壓 220V 的規格表", "DONE", 100.0, 10),
               ("b.docx", "請假 三天 以上 由部門主管 核准 流程 Policy-2024", "DONE", 20.0, 4),
               ("c.pdf", "掃描檔 內容 很短 但是 超過二十個字 的 文字 ScanDoc-77", "DONE", 300.0, 6)]
        self.v0.seed("space_big", big)
        self.v0.seed("space_small", big[:1])
        self.v0.seed("other_tool", big)
        if v1_docs:
            self.v1.seed("space_big", [("a.pdf", big[0][1], "COMPLETED", 40.0, 12),
                                       ("b.docx", big[1][1], "COMPLETED", 10.0, 4)])
            self.v1.seed("space_small", [("a.pdf", big[0][1], "COMPLETED", 40.0, 12)])

    def test_space_compares_largest_space_without_uploading(self):
        self.seed()
        code, out = self.sh("space")
        self.assertEqual(code, 0, out)
        [d] = [x for x in os.listdir(self.out) if x.endswith("-space")]
        with open(os.path.join(self.out, d, "report.md"), encoding="utf-8") as f:
            report = f.read()
        self.assertIn("space_big", report)
        self.assertIn("沒有上傳任何檔案", report)
        self.assertIn("| 解析成功 | 2 / 3 | 3 / 3 |", report)
        self.assertIn("| 1.0 缺少的附件 | 1 |", report)
        self.assertIn("| 總解析時間 | 50.0 s | 120.0 s | 0.42 |", report)
        self.assertIn("| .pdf | 1 |", report)
        with open(os.path.join(self.out, d, "result.json"), encoding="utf-8") as f:
            res = json.load(f)
        self.assertTrue(res["retrieval"]["v1"], "要自動出題")
        self.assertTrue(all(q["doc"] in ("a.pdf", "b.docx") for q in res["retrieval"]["v1"]), "只用兩版都成功的出題")
        self.assertTrue(all(x["rank"] for x in res["retrieval"]["v1"]))
        self.assertEqual((len(self.v1.datasets), len(self.v0.datasets)), (2, 3), "不能建 dataset")
        self.assertEqual(sum(len(x) for x in self.v1.docs.values()), 3, "不能上傳檔案")

    def test_space_without_v1_data_explains_how_to_get_it(self):
        self.seed(v1_docs=False)
        code, out = self.sh("space")
        self.assertEqual(code, 3, out)
        self.assertIn("ragflow-migrate.sh switch", out)
        self.assertIn("pilot --space big", out)
        self.assertEqual(len(self.v1.datasets), 0, "不能在 1.0 建任何東西")

    def test_pick_space_rules(self):
        d0 = [{"name": "space_a", "document_count": 5}, {"name": "space_b", "document_count": 9},
              {"name": "tool_x", "document_count": 99}]
        d1 = [{"name": "space_a", "document_count": 5}, {"name": "space_b", "document_count": 0}]
        ds0, ds1, _ = scan.pick_space(d0, d1, None)
        self.assertEqual(ds0["name"], "space_a", "1.0 裡沒資料的 space_b 不能選")
        ds0, ds1, _ = scan.pick_space(d0, d1, "b")
        self.assertEqual((ds0["name"], ds1["name"]), ("space_b", "space_b"))
        ds0, ds1, _ = scan.pick_space(d0, [], None)
        self.assertEqual((ds0["name"], ds1), ("space_b", None))
        # 沒有共同的 space_*：退一步用兩版都有的其他 dataset，不用暫用的
        d0 = [{"name": "tool_x", "document_count": 3}, {"name": "kbbench_v1", "document_count": 99}]
        d1 = [{"name": "tool_x", "document_count": 3}, {"name": "kbbench_v1", "document_count": 99}]
        ds0, ds1, why = scan.pick_space(d0, d1, None)
        self.assertEqual((ds0["name"], ds1["name"]), ("tool_x", "tool_x"))
        self.assertIn("沒有共同的 kb-stack 空間", why)
        ds0, _, _ = scan.pick_space(d0, d1, "tool_x")
        self.assertEqual(ds0["name"], "tool_x", "--space 也收完整的 dataset 名稱")

    def test_space_with_no_shared_dataset_lists_what_the_keys_see(self):
        self.v0.seed("other_account_ds", [("a.pdf", "x" * 30, "DONE", 1.0, 1)])
        code, out = self.sh("space")
        self.assertEqual(code, 3, out)
        self.assertIn("舊版", out)
        self.assertIn("other_account_ds", out)
        self.assertIn("printenv KB_DEEP_PARSE_BACKEND", out)


class SoloTest(Base):
    def test_solo_runs_only_v1_with_auto_questions(self):
        # 沒有舊版的設定也能跑；沒有題目檔時自動出題
        os.remove(os.path.join(self.files, "general", "questions.txt"))
        with open(os.path.join(self.files, "general", "a.txt"), "w", encoding="utf-8") as f:
            f.write("員工請假超過三天以上，須先經部門主管核准，再送人事單位備查，並於系統登錄請假紀錄。")
        with open(self.kbenv, "w") as f:
            f.write("")
        code, out = self.sh("solo", "all", "--twice")
        self.assertEqual(code, 0, out)
        code2, out2 = self.sh("check", env={"ONLY": "v1"})
        self.assertIn("略過（solo", out2)
        [stamp] = os.listdir(self.out)
        root = os.path.join(self.out, stamp)
        self.assertIn("general-repeat", os.listdir(root))
        with open(os.path.join(root, "general", "summary.json"), encoding="utf-8") as f:
            s = json.load(f)
        self.assertEqual(list(s), ["v100"], "只有 1.0")
        self.assertGreater(s["v100"]["judged"], 0, "要自動出題")
        self.assertEqual(s["v100"]["hit"], 1.0, "自動題目是原文片段，假伺服器找得回來")
        with open(os.path.join(root, "summary.md"), encoding="utf-8") as f:
            summary = f.read()
        self.assertIn("# RAGFlow 1.0 效能報表", summary)
        self.assertIn("依副檔名", summary)
        self.assertIn("| .txt |", summary)
        self.assertNotIn("v026", summary)
        self.assertEqual(self.v0.datasets, {}, "舊版完全不碰")


class FetchTest(Base):
    def test_fetch_copies_largest_space_attachments(self):
        store = os.path.join(self.tmp, "storage")
        os.makedirs(store)
        rows = []
        for space, n, ext in (("big", 4, "pdf"), ("big", 3, "docx"), ("small", 2, "pdf")):
            for i in range(n):
                path = os.path.join(store, f"{space}{ext}{i}.{ext}")
                with open(path, "wb") as f:
                    f.write(b"x" * (100 * (i + 1)))
                rows.append({"space": space, "spaceName": space.upper(), "id": f"{space}-{ext}-{i}",
                             "name": f"同名.{ext}" if i < 2 else f"{space}{i}.{ext}",
                             "size": 100 * (i + 1), "ext": ext, "path": path})
        rows.append({"space": "big", "id": "z", "name": "a.zip", "size": 10, "ext": "zip", "path": "/x"})
        # Office 開檔留下的鎖定檔：不是文件，不能抽到
        for i in range(5):
            rows.append({"space": "big", "id": f"lock{i}", "name": f"~$lock{i}.docx", "size": 162, "ext": "docx",
                         "path": rows[0]["path"]})
        rows.append({"space": "big", "id": "y", "name": "gone.pdf", "size": 10, "ext": "pdf", "path": None})
        bindir = fake_docker(self.tmp, [container("w1", "kb-stack-kb-worker-light-1", "kb", "kb-stack", "kb-worker-light", {})],
                             exec_out="log line\n@@FETCH@@" + json.dumps({"root": store, "rows": rows}) + "\n")
        old = os.path.join(self.files, "general", "a.txt")
        code, out = self.sh("fetch", "--max", "3", env={"PATH": bindir + os.pathsep + os.environ["PATH"]})
        self.assertEqual(code, 0, out)
        self.assertIn("空間 big", out)
        pdfs = sorted(os.listdir(os.path.join(self.files, "complex-pdf")))
        gen = sorted(x for x in os.listdir(os.path.join(self.files, "general")) if x != "questions.txt")
        self.assertEqual(len([x for x in pdfs if x.endswith(".pdf")]), 3, "每類最多 --max 份")
        self.assertEqual(len(gen), 3)
        self.assertFalse(any(x.startswith("~$") for x in gen), "不能抽到 Office 鎖定檔")
        self.assertIn("同名_1.docx", gen, "同名檔不能互相覆蓋")
        self.assertTrue(os.path.exists(os.path.join(self.files, "general", "questions.txt")), "題目檔保留")
        self.assertFalse(os.path.exists(old), "原有測試檔要搬走")
        olds = [x for x in os.listdir(self.files) if x.startswith("old-")]
        self.assertEqual(len(olds), 1)
        self.assertTrue(os.path.exists(os.path.join(self.files, olds[0], "general", "a.txt")), "搬到 old-，不刪")
        with open(os.path.join(self.files, "manifest.json"), encoding="utf-8") as f:
            m = json.load(f)
        self.assertEqual(m["space"], "big")
        self.assertEqual(len(m["files"]), 6)

    @unittest.skipUnless(shutil.which("node"), "需要 node")
    def test_fetch_node_output_is_not_truncated_through_a_pipe(self):
        # 正式機實際發生過：附件清單超過 64KB，console.log 後 process.exit 把輸出截斷
        app = os.path.join(self.tmp, "app")
        for rel, code in (
            ("src/config.mjs", "export const config = { docmostStorageRoot: '/s' };"),
            ("src/db/pool.mjs", "export function getDocmostPool() { return { query: async () => ({ rows: "
             "Array.from({ length: 5000 }, (_, i) => ({ slug: 'big', space_name: 'Big', id: 'att-' + i, "
             "file_name: '很長的附件名稱_' + i + '.pdf', file_path: 'p/' + i + '.pdf', file_size: i, file_ext: 'pdf' })) }) }; }\n"
             "export async function closePools() {}"),
            ("src/sources/storage.mjs", "export class LocalAttachmentStorage { constructor({ root }) { this.root = root; } "
             "resolve(p) { return this.root + '/' + p; } }"),
        ):
            os.makedirs(os.path.dirname(os.path.join(app, rel)), exist_ok=True)
            with open(os.path.join(app, rel), "w", encoding="utf-8") as f:
                f.write(code)
        r = subprocess.run(["node", "--input-type=module", "-e", scan.FETCH_NODE], capture_output=True, text=True,
                           env={**os.environ, "KB_APP_ROOT": app}, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertGreater(len(r.stdout), 200_000, "要大到超過 pipe 緩衝")
        data = scan.parse_fetch_output("某行日誌\n" + r.stdout)
        self.assertEqual(len(data["rows"]), 5000)
        self.assertEqual(data["rows"][-1]["path"], "/s/p/4999.pdf")
        with self.assertRaises(RuntimeError):
            scan.parse_fetch_output(r.stdout[:61131])

    def test_fetch_without_kb_worker_fails_clearly(self):
        bindir = fake_docker(self.tmp, [])
        code, out = self.sh("fetch", env={"PATH": bindir + os.pathsep + os.environ["PATH"]})
        self.assertEqual(code, 1)
        self.assertIn("kb-worker-light", out)


if __name__ == "__main__":
    unittest.main(verbosity=1)
