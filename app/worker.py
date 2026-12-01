"""Persistent batch worker. Jobs live in the SQLite projects table, so they survive restarts."""
import hashlib, json, os, random, re, shutil, threading, time, traceback, uuid
from pathlib import Path
from . import core, plan, render, scan
from .core import StudioError, Cancelled

MAX_THREADS = 4
_preview_lock = threading.Lock()
_preview_ctl = [None]  # control handle of the running preview (so Stop everything can cancel it)


def row_of(path):
    r = core.db("SELECT * FROM projects WHERE path=?", (path,))
    return r[0] if r else None


def overrides_of(path):
    r = row_of(path)
    return json.loads(r["overrides"]) if r else {}


def tmp_dir(path):
    return core.DATA / "tmp" / hashlib.sha1(path.encode()).hexdigest()[:12]


def log_file(name):
    return core.DATA / "logs" / (re.sub(r"[^\w.-]", "_", name) + ".ffmpeg.log")


def out_path(pr, S):
    suffix = re.sub(r"[^\w.\-]", "_", S.output.suffix)
    return Path(pr["path"]) / f"{pr['name']}{suffix}.mp4"


def _check_disk(paths, seconds):
    need = 300 * 2**20 + int(seconds * 2 * 2**20)
    for p in paths:
        try:
            free = shutil.disk_usage(p).free
        except OSError:
            continue
        if free < need:
            raise StudioError("disk_space", f"Only {free // 2**20} MB free on the drive of {p}; about {need // 2**20} MB needed")


class Ctl:
    """Thread-safe per-job control; cancellation is remembered before FFmpeg starts."""
    def __init__(self):
        self.proc, self.flag = None, None
        self.lock = threading.Lock()
        self._terminating = set()

    def _stop_process(self, proc):
        if proc is None:
            return
        with self.lock:
            if proc.poll() is not None or proc in self._terminating:
                return
            self._terminating.add(proc)
        try:
            proc.terminate()
        except OSError:
            with self.lock:
                self._terminating.discard(proc)
            return

        def force_kill_if_needed():
            try:
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline:
                    if proc.poll() is not None:
                        return
                    time.sleep(0.2)
                if proc.poll() is None:
                    try:
                        proc.kill()
                    except OSError:
                        pass
            finally:
                with self.lock:
                    self._terminating.discard(proc)

        threading.Thread(
            target=force_kill_if_needed,
            name="ffmpeg-stop-escalation",
            daemon=True,
        ).start()

    def reg(self, p):
        with self.lock:
            self.proc = p
            cancelled = self.flag is not None
        if cancelled:
            self._stop_process(p)

    def cancelled(self):
        with self.lock:
            return self.flag

    def check(self):
        reason = self.cancelled()
        if reason:
            raise Cancelled(reason)

    def cancel(self, reason):
        with self.lock:
            # Preserve an explicit user stop/skip if application shutdown follows.
            if self.flag is None:
                self.flag = reason
            proc = self.proc
        self._stop_process(proc)


