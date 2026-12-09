"""Local HTTP API for Arch-Ive (stdlib only), used by the LioraPan panel.

Same engine as the tkinter app: core.sync / core.executor / core.duplicates. Nothing is ever deleted;
what leaves a folder goes to <folder>/_archivo/<date>/. Listens on 127.0.0.1 only.

A plan can only be run after it was analyzed in this same process (plan_id), so what runs is always
what the user reviewed. Plans and jobs live in memory and are lost on restart.
Run: python archive_api.py   (port ARCHIVE_API_PORT, default 4319)
"""
from __future__ import annotations

import json
import os
import re
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlsplit

from core.duplicates import archive_copy, find_duplicates
from core.executor import check_space, execute
from core.history import BackupHistoryManager
from core.mirrors import MirrorStore, new_mirror, warnings
from core.sync import ARCHIVE_DIR, SyncError, analyze

PORT = int(os.environ.get("ARCHIVE_API_PORT", 4319))
LOCAL_HOST = re.compile(r"^(localhost|127\.0\.0\.1)(:\d+)?$")
LOCAL_ORIGIN = re.compile(r"^https?://(localhost|127\.0\.0\.1)(:\d+)?$")
ARCHIVE_WARN_RATIO = 0.30  # same threshold as the tkinter app: more than 30 % of the destination to _archivo/
MAX_BODY = 1_000_000
MAX_LISTED = 300           # files listed per plan section; counts always cover everything


class ApiError(Exception):
    def __init__(self, status: int, message: str, **extra):
        super().__init__(message)
        self.status, self.extra = status, extra


def _info(f) -> dict:
    return {"rel": f.rel, "size": f.size}


