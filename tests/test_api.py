"""Tests for archive_api — real HTTP server on a free port, temp folders and isolated stores."""
import http.client
import json
import os
import threading
import time
from datetime import date

import pytest

from archive_api import ArchiveApp, make_server
from core.history import BackupHistoryManager
from core.mirrors import MirrorStore
from core.sync import ARCHIVE_DIR

from tests.test_sync import make


@pytest.fixture
def api(tmp_path):
    app = ArchiveApp(MirrorStore(tmp_path / "cfg" / "mirrors.json"), BackupHistoryManager(tmp_path / "cfg" / "history.json"))
    server = make_server(0, app)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]

    def call(method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        data = None if body is None else json.dumps(body)
        conn.request(method, path, data, {"Content-Type": "application/json", **(headers or {})})
        res = conn.getresponse()
        raw = res.read()
        conn.close()
        return res.status, (json.loads(raw) if raw else None)

    yield call
    server.shutdown()


def wait_job(call, job_id):
    for _ in range(100):
        _, job = call("GET", f"/jobs/{job_id}")
        if job["state"] != "running":
            return job
        time.sleep(0.05)
    raise AssertionError("job did not finish")


def add_mirror(call, tmp_path, name="docs"):
    src, dst = tmp_path / "src", tmp_path / "dst"
    status, _ = call("POST", "/mirrors", {"name": name, "source": str(src), "dest": str(dst)})
    assert status == 201
    return src, dst


def test_health_and_local_guard(api):
    assert api("GET", "/health") == (200, {"ok": True})
    assert api("GET", "/health", headers={"Host": "evil.com"})[0] == 403
    assert api("GET", "/health", headers={"Origin": "http://evil.com"})[0] == 403
    assert api("GET", "/nope")[0] == 404


def test_mirror_validation(api, tmp_path):
    status, body = api("POST", "/mirrors", {"name": "x", "source": str(tmp_path), "dest": str(tmp_path / "inside")})
    assert status == 400 and "misma carpeta" in body["error"]
    add_mirror(api, tmp_path)
    assert [m["name"] for m in api("GET", "/mirrors")[1]["mirrors"]] == ["docs"]
    assert api("DELETE", "/mirrors/docs")[0] == 204
    assert api("GET", "/mirrors")[1]["mirrors"] == []


def test_analyze_run_archives_instead_of_deleting(api, tmp_path):
    src, dst = add_mirror(api, tmp_path)
    make(src, "keep.txt", b"keep")
    make(src, "new.txt", b"new")
    make(dst, "keep.txt", b"keep")
    for i in range(5):  # enough unchanged files so the archive stays under the 30 % warning
        make(src, f"same{i}.txt", b"s" * (i + 5))
        make(dst, f"same{i}.txt", b"s" * (i + 5))
    make(dst, "gone.txt", b"older!")  # removed from the source: must end in _archivo, not disappear
    _, plan = api("POST", "/mirrors/docs/analyze")
    assert plan["counts"]["new"] == 1 and plan["counts"]["archived"] == 1
    assert [f["rel"] for f in plan["archive"]] == ["gone.txt"]

    status, job = api("POST", f"/plans/{plan['plan_id']}/run", {})
    assert status == 202
    done = wait_job(api, job["id"])
    assert done["state"] == "done" and done["result"]["copied"] == 1 and done["result"]["archived"] == 1
    assert (dst / "new.txt").read_bytes() == b"new"
    assert not (dst / "gone.txt").exists()
    assert (dst / ARCHIVE_DIR / date.today().isoformat() / "gone.txt").read_bytes() == b"older!"
    assert api("GET", "/history")[1]["events"][0]["mirror"] == "docs"


def test_plan_runs_only_once_and_must_be_analyzed(api, tmp_path):
    src, _ = add_mirror(api, tmp_path)
    make(src, "a.txt")
    assert api("POST", "/plans/unknown/run", {})[0] == 404
    _, plan = api("POST", "/mirrors/docs/analyze")
    _, job = api("POST", f"/plans/{plan['plan_id']}/run", {})
    wait_job(api, job["id"])
    assert api("POST", f"/plans/{plan['plan_id']}/run", {})[0] == 404


def test_new_analysis_replaces_previous_plan(api, tmp_path):
    src, _ = add_mirror(api, tmp_path)
    make(src, "a.txt")
    first = api("POST", "/mirrors/docs/analyze")[1]["plan_id"]
    second = api("POST", "/mirrors/docs/analyze")[1]["plan_id"]
    assert first != second and api("POST", f"/plans/{first}/run", {})[0] == 404


def test_empty_source_is_rejected(api, tmp_path):
    src, _ = add_mirror(api, tmp_path)
    os.makedirs(src)
    status, body = api("POST", "/mirrors/docs/analyze")
    assert status == 409 and "vacío" in body["error"]


def test_risky_plan_needs_confirmation(api, tmp_path):
    src, dst = add_mirror(api, tmp_path)
    make(src, "one.txt", b"1")
    for i in range(5):
        make(dst, f"old{i}.txt", b"x" * (i + 2))  # 5 orphans vs 1 source file: more than 30 % goes to _archivo
    _, plan = api("POST", "/mirrors/docs/analyze")
    status, body = api("POST", f"/plans/{plan['plan_id']}/run", {})
    assert status == 409 and body["risky"] is True
    assert all((dst / f"old{i}.txt").exists() for i in range(5))
    status, job = api("POST", f"/plans/{plan['plan_id']}/run", {"confirm_risky": True})
    assert status == 202 and wait_job(api, job["id"])["state"] == "done"


def test_duplicates_scan_and_archive_keeps_one_copy(api, tmp_path):
    folder = tmp_path / "dups"
    a, b = make(folder, "x/same.bin", b"data"), make(folder, "y/same.bin", b"data")
    make(folder, "z/other.bin", b"zzz")
    assert api("POST", "/duplicates/archive", {"folder": str(folder), "paths": [b]})[0] == 409  # not scanned yet
    _, job = api("POST", "/duplicates/scan", {"folder": str(folder)})
    result = wait_job(api, job["id"])["result"]
    assert len(result["groups"]) == 1 and result["recoverable"] == 4
    assert api("POST", "/duplicates/archive", {"folder": str(folder), "paths": [a, b]})[0] == 400  # would leave none
    assert api("POST", "/duplicates/archive", {"folder": str(folder), "paths": [str(folder / "z" / "other.bin")]})[0] == 400
    status, body = api("POST", "/duplicates/archive", {"folder": str(folder), "paths": [b]})
    assert status == 200 and not body["errors"]
    assert os.path.exists(a) and not os.path.exists(b)
    assert os.path.exists(body["archived"][0])  # moved to _archivo, not deleted
    assert api("POST", "/duplicates/scan", {"folder": str(tmp_path / "missing")})[0] == 400