class Manager:
    """Single-dispatcher job queue.

    One scheduler owns all queue claims. Rendering happens in at most four
    independent job threads, limited by the current Batch Processing setting.
    No render thread is responsible for starting the next job.
    """
    def __init__(self):
        self.lock = threading.RLock()
        self.changed = threading.Condition(self.lock)
        self.ctls = {}
        self.deferred = {}
        self.startup_retries = {}
        # Set by the server when it can perform a safe restart between queued jobs.
        self.restart_callback = None
        self.restarting = False
        self.paused = bool(core.kv_get("paused", False))
        self.resetting = False
        self.stopping = False
        self.stop_evt = threading.Event()
        self.dispatcher = None
        self.job_threads = set()

    def start(self):
        with self.changed:
            if self.dispatcher and self.dispatcher.is_alive():
                return
            self.stop_evt.clear()
            self.restarting = False
            self.dispatcher = threading.Thread(
                target=self._dispatch_loop, name="studio-dispatcher", daemon=True
            )
            self.dispatcher.start()
            self.changed.notify_all()

    def shutdown(self):
        with self.changed:
            self.stop_evt.set()
            for ctl in list(self.ctls.values()):
                ctl.cancel("shutdown")
            self.changed.notify_all()

    def _dispatch_loop(self):
        """The only code allowed to claim pending projects."""
        while not self.stop_evt.is_set():
            launched = 0
            with self.changed:
                if self.paused or self.resetting or self.stopping or self.restarting:
                    self.changed.wait(timeout=0.25)
                    continue

                try:
                    configured_limit = max(1, min(MAX_THREADS, int(core.load_settings()["batch"]["workers"])))
                    # Automatic process restart is deliberately one-project-at-a-time:
                    # restarting while another render is active would interrupt it.
                    limit = 1 if self.restart_callback is not None else configured_limit
                    slots = max(0, limit - len(self.ctls))
                    if slots:
                        pending = core.db(
                            "SELECT path FROM projects WHERE status='pending' "
                            "ORDER BY queued_at, name LIMIT ?", (slots,)
                        )
                        for row in pending:
                            path = row["path"]
                            # Recheck the state in the UPDATE. The manager lock
                            # serializes queue operations; the predicate protects
                            # against external database changes as well.
                            now = time.time()
                            core.db(
                                "UPDATE projects SET status='processing', progress=0, "
                                "message='Starting', category='', started_at=?, "
                                "finished_at=NULL, elapsed=NULL, updated=? "
                                "WHERE path=? AND status='pending'",
                                (now, now, path),
                            )
                            claimed = core.db(
                                "SELECT status FROM projects WHERE path=?", (path,)
                            )
                            if not claimed or claimed[0]["status"] != "processing":
                                continue
                            ctl = Ctl()
                            self.ctls[path] = ctl
                            core.log("info", Path(path).name, "queue",
                                     f"Claimed from queue; active jobs {len(self.ctls)}/{limit}")
                            thread = threading.Thread(
                                target=self._execute, args=(path, ctl),
                                name=f"render-{Path(path).name[:40]}", daemon=True
                            )
                            self.job_threads.add(thread)
                            try:
                                thread.start()
                            except BaseException as exc:
                                # Undo the claim if Windows cannot create the thread;
                                # otherwise this project would remain processing forever.
                                self.job_threads.discard(thread)
                                self.ctls.pop(path, None)
                                now = time.time()
                                try:
                                    core.db(
                                        "UPDATE projects SET status='pending', progress=0, "
                                        "message='Worker could not start; waiting for retry', "
                                        "started_at=NULL, finished_at=NULL, elapsed=NULL, "
                                        "updated=? WHERE path=? AND status='processing'",
                                        (now, path),
                                    )
                                    core.log(
                                        "error", Path(path).name, "worker_failure",
                                        f"Could not start worker thread: {type(exc).__name__}: {exc}",
                                        traceback.format_exc(),
                                    )
                                except BaseException:
                                    pass
                                continue
                            launched += 1
                except BaseException as exc:
                    # Catch even unusual Windows/threading exceptions so the
                    # dispatcher loop does not silently terminate.
                    try:
                        core.log("error", "", "worker_failure",
                                 f"Queue dispatcher error: {type(exc).__name__}: {exc}",
                                 traceback.format_exc())
                    except BaseException:
                        pass

                if not launched:
                    self.changed.wait(timeout=0.25)

    def _execute(self, path, ctl):
        name = Path(path).name
        try:
            core.log("info", name, "worker", "Worker thread entered")
            self._run_job(path, ctl)
        except BaseException as exc:
            # A failure in bookkeeping must never strand the queue slot.
            try:
                now = time.time()
                reason = ctl.cancelled()
                if isinstance(exc, render.RenderStartupTimeout) and reason not in ("stop", "shutdown", "skip"):
                    with self.changed:
                        if self.resetting or self.stopping or self.stop_evt.is_set():
                            retry_allowed = False
                            attempts = self.startup_retries.get(path, 0)
                        else:
                            attempts = self.startup_retries.get(path, 0) + 1
                            self.startup_retries[path] = attempts
                            retry_allowed = attempts <= 2
                        if retry_allowed:
                            core.db("UPDATE projects SET status='pending', category='render_startup_timeout_retry', "
                                    "message=?, progress=0, queued_at=?, started_at=NULL, finished_at=NULL, "
                                    "elapsed=NULL, updated=? WHERE path=? AND status='processing'",
                                    (f"FFmpeg output did not appear within 15 seconds; automatic retry {attempts}/2 queued", now, now, path))
                            core.log("warn", Path(path).name, "render_startup_timeout",
                                     f"Requeued this project only (automatic retry {attempts}/2)")
                        else:
                            self.startup_retries.pop(path, None)
                            core.db("UPDATE projects SET status='failed', category='render_startup_timeout', "
                                    "message=?, progress=0, finished_at=?, elapsed=CASE WHEN started_at "
                                    "IS NOT NULL THEN ?-started_at END, updated=? WHERE path=? AND status='processing'",
                                    (f"FFmpeg did not create the render output within 15 seconds after three attempts: {exc}", now, now, now, path))
                            core.log("error", Path(path).name, "render_startup_timeout",
                                     f"Project failed after three startup attempts: {exc}")
                elif reason in ("stop", "shutdown", "skip"):
                    self.startup_retries.pop(path, None)
                    status = "skipped" if reason == "skip" else ("pending" if reason == "shutdown" else "ready")
                    message = "Skipped by user" if reason == "skip" else ("Cancelled" if reason == "stop" else "")
                    core.db("UPDATE projects SET status=?, message=?, progress=0, queued_at=NULL, "
                            "started_at=NULL, finished_at=NULL, elapsed=NULL, updated=? "
                            "WHERE path=? AND status='processing'", (status, message, now, path))
                else:
                    self.startup_retries.pop(path, None)
                    core.db("UPDATE projects SET status='failed', category='worker_failure', message=?, "
                            "progress=0, finished_at=?, elapsed=CASE WHEN started_at IS NOT NULL "
                            "THEN ?-started_at END, updated=? WHERE path=? AND status='processing'",
                            (f"Worker stopped unexpectedly: {type(exc).__name__}: {exc}", now, now, now, path))
                    core.log("error", Path(path).name, "worker_failure",
                             f"Job wrapper recovered from {type(exc).__name__}: {exc}", traceback.format_exc())
            except Exception:
                pass
        finally:
            restart_after_cleanup = False
            try:
                shutil.rmtree(tmp_dir(path), ignore_errors=True)
            except Exception:
                pass

            with self.changed:
                self.ctls.pop(path, None)
                self.job_threads.discard(threading.current_thread())
                try:
                    core.log("info", name, "worker",
                             f"Worker released queue slot; {len(self.ctls)} job(s) remain active")
                except Exception:
                    pass

                # A user may queue the same project while its previous attempt
                # is still unwinding. Start that new attempt only after cleanup.
                deferred_force = self.deferred.pop(path, None)
                if deferred_force is not None and not self.resetting:
                    now = time.time()
                    core.db(
                        "UPDATE projects SET status='pending', queued_at=?, started_at=NULL, "
                        "finished_at=NULL, elapsed=NULL, force=?, message='', category='', "
                        "progress=0, updated=? WHERE path=? AND status IN "
                        "('ready','completed','failed','skipped')",
                        (now, int(deferred_force), now, path),
                    )

                if self.stopping and not self.ctls:
                    self.stopping = False

                try:
                    self._batch_end_if_idle()
                except Exception as exc:
                    try:
                        core.log("error", Path(path).name, "worker_failure",
                                 f"Could not finalize batch timing: {exc}")
                    except Exception:
                        pass

                # Restart only at a clean boundary: no active workers remain,
                # but this batch still has pending projects to process.
                if (not self.ctls and not self.resetting and not self.stopping
                        and not self.stop_evt.is_set() and self.restart_callback):
                    pending = core.db(
                        "SELECT COUNT(*) n FROM projects WHERE status='pending'"
                    )[0]["n"]
                    if pending:
                        self.restarting = True
                        restart_after_cleanup = True
                self.changed.notify_all()

            if restart_after_cleanup:
                try:
                    core.log("info", "", "batch_restart",
                             "Restarting application between projects to resume the remaining queue")
                    callback = self.restart_callback
                    if callback:
                        callback()
                except Exception as exc:
                    with self.changed:
                        self.restarting = False
                        self.changed.notify_all()
                    core.log("error", name, "batch_restart",
                             f"Could not request safe application restart: {exc}")

    def enqueue(self, paths=None, force=False):
        with self.changed:
            if self.resetting:
                return 0
            now = time.time()
            active_before = core.db(
                "SELECT COUNT(*) n FROM projects WHERE status IN ('pending','processing')"
            )[0]["n"]
            idle = active_before == 0 and not self.ctls
            wanted = set(paths) if paths is not None else None
            rows = sorted(
                core.db("SELECT path,status FROM projects"),
                key=lambda row: scan.nat_key(Path(row["path"]).name),
            )
            queued = 0
            for row in rows:
                path, status = row["path"], row["status"]
                if wanted is not None and path not in wanted:
                    continue
                allowed = {"ready"} if wanted is None else {"ready", "failed", "skipped"}
                if force:
                    allowed.add("completed")

                if path in self.ctls:
                    previous = self.deferred.get(path)
                    self.deferred[path] = bool(force or previous)
                    if previous is None:
                        queued += 1
                    continue
                if status not in allowed:
                    continue

                queued += 1
                core.db(
                    "UPDATE projects SET status='pending', queued_at=?, started_at=NULL, "
                    "finished_at=NULL, elapsed=NULL, force=?, message='', category='', "
                    "progress=0, updated=? WHERE path=? AND status=?",
                    (now + queued * 0.0001, int(force), now, path, status),
                )

            if queued:
                if idle or self.stopping:
                    core.kv_set("batch_start", now)
                core.kv_set("batch_end", None)
                self.changed.notify_all()
            return queued

    def retry_failed(self):
        paths = [row["path"] for row in core.db(
            "SELECT path FROM projects WHERE status='failed'"
        )]
        return self.enqueue(paths, force=True)

    def pause(self):
        with self.changed:
            self.paused = True
            core.kv_set("paused", True)
            self.changed.notify_all()

    def resume(self):
        with self.changed:
            if not self.resetting:
                self.paused = False
                core.kv_set("paused", False)
                self.changed.notify_all()

    def stop(self):
        """Empty the waiting queue and request cancellation of every active job."""
        with self.changed:
            now = time.time()
            self.paused = False
            core.kv_set("paused", False)
            core.kv_set("batch_end", now)
            core.db(
                "UPDATE projects SET status='ready', message='Queue stopped', progress=0, "
                "queued_at=NULL, started_at=NULL, finished_at=NULL, elapsed=NULL, updated=? "
                "WHERE status='pending'", (now,)
            )
            self.stopping = bool(self.ctls)
            self.deferred.clear()
            for ctl in list(self.ctls.values()):
                ctl.cancel("stop")
            if not self.ctls:
                self.stopping = False
            self.changed.notify_all()
        return True

    def stop_all(self):
        self.stop()
        with self.changed:
            ctl = _preview_ctl[0]
            if ctl:
                ctl.cancel("stop")
            self.changed.notify_all()
        return True

    def _wait_for_idle(self, include_preview=False, timeout=180, threads=()):
        deadline = time.monotonic() + timeout
        with self.changed:
            while self.ctls or (include_preview and _preview_ctl[0] is not None):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise StudioError(
                        "render_failure",
                        "Background work did not stop in time. No project data or files were reset; wait and try again."
                    )
                self.changed.wait(timeout=min(0.25, remaining))

        # Join workers captured when reset began. They remove themselves from
        # job_threads only after their final database writes.
        for thread in threads:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise StudioError("render_failure", "A background worker did not exit in time. No project data or files were reset; wait and try again.")
            thread.join(timeout=remaining)
            if thread.is_alive():
                raise StudioError("render_failure", "A background worker did not exit in time. No project data or files were reset; wait and try again.")

    def reset_all(self, delete_videos=False):
        with self.changed:
            if self.resetting:
                raise StudioError("render_failure", "A reset is already in progress.")
            was_paused = self.paused
            was_stopping = self.stopping
            self.resetting = True
            self.deferred.clear()
            worker_threads = list(self.job_threads)
            for ctl in list(self.ctls.values()):
                ctl.cancel("stop")
            preview = _preview_ctl[0]
            if preview:
                preview.cancel("stop")
            self.changed.notify_all()

        reset_complete = False
        try:
            self._wait_for_idle(
                include_preview=True,
                timeout=120,
                threads=worker_threads,
            )
            with self.changed:
                removed = 0
                if delete_videos:
                    settings = core.load_settings()
                    extra = Path(settings["paths"]["extra_output"]).expanduser() if settings["paths"]["extra_output"] else None
                    suffix = re.sub(r"[^\w.\-]", "_", settings["output"]["suffix"])
                    rows = core.db("SELECT path,name,output FROM projects")
                    candidates = set()

                    # Use the output naming convention as well as the database
                    # pointer. Older completed records often have no output
                    # field, so relying on that field silently leaves videos.
                    project_dirs = {}
                    for row in rows:
                        project_dir = Path(row["path"]).expanduser()
                        project_name = row.get("name") or project_dir.name
                        project_dirs[project_dir] = project_name
                        for ending in {suffix, "_final"}:
                            candidates.add(project_dir / f"{project_name}{ending}.mp4")
                            if extra:
                                candidates.add(extra / f"{project_name}{ending}.mp4")
                        if row.get("output"):
                            recorded = Path(row["output"]).expanduser()
                            # Only delete a recorded output when it is in the
                            # project folder or the configured extra-output folder.
                            if recorded.parent == project_dir or (extra and recorded.parent == extra):
                                candidates.add(recorded)
                            if extra:
                                candidates.add(extra / recorded.name)

                    # Include project folders on disk even if a prior reset,
                    # database migration, or old scan left no project row.
                    parent = Path(settings["paths"]["parent"]).expanduser() if settings["paths"]["parent"] else None
                    prefix = settings["paths"]["prefix"]
                    if parent and parent.is_dir():
                        for project_dir in parent.iterdir():
                            if project_dir.is_dir() and project_dir.name.startswith(prefix):
                                for ending in {suffix, "_final"}:
                                    candidates.add(project_dir / f"{project_dir.name}{ending}.mp4")
                                    if extra:
                                        candidates.add(extra / f"{project_dir.name}{ending}.mp4")

                    failures = []
                    for candidate in sorted(candidates, key=lambda p: str(p).casefold()):
                        try:
                            if candidate.suffix.lower() == ".mp4" and candidate.is_file():
                                candidate.unlink()
                                removed += 1
                        except OSError as exc:
                            failures.append(f"{candidate}: {exc}")
                    if failures:
                        raise StudioError(
                            "render_failure",
                            f"Could not delete {len(failures)} generated video file(s). Close any player or editor using them and try Reset again.",
                            "\\n".join(failures[:20])
                        )

                # Back up the old DB, create a fresh schema, and restore presets.
                # settings.json is separate and remains unchanged.
                core.recreate_database()
                self.paused = False

                # Temporary/cache cleanup is best effort after the DB reset.
                for folder in ("tmp", "thumbs", "cache", "previews", "transcripts", "logs"):
                    target = core.DATA / folder
                    try:
                        for item in target.glob("*"):
                            try:
                                if item.is_dir():
                                    shutil.rmtree(item, ignore_errors=True)
                                else:
                                    item.unlink(missing_ok=True)
                            except OSError:
                                pass
                    except OSError:
                        pass
                reset_complete = True
                return removed
        finally:
            with self.changed:
                self.resetting = False
                self.paused = False if reset_complete else was_paused
                self.stopping = False if reset_complete else was_stopping
                self.deferred.clear()
                self.changed.notify_all()

    def cancel(self, path, reason="cancel"):
        with self.changed:
            if path in self.ctls:
                self.ctls[path].cancel(reason)
            elif reason == "skip":
                core.db(
                    "UPDATE projects SET status='skipped', message='Skipped by user', queued_at=NULL, "
                    "started_at=NULL, elapsed=NULL WHERE path=? AND status IN "
                    "('pending','ready','missing','failed')", (path,)
                )
            else:
                core.db(
                    "UPDATE projects SET status='ready', message='Cancelled', progress=0, "
                    "queued_at=NULL, started_at=NULL, elapsed=NULL WHERE path=? AND status='pending'",
                    (path,)
                )
            self.changed.notify_all()

    def _run_job(self, path, ctl):
        name = Path(path).name
        started = time.time()
        try:
            ctl.check()
            core.db(
                "UPDATE projects SET message='Analyzing audio and preparing timeline', progress=0.01 "
                "WHERE path=? AND status='processing'", (path,)
            )
            core.log("info", name, "job", "Job started")
            core.log("info", name, "prepare", "Preparing project and building timeline")
            output, music = process(path, ctl)
            ctl.check()
            finished = time.time()
            elapsed = finished - started
            core.db(
                "UPDATE projects SET status='completed', progress=1, output=?, music=?, message=?, "
                "category='', finished_at=?, elapsed=?, updated=? "
                "WHERE path=? AND status='processing'",
                (str(output), music["name"] if music else "", f"Rendered in {elapsed:.1f}s",
                 finished, elapsed, finished, path),
            )
            saved = core.db("SELECT status FROM projects WHERE path=?", (path,))
            if not saved or saved[0]["status"] != "completed":
                raise RuntimeError(
                    "Video rendering finished, but the project status was changed before completion "
                    f"could be saved (current status: {saved[0]['status'] if saved else 'missing'})."
                )
            core.log("info", name, "", f"Completed in {elapsed:.1f}s -> {output.name}")
            self.startup_retries.pop(path, None)
        except render.RenderStartupTimeout:
            raise
        except Cancelled as exc:
            self.startup_retries.pop(path, None)
            core.log("warn", name, "cancelled", f"Cancellation received: {exc.reason}")
            if exc.reason == "skip":
                status, message = "skipped", "Skipped by user"
            elif exc.reason == "exists":
                status, message = "skipped", "Output already exists - skipped"
            elif exc.reason == "shutdown":
                status, message = "pending", ""
            else:
                status, message = "ready", "Cancelled"
            now = time.time()
            core.db(
                "UPDATE projects SET status=?, message=?, progress=0, started_at=NULL, "
                "finished_at=NULL, elapsed=NULL, queued_at=NULL, updated=? WHERE path=? "
                "AND status='processing'",
                (status, message, now, path),
            )
            core.log("warn", name, "", f"Job {exc.reason}")
        except StudioError as exc:
            self.startup_retries.pop(path, None)
            self._fail(path, name, exc.category, exc.message, exc.detail)
        except Exception as exc:
            self.startup_retries.pop(path, None)
            self._fail(path, name, "unexpected",
                       f"{type(exc).__name__}: {exc}", traceback.format_exc())

    def _batch_end_if_idle(self):
        active = core.db(
            "SELECT COUNT(*) n FROM projects WHERE status IN ('pending','processing')"
        )[0]["n"]
        if active == 0 and core.kv_get("batch_end") is None:
            core.kv_set("batch_end", time.time())

    def _fail(self, path, name, category, message, detail=""):
        now = time.time()
        core.db(
            "UPDATE projects SET status='failed', category=?, message=?, progress=0, "
            "finished_at=?, elapsed=CASE WHEN started_at IS NOT NULL THEN ?-started_at END, "
            "updated=? WHERE path=? AND status='processing'",
            (category, message, now, now, now, path),
        )
        core.log("error", name, category, message, detail)