class ArchiveApp:
    """State and operations. Kept apart from HTTP so it is easy to test."""

    def __init__(self, store: MirrorStore | None = None, history: BackupHistoryManager | None = None):
        self.store = store or MirrorStore()
        self.history = history or BackupHistoryManager()
        self.lock = threading.RLock()  # run_plan holds it while creating its job
        self.plans: dict[str, dict] = {}   # plan_id -> {plan, mirror}
        self.jobs: dict[str, dict] = {}
        self.scans: dict[str, list] = {}   # normalized folder -> duplicate groups of the last scan

    # -- mirrors
    def mirror(self, name: str) -> dict:
        m = self.store.get(name)
        if not m:
            raise ApiError(404, f"No existe el espejo «{name}».")
        return m

    def save_mirror(self, body: dict, old_name: str | None = None) -> dict:
        existing = self.store.get(old_name) if old_name else None
        base = dict(existing) if existing else new_mirror(body.get("name", ""), body.get("source", ""), body.get("dest", ""))
        for key in ("name", "source", "dest", "mode", "pinned", "exclude"):
            if key in body:
                base[key] = body[key].strip() if isinstance(body[key], str) else body[key]
        try:
            self.store.upsert(base, old_name)
        except ValueError as exc:
            raise ApiError(400, str(exc))
        others = [o for o in self.store.mirrors if o["name"] != base["name"]]
        return {"mirror": base, "warnings": warnings(base, others)}

    # -- plans
    def analyze(self, name: str) -> dict:
        m = self.mirror(name)
        try:
            plan = analyze(m)
        except SyncError as exc:
            raise ApiError(409, str(exc))
        except OSError as exc:
            raise ApiError(409, f"Error leyendo carpetas: {exc}")
        plan_id = uuid.uuid4().hex[:12]
        with self.lock:
            for old in [k for k, v in self.plans.items() if v["mirror"]["name"] == m["name"]]:
                del self.plans[old]  # a new analysis replaces the previous one
            self.plans[plan_id] = {"plan": plan, "mirror": dict(m)}
        self.store.record(m["name"], summary=plan.counts())
        review = [{"kind": kind, "source": _info(s), "dest": _info(d)} for kind, s, d in plan.review_items()]
        return {
            "plan_id": plan_id, "mirror": m["name"], "counts": plan.counts(), "empty": plan.is_empty,
            "review": review[:MAX_LISTED],
            "new": [_info(f) for f in plan.new[:MAX_LISTED]],
            "archive": [_info(f) for f in plan.deleted[:MAX_LISTED]],
            "scan_errors": plan.scan_errors,
        }

    def run_plan(self, plan_id: str, confirm_risky: bool) -> dict:
        with self.lock:
            entry = self.plans.get(plan_id)
            if not entry:
                raise ApiError(404, "Plan no encontrado. Analizá el espejo de nuevo.")
            m, plan = entry["mirror"], entry["plan"]
            if any(j["state"] == "running" and j.get("mirror") == m["name"] for j in self.jobs.values()):
                raise ApiError(409, f"«{m['name']}» ya se está sincronizando.")
            c = plan.counts()
            dest_total = c["unchanged"] + c["modified"] + c["moved"] + len(plan.deleted) + c["kept"]
            if dest_total and (len(plan.deleted) + c["modified"]) / dest_total > ARCHIVE_WARN_RATIO and not confirm_risky:
                raise ApiError(409, "Más del 30 % del destino se movería a _archivo/. Puede ser un origen equivocado o desconectado.", risky=True)
            if not check_space(plan, m["dest"]):
                raise ApiError(409, "El destino no tiene espacio suficiente.")
            del self.plans[plan_id]  # a plan runs once
            job = self._new_job("sync", mirror=m["name"])
        stop = threading.Event()
        job["cancel"] = stop

        def work():
            def progress(done, total, rel):
                job.update(done=done, total=total, text=rel)
            try:
                res = execute(plan, m["source"], m["dest"], on_progress=progress, cancel=stop)
            except OSError as exc:
                job.update(state="error", error=str(exc))
                return
            self.store.record(m["name"], summary={}, ran=not res.cancelled)
            self.history.append_event({
                "mirror": m["name"], "mode": m["mode"], "copied": res.copied, "moved": res.moved,
                "archived": res.archived, "errors": len(res.errors), "bytes_copied": res.bytes_copied,
                "duration_s": res.duration_s, "cancelled": res.cancelled,
            })
            job.update(state="cancelled" if res.cancelled else "done", result={
                "copied": res.copied, "moved": res.moved, "archived": res.archived, "bytes_copied": res.bytes_copied,
                "duration_s": res.duration_s, "errors": res.errors[:50], "error_count": len(res.errors),
            })

        threading.Thread(target=work, daemon=True).start()
        return self.public(job)

    # -- duplicates
    def scan_duplicates(self, folder: str) -> dict:
        if not isinstance(folder, str) or not os.path.isdir(folder):
            raise ApiError(400, "La carpeta no existe.")
        job = self._new_job("duplicates")
        stop = threading.Event()
        job["cancel"] = stop

        def work():
            try:
                groups = find_duplicates(folder, stop, lambda msg: job.update(text=msg))
            except OSError as exc:
                job.update(state="error", error=str(exc))
                return
            if groups is None:
                job.update(state="cancelled")
                return
            self.scans[os.path.normcase(os.path.abspath(folder))] = groups
            job.update(state="done", result={"groups": groups, "recoverable": sum(g["size"] * (len(g["paths"]) - 1) for g in groups)})

        threading.Thread(target=work, daemon=True).start()
        return self.public(job)

    def archive_duplicates(self, folder: str, paths: list) -> dict:
        groups = self.scans.get(os.path.normcase(os.path.abspath(folder or "")))
        if groups is None:
            raise ApiError(409, "Buscá duplicados en esa carpeta antes de archivar.")
        if not isinstance(paths, list) or not paths:
            raise ApiError(400, "No hay copias para archivar.")
        wanted = {os.path.normcase(os.path.abspath(p)) for p in paths}
        known = {os.path.normcase(os.path.abspath(p)) for g in groups for p in g["paths"]}
        if not wanted <= known:
            raise ApiError(400, "Hay archivos que no salieron de la última búsqueda.")
        for g in groups:  # always keep at least one copy of each group
            if {os.path.normcase(os.path.abspath(p)) for p in g["paths"]} <= wanted:
                raise ApiError(400, f"No se puede archivar todas las copias de «{g['filename']}»: dejá al menos una.")
        archived, errors, moved = [], [], set()
        for p in paths:
            try:
                archived.append(archive_copy(os.path.abspath(p), os.path.abspath(folder)))
                moved.add(os.path.normcase(os.path.abspath(p)))
            except OSError as exc:
                errors.append(f"{p}: {exc}")
        self.scans[os.path.normcase(os.path.abspath(folder))] = [
            {**g, "paths": [p for p in g["paths"] if os.path.normcase(os.path.abspath(p)) not in moved]} for g in groups]
        return {"archived": archived, "errors": errors}

    # -- jobs
    def _new_job(self, kind: str, **extra) -> dict:
        job = {"id": uuid.uuid4().hex[:12], "kind": kind, "state": "running", "done": 0, "total": 0, "text": "", **extra}
        with self.lock:
            self.jobs[job["id"]] = job
            for old in list(self.jobs)[:-50]:
                if self.jobs[old]["state"] != "running":
                    del self.jobs[old]
        return job

    @staticmethod
    def public(job: dict) -> dict:
        return {k: v for k, v in job.items() if k != "cancel"}

    def job(self, job_id: str) -> dict:
        job = self.jobs.get(job_id)
        if not job:
            raise ApiError(404, "Trabajo no encontrado.")
        return job

    def history_view(self) -> dict:
        events = list(reversed(self.history.get_events()))[:200]
        return {"events": events, "summary": self.history.get_summary()}


