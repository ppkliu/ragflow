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


class CompareTest(unittest.TestCase):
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
        self.assertIn("space", out)
        self.assertFalse(os.path.exists(self.out), "不能寫出空的總表")

    def test_run_refuses_when_check_fails(self):
        self.write_conf(V1_KEY="bad")
        code, out = self.sh("run", "general")
        self.assertEqual(code, 2)
        self.assertIn("設定有問題", out)
        self.assertFalse(os.path.exists(self.out))


def fake_docker(tmp, inspect):
    """PATH 裡的假 docker：ps -q 與 inspect 回傳給定的容器。"""
    bindir = os.path.join(tmp, "bin")
    os.makedirs(bindir, exist_ok=True)
    data = os.path.join(tmp, "inspect.json")
    with open(data, "w") as f:
        json.dump(inspect, f)
    with open(os.path.join(bindir, "docker"), "w") as f:
        f.write("#!/bin/sh\n"
                f'case "$1" in ps) python3 -c "import json;[print(c[\'Id\']) for c in json.load(open(\'{data}\'))]" ;;\n'
                f'  inspect) cat "{data}" ;; *) exit 0 ;; esac\n')
    os.chmod(os.path.join(bindir, "docker"), 0o755)
    return bindir


def container(cid, name, image, project, service, env, ports=None, workdir=None):
    lab = {"com.docker.compose.project": project, "com.docker.compose.service": service}
    if workdir:
        lab["com.docker.compose.project.working_dir"] = workdir
    return {"Id": cid, "Name": "/" + name, "Config": {"Image": image, "Env": [f"{k}={v}" for k, v in env.items()],
                                                       "Labels": lab},
            "NetworkSettings": {"Ports": {cp: [{"HostIp": "0.0.0.0", "HostPort": str(hp)}] for cp, hp in (ports or {}).items()}}}


class SetupTest(CompareTest):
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


class SpaceTest(CompareTest):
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


if __name__ == "__main__":
    unittest.main(verbosity=1)