def process(path, ctl):
    """Render one project end-to-end. Returns (final output path, music dict)."""
    ctl.check()
    row = row_of(path)
    ov = json.loads(row["overrides"]) if row else {}
    S = core.effective(core.load_settings(), ov)
    name = Path(path).name
    core.log("info", name, "prepare", "Building timeline and analyzing voice/audio")
    P = plan.build_plan(path, S, ov, record_music=True, ctl=ctl)
    ctl.check()
    core.log("info", name, "prepare", f"Timeline ready: {len(P['segments'])} segments, {P['duration']:.1f}s")
    for w in P["warnings"]:
        core.log("warn", name, "", w)
    out = out_path(P["proj"], S)
    force = bool(row and row["force"])
    if out.exists() and not force:
        if S.output.skip_existing:
            raise Cancelled("exists")
        if not S.output.overwrite:
            raise StudioError("validation_failure", f"Output already exists: {out.name}",
                              "Enable 'Overwrite existing output' or 'Skip existing output' in Batch Processing.")
    total = P["duration"] + (S.ending.duration if S.ending.enabled else 0)
    core.db("UPDATE projects SET video_seconds=? WHERE path=?", (total, path))
    _check_disk([path, str(core.DATA / "tmp")], total)
    # unique paths per attempt: an orphaned FFmpeg from a crashed session can never collide with this run
    token = uuid.uuid4().hex[:8]
    shutil.rmtree(tmp_dir(path), ignore_errors=True)
    work = tmp_dir(path) / token
    for stale in out.parent.glob(out.name + ".*.part"):
        stale.unlink(missing_ok=True)
    lf = log_file(name)
    lf.write_text("", encoding="utf-8")
    core.log("info", name, "render", "Starting FFmpeg render")
    core.db("UPDATE projects SET music=?, music_start=?, message='Rendering' WHERE path=?",
            (P["music"]["name"] if P["music"] else "", P["music"]["start"] if P["music"] else 0, path))
    last = [0.0]

    def prog(f):
        if time.time() - last[0] > 1:
            last[0] = time.time()
            core.db("UPDATE projects SET progress=? WHERE path=?", (f, path))
    part = out.with_name(f"{out.name}.{token}.part")
    try:
        core.log("info", name, "render", "FFmpeg process launched")
        T = render.render(P, S, work, part, ctl, lf, on_progress=prog)
        ctl.check()
        core.log("info", name, "validate", "FFmpeg finished; validating output file")
        render.validate(part, T, S, want_audio=True)
        core.log("info", name, "validate", "Output validation passed")
        ctl.check()
        os.replace(part, out)  # only now does the final name appear
    finally:
        if part.exists():
            part.unlink(missing_ok=True)
    if S.paths.extra_output:
        try:
            Path(S.paths.extra_output).mkdir(parents=True, exist_ok=True)
            shutil.copy2(out, Path(S.paths.extra_output) / out.name)
        except OSError as e:
            core.log("warn", name, "", f"Could not copy to additional output folder: {e}")
    return out, P["music"]