def make_handler(app: ArchiveApp):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):  # quiet
            pass

        def _send(self, status: int, body=None):
            data = b"" if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _body(self) -> dict:
            length = int(self.headers.get("Content-Length") or 0)
            if length > MAX_BODY:
                raise ApiError(413, "Pedido demasiado grande.")
            if not length:
                return {}
            try:
                data = json.loads(self.rfile.read(length))
            except ValueError:
                raise ApiError(400, "JSON inválido.")
            if not isinstance(data, dict):
                raise ApiError(400, "Se esperaba un objeto JSON.")
            return data

        def _dispatch(self, method: str):
            try:
                host, origin = self.headers.get("Host", ""), self.headers.get("Origin")
                if not LOCAL_HOST.match(host) or (origin and not LOCAL_ORIGIN.match(origin)):
                    raise ApiError(403, "Origen no permitido")
                parts = [unquote(p) for p in urlsplit(self.path).path.strip("/").split("/")]
                status, body = self._route(method, parts)
                self._send(status, body)
            except ApiError as exc:
                self._send(exc.status, {"error": str(exc), **exc.extra})
            except Exception as exc:  # never kill the server on a bad request
                self._send(500, {"error": f"Error interno: {exc}"})

        def _route(self, method: str, p: list[str]):
            if method == "GET" and p == ["health"]:
                return 200, {"ok": True}
            if p[0] == "mirrors":
                if method == "GET" and len(p) == 1:
                    return 200, {"mirrors": app.store.ordered()}
                if method == "POST" and len(p) == 1:
                    return 201, app.save_mirror(self._body())
                if len(p) == 2 and method == "PUT":
                    app.mirror(p[1])
                    return 200, app.save_mirror(self._body(), p[1])
                if len(p) == 2 and method == "DELETE":
                    app.mirror(p[1])
                    app.store.delete(p[1])  # only the configuration: no file is touched
                    return 204, None
                if len(p) == 3 and p[2] == "analyze" and method == "POST":
                    return 200, app.analyze(p[1])
            if p[0] == "plans" and len(p) == 3 and p[2] == "run" and method == "POST":
                return 202, app.run_plan(p[1], bool(self._body().get("confirm_risky")))
            if p[0] == "duplicates" and method == "POST" and len(p) == 2:
                body = self._body()
                if p[1] == "scan":
                    return 202, app.scan_duplicates(body.get("folder"))
                if p[1] == "archive":
                    return 200, app.archive_duplicates(body.get("folder"), body.get("paths"))
            if p[0] == "jobs" and len(p) >= 2:
                if method == "GET" and len(p) == 2:
                    return 200, app.public(app.job(p[1]))
                if method == "POST" and len(p) == 3 and p[2] == "cancel":
                    job = app.job(p[1])
                    if "cancel" in job:
                        job["cancel"].set()
                    return 200, app.public(job)
            if p[0] == "history" and method == "GET":
                return 200, app.history_view()
            raise ApiError(404, "Ruta no encontrada.")

        def do_GET(self): self._dispatch("GET")
        def do_POST(self): self._dispatch("POST")
        def do_PUT(self): self._dispatch("PUT")
        def do_DELETE(self): self._dispatch("DELETE")

    return Handler


def make_server(port: int = PORT, app: ArchiveApp | None = None) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer(("127.0.0.1", port), make_handler(app or ArchiveApp()))
    server.daemon_threads = True
    return server


if __name__ == "__main__":
    srv = make_server()
    print(f"Arch-Ive API en http://127.0.0.1:{srv.server_address[1]}  ({ARCHIVE_DIR}/ nunca se borra)")
    srv.serve_forever()
