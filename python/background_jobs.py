"""Background job runner with proactive WhatsApp progress notifications."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
import logging
import mimetypes
import os
import pathlib
import time
from typing import Any


@dataclass
class BackgroundJob:
  job_id: str
  label: str
  command: str
  cwd: str
  chat_id: str
  log_path: pathlib.Path
  notify_interval_sec: int
  started_at: float = field(default_factory=time.monotonic)
  finished_at: float | None = None
  status: str = "running"  # running | completed | failed | cancelled
  exit_code: int | None = None
  process: asyncio.subprocess.Process | None = None
  watcher_task: asyncio.Task[Any] | None = None


class BackgroundJobManager:
  """Runs long commands asynchronously without blocking chat turns or burning LLM tokens."""

  def __init__(
      self,
      *,
      emit_fn: Callable[[dict[str, Any]], None],
      project_root: pathlib.Path,
      outbox_dir: pathlib.Path,
      logs_dir: pathlib.Path,
  ) -> None:
    self._emit = emit_fn
    self._project_root = project_root
    self._outbox_dir = outbox_dir
    self._logs_dir = logs_dir
    self._logs_dir.mkdir(parents=True, exist_ok=True)
    self._jobs: dict[str, BackgroundJob] = {}
    self._next_id = 1
    self.active_chat_id: str = ""

  def _format_duration(self, seconds: float) -> str:
    total = max(0, int(seconds))
    mins, secs = divmod(total, 60)
    hrs, mins = divmod(mins, 60)
    if hrs > 0:
      return f"{hrs}j {mins}m {secs}d"
    if mins > 0:
      return f"{mins}m {secs}d"
    return f"{secs}d"

  def _tail_log(self, log_path: pathlib.Path, max_lines: int = 25) -> str:
    if not log_path.is_file():
      return "(belum ada output)"
    try:
      text = log_path.read_text(encoding="utf-8", errors="replace")
    except Exception as exc:  # pylint: disable=broad-except
      return f"(gagal membaca log: {exc})"
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if not lines:
      return "(belum ada output)"
    snippet = "\n".join(lines[-max_lines:])
    if len(snippet) > 1500:
      snippet = "...\n" + snippet[-1500:]
    return snippet

  def _snapshot_outbox(self) -> dict[str, int]:
    self._outbox_dir.mkdir(parents=True, exist_ok=True)
    snap: dict[str, int] = {}
    for entry in self._outbox_dir.rglob("*"):
      if not entry.is_file() or entry.stat().st_size == 0:
        continue
      if entry.name.startswith(".") or entry.suffix.lower() in (".tmp", ".crdownload"):
        continue
      if (entry.name.startswith("console-") and entry.suffix == ".log") or (
          entry.name.startswith("page-") and entry.suffix == ".yml"
      ):
        continue
      snap[str(entry.resolve())] = entry.stat().st_mtime_ns
    return snap

  def _collect_new_outbox(self, before: dict[str, int]) -> list[dict[str, str]]:
    after = self._snapshot_outbox()
    created: list[dict[str, str]] = []
    for file_path, mtime_ns in sorted(after.items()):
      if file_path not in before or before[file_path] != mtime_ns:
        p = pathlib.Path(file_path)
        mime_type, _ = mimetypes.guess_type(str(p))
        created.append({
            "path": str(p),
            "fileName": p.name,
            "mimeType": mime_type or "application/octet-stream",
        })
    return created

  def _notify(
      self,
      chat_id: str,
      text: str,
      attachments: list[dict[str, str]] | None = None,
  ) -> None:
    if not chat_id:
      return
    payload: dict[str, Any] = {
        "type": "notify",
        "chatId": chat_id,
        "text": text,
    }
    if attachments:
      payload["attachments"] = attachments
    self._emit(payload)

  async def _watch_job(
      self, job: BackgroundJob, outbox_before: dict[str, int]
  ) -> None:
    assert job.process is not None
    last_notify = time.monotonic()

    try:
      while True:
        try:
          code = await asyncio.wait_for(job.process.wait(), timeout=15.0)
          job.exit_code = code
          job.finished_at = time.monotonic()
          if job.status != "cancelled":
            job.status = "completed" if code == 0 else "failed"
          break
        except asyncio.TimeoutError:
          now = time.monotonic()
          if (
              job.notify_interval_sec > 0
              and now - last_notify >= job.notify_interval_sec
          ):
            last_notify = now
            elapsed = self._format_duration(now - job.started_at)
            tail = self._tail_log(job.log_path, max_lines=10)
            self._notify(
                job.chat_id,
                (
                    f"⏳ *Update Job #{job.job_id}* ({job.label})\n"
                    f"• Status: masih berjalan ({elapsed})\n"
                    f"• Output terakhir:\n```\n{tail}\n```\n"
                    f"Kirim `/jobs` untuk cek status atau minta Sean hentikan job #{job.job_id}."
                ),
            )

      duration = self._format_duration((job.finished_at or time.monotonic()) - job.started_at)
      tail = self._tail_log(job.log_path, max_lines=25)
      new_files = self._collect_new_outbox(outbox_before)

      if job.status == "cancelled":
        self._notify(
            job.chat_id,
            f"🛑 *Job #{job.job_id} dibatalkan* ({job.label}) setelah {duration}.",
        )
      elif job.status == "completed":
        self._notify(
            job.chat_id,
            (
                f"✅ *Job #{job.job_id} selesai!* ({job.label})\n"
                f"• Durasi: {duration}\n"
                f"• Ringkasan output terakhir:\n```\n{tail}\n```"
            ),
            attachments=new_files,
        )
      else:
        self._notify(
            job.chat_id,
            (
                f"❌ *Job #{job.job_id} gagal* (exit code {job.exit_code}, durasi {duration})\n"
                f"• Log terakhir:\n```\n{tail}\n```"
            ),
            attachments=new_files,
        )
    except Exception:  # pylint: disable=broad-except
      logging.exception("Watcher failed for job #%s", job.job_id)

  async def start_job(
      self,
      command: str,
      label: str = "",
      cwd: str = "",
      notify_every_minutes: int = 10,
  ) -> str:
    cleaned_cmd = command.strip()
    if not cleaned_cmd:
      raise ValueError("Perintah background tidak boleh kosong.")

    work_dir = pathlib.Path(cwd.strip()).expanduser() if cwd.strip() else self._project_root
    if not work_dir.is_dir():
      raise FileNotFoundError(f"Direktori kerja tidak ditemukan: {work_dir}")

    job_id = str(self._next_id)
    self._next_id += 1
    job_label = label.strip() or cleaned_cmd[:45]
    log_path = self._logs_dir / f"job_{job_id}.log"
    outbox_before = self._snapshot_outbox()

    log_file = log_path.open("wb")
    try:
      if os.name == "nt":
        proc = await asyncio.create_subprocess_exec(
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-InputFormat",
            "None",
            "-Command",
            cleaned_cmd,
            cwd=str(work_dir.resolve()),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=log_file,
            stderr=asyncio.subprocess.STDOUT,
        )
      else:
        proc = await asyncio.create_subprocess_shell(
            cleaned_cmd,
            cwd=str(work_dir.resolve()),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=log_file,
            stderr=asyncio.subprocess.STDOUT,
        )
    except Exception:
      log_file.close()
      raise

    interval_sec = max(1, int(notify_every_minutes)) * 60
    job = BackgroundJob(
        job_id=job_id,
        label=job_label,
        command=cleaned_cmd,
        cwd=str(work_dir.resolve()),
        chat_id=self.active_chat_id,
        log_path=log_path,
        notify_interval_sec=interval_sec,
        process=proc,
    )

    def _close_log(_task: asyncio.Task[Any]) -> None:
      try:
        log_file.close()
      except Exception:  # pylint: disable=broad-except
        pass

    watcher = asyncio.create_task(self._watch_job(job, outbox_before))
    watcher.add_done_callback(_close_log)
    job.watcher_task = watcher
    self._jobs[job_id] = job

    return (
        f"Job #{job_id} dimulai di background (`{job_label}`). "
        f"Log: `{log_path}`. Update otomatis dikirim ke WhatsApp tiap "
        f"{max(1, int(notify_every_minutes))} menit dan saat selesai."
    )

  def list_jobs_text(self) -> str:
    if not self._jobs:
      return "Belum ada background job yang berjalan atau tercatat."

    lines = ["*Daftar Background Jobs*"]
    now = time.monotonic()
    for job in list(self._jobs.values())[-10:]:
      end_t = job.finished_at if job.finished_at is not None else now
      elapsed = self._format_duration(end_t - job.started_at)
      icon = {
          "running": "⏳",
          "completed": "✅",
          "failed": "❌",
          "cancelled": "🛑",
      }.get(job.status, "•")
      lines.append(
          f"{icon} *#{job.job_id}* `{job.label}` — {job.status} ({elapsed})"
      )
    return "\n".join(lines)

  def get_job_log(self, job_id: str, tail_lines: int = 40) -> str:
    job = self._jobs.get(job_id.strip().lstrip("#"))
    if not job:
      return f"Job #{job_id} tidak ditemukan."
    now = time.monotonic()
    end_t = job.finished_at if job.finished_at is not None else now
    elapsed = self._format_duration(end_t - job.started_at)
    tail = self._tail_log(job.log_path, max_lines=max(5, min(int(tail_lines), 100)))
    return (
        f"*Job #{job.job_id}* ({job.label}) — {job.status} ({elapsed})\n"
        f"```\n{tail}\n```"
    )

  async def stop_job(self, job_id: str) -> str:
    job = self._jobs.get(job_id.strip().lstrip("#"))
    if not job:
      return f"Job #{job_id} tidak ditemukan."
    if job.status != "running" or job.process is None:
      return f"Job #{job.job_id} sudah berstatus `{job.status}`."
    job.status = "cancelled"
    try:
      job.process.terminate()
    except ProcessLookupError:
      pass
    return f"Menghentikan Job #{job.job_id} (`{job.label}`)..."

  async def stop_all(self) -> None:
    for job in self._jobs.values():
      if job.status == "running" and job.process is not None:
        job.status = "cancelled"
        try:
          job.process.terminate()
        except ProcessLookupError:
          pass

  def send_whatsapp_update(self, message: str) -> str:
    cleaned = message.strip()
    if not cleaned:
      return "Pesan kosong."
    if not self.active_chat_id:
      return "Tidak ada chatId aktif untuk dikirimi notifikasi."
    self._notify(self.active_chat_id, cleaned)
    return "Notifikasi terkirim ke WhatsApp."