# ---------------------------------------------------------------- previews (synchronous, one at a time)
def _begin_preview():
    with manager.lock:
        if manager.resetting:
            raise StudioError("render_failure", "Reset is in progress; wait before starting a preview.")
        ctl = Ctl()
        _preview_ctl[0] = ctl
        return ctl


def _end_preview():
    with manager.lock:
        _preview_ctl[0] = None


def make_preview(path, seconds=8.0):
    """Render the first seconds of a project with current settings. Returns path of the preview mp4."""
    with _preview_lock:
        ctl = _begin_preview()
        work = core.DATA / "tmp" / "preview"
        out = core.DATA / "previews" / "preview.mp4"
        part = out.with_name("preview.part")
        lf = core.DATA / "logs" / "preview.ffmpeg.log"
        try:
            ctl.check()
            ov = overrides_of(path)
            S = core.effective(core.load_settings(), ov)
            P = plan.build_plan(path, S, ov, ctl=ctl)
            ctl.check()
            seconds = min(seconds, P["duration"])
            P["cut"], P["duration"] = True, seconds
            P["segments"] = [dict(s, end=min(s["end"], seconds)) for s in P["segments"] if s["start"] < seconds - 0.3]
            if not P["segments"]:
                raise StudioError("invalid_settings", "Project is too short to preview")
            shutil.rmtree(work, ignore_errors=True)
            lf.write_text("", encoding="utf-8")
            render.render(P, S, work, part, ctl, lf)
            ctl.check()
            os.replace(part, out)
            return out, P["warnings"]
        except Cancelled:
            raise StudioError("render_failure", "Preview cancelled")
        finally:
            shutil.rmtree(work, ignore_errors=True)
            part.unlink(missing_ok=True)
            _end_preview()


def make_audio_preview(path, seconds=20.0):
    """Mixed voice + music preview (same audio chain as the real audio render)."""
    with _preview_lock:
        ctl = _begin_preview()
        work = core.DATA / "tmp" / "audiopreview"
        out = core.DATA / "previews" / "mix.mp3"
        part = core.DATA / "previews" / "mix.part.mp3"
        lf = core.DATA / "logs" / "audio-preview.ffmpeg.log"
        try:
            ctl.check()
            ov = overrides_of(path)
            S = core.effective(core.load_settings(), ov)
            P = plan.build_plan(path, S, ov, transcribe=False, ctl=ctl)
            ctl.check()
            if not P["voice"] and not P["music"]:
                raise StudioError("missing_voice", "Nothing to preview: enable voice or music")
            seconds = min(seconds, P["duration"])
            inputs, nin = [], 0
            iv = im = None
            if P["voice"]:
                inputs += ["-i", P["voice"]]; iv = nin; nin += 1
            if P["music"]:
                inputs += ["-stream_loop", "-1", "-i", P["music"]["file"]]; im = nin; nin += 1
            g, _ = render.audio_graph(P, S, iv, im, seconds, 0)
            work.mkdir(parents=True, exist_ok=True)
            (work / "g.txt").write_text(";\n".join(g), encoding="utf-8")
            lf.write_text("", encoding="utf-8")
            args = [render.tool("ffmpeg"), "-y", "-nostdin", "-hide_banner", "-loglevel", "warning",
                    "-progress", "pipe:1", "-nostats", *inputs, render.caps()["filter_script"], "g.txt",
                    "-map", "[aout]", "-t", f"{seconds:.2f}", "-c:a", "libmp3lame", "-b:a", "160k", str(part)]
            rc = render.run_ffmpeg(args, str(work), lf, seconds, reg=ctl.reg)
            ctl.check()
            if rc:
                raise StudioError("render_failure", "Audio preview failed", render._tail(lf, 600))
            os.replace(part, out)
            return out, P["music"]
        except Cancelled:
            raise StudioError("render_failure", "Audio preview cancelled")
        finally:
            shutil.rmtree(work, ignore_errors=True)
            part.unlink(missing_ok=True)
            _end_preview()


manager = Manager()
