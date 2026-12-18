"""Persistent JSON-lines worker wrapping the Google Antigravity Python SDK."""

from __future__ import annotations

import asyncio
import json
import logging
import mimetypes
import os
import pathlib
import sys
import threading
from typing import Any

from dotenv import load_dotenv
from google.antigravity import (
    Agent,
    Audio,
    BuiltinTools,
    CapabilitiesConfig,
    CompactionConfig,
    Document,
    Image,
    LocalAgentConfig,
    LocalOpenAIAgentConfig,
    ToolOutputTruncationConfig,
    Video,
)
from google.antigravity.hooks import policy
from google.antigravity.types import (
    McpStdioServer,
    SUPPORTED_AUDIO_MIMES,
    SUPPORTED_DOCUMENT_MIMES,
    SUPPORTED_IMAGE_MIMES,
    SUPPORTED_VIDEO_MIMES,
    SessionContinuationMode,
)

from background_jobs import BackgroundJobManager
from google_workspace_tools import get_workspace_tools, is_google_authorized
from run_notebook import summarize_notebook

# Keep stdout strictly reserved for JSON-lines IPC with Node.js.
logging.basicConfig(
    stream=sys.stderr,
    level=logging.INFO,
    format="[agent-worker] %(levelname)s: %(message)s",
)

PROJECT_ROOT = pathlib.Path(__file__).resolve().parent.parent
load_dotenv(PROJECT_ROOT / ".env")
IS_WINDOWS = os.name == "nt"

if IS_WINDOWS:
  USER_HOME = pathlib.Path.home()
  DEFAULT_SCRATCH_DIR = USER_HOME / ".gemini" / "antigravity" / "scratch"
  ANDROID_PROJECTS_DIR = USER_HOME / "AndroidStudioProjects"
  DEFAULT_SKILLS_DIRS = [
      USER_HOME / ".agents" / "skills",
      USER_HOME / ".gemini" / "antigravity" / "skills",
  ]
else:
  DEFAULT_SCRATCH_DIR = PROJECT_ROOT / "workspaces"
  ANDROID_PROJECTS_DIR = PROJECT_ROOT / "projects"
  DEFAULT_SKILLS_DIRS = [
      PROJECT_ROOT / "skills",
      pathlib.Path.home() / ".agents" / "skills",
      pathlib.Path.home() / ".gemini" / "antigravity" / "skills",
  ]

SECOND_BRAIN_DIR = pathlib.Path(
    os.getenv("SECOND_BRAIN_DIR") or (DEFAULT_SCRATCH_DIR / "second-brain")
)
OUTBOX_DIR = PROJECT_ROOT / "outbox"
INBOX_DIR = PROJECT_ROOT / "inbox"
BROWSER_PROFILE_DIR = PROJECT_ROOT / "browser-profile"


def get_bot_name() -> str:
  return (os.getenv("BOT_NAME") or "Sean").strip() or "Sean"


def build_system_instructions() -> str:
  bot_name = get_bot_name()
  return (
      f"You are {bot_name}, an autonomous AI assistant operating via a local "
      "WhatsApp bridge on the user's Windows PC. Reply concisely and clearly in "
      "Indonesian (unless the user writes in another language). Format replies "
      "cleanly for WhatsApp (avoid wide markdown tables; use short bullets and "
      "code blocks where helpful).\n\n"
      f"SHARED SECOND BRAIN (OBSIDIAN VAULT): `{SECOND_BRAIN_DIR}`\n"
      "- Read `00-Profile-and-Rules.md` and `01-Active-Projects.md` when you need "
      "global user context or project paths.\n"
      "- When the user asks you to remember something across sessions or devices, "
      "append a dated note to `02-Memory-Log.md` (or update the relevant note).\n\n"
      f"WHATSAPP OUTBOX FOR FILES/IMAGES: `{OUTBOX_DIR}`\n"
      "- Whenever you generate an image, capture a browser screenshot, or produce "
      "a file the user should receive on WhatsApp, save or copy the final file into "
      f"`{OUTBOX_DIR}`. The WhatsApp bridge automatically sends any new files "
      "created in that folder back to the user.\n\n"
      "GOOGLE WORKSPACE & BROWSER:\n"
      "- Use `gdrive_list_files`, `gdrive_download_file`, `gdrive_upload_file`, "
      "`gdocs_read_text`, `gsheets_read_range`, `gmail_search_messages`, "
      "`gmail_read_message`, and `gmail_send_message` for Google Drive, Docs, Sheets, and Gmail.\n"
      "- Use the `playwright` MCP browser tools for web browsing, YouTube, social media, "
      "or web tasks that require browser interaction.\n\n"
      "EFFICIENCY & HONESTY RULES (IMPORTANT FOR FREE TIER):\n"
      "- Keep tool calls minimal. Do NOT scan entire folders blindly if the user's "
      "request is ambiguous (e.g. 'itu teksnya'); ask the user to clarify.\n"
      "- You CANNOT watch or listen to videos on TikTok/Instagram Reels. If a TikTok/IG "
      "link only shows a video player or login wall without transcript/caption text, "
      "say so honestly right away instead of retrying or scrolling repeatedly.\n\n"
      "LONG-RUNNING TASKS & PROACTIVE WA UPDATES:\n"
      "- For tasks that take >1-2 minutes (e.g., running ML `.ipynb` notebooks, heavy "
      "Python training, large builds, or multi-file downloads), DO NOT block waiting for "
      "completion inside a chat turn. Start them via `start_background_job(...)` and "
      "reply right away with the Job ID. Background jobs report progress automatically "
      "every few minutes and when finished without consuming LLM tokens.\n"
      f"- To inspect or run a `.ipynb` notebook locally, prefer `inspect_notebook(path)` "
      "and `run_notebook_bg(path, workdir)` instead of reading raw `.ipynb` JSON.\n"
      "- Always finish your response with a clear Indonesian summary for the user "
      "after running tools."
  )


def emit(payload: dict[str, Any]) -> None:
  """Writes one JSON line to stdout and flushes immediately."""
  sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
  sys.stdout.flush()


def resolve_initial_workspaces(raw: str | None) -> list[str]:
  """Builds the allowed workspace list from .env plus shared directories."""
  candidates: list[pathlib.Path] = []
  if raw and raw.strip():
    for item in raw.split(","):
      cleaned = item.strip().strip('"').strip("'")
      if not cleaned:
        continue
      # Skip Windows-only paths (e.g. C:\...) if running on a Linux VPS.
      if not IS_WINDOWS and len(cleaned) >= 2 and cleaned[1] == ":":
        continue
      candidates.append(pathlib.Path(cleaned).expanduser())

  if not candidates:
    candidates.append(DEFAULT_SCRATCH_DIR)
    if not IS_WINDOWS or ANDROID_PROJECTS_DIR.exists():
      candidates.append(ANDROID_PROJECTS_DIR)

  for required in (SECOND_BRAIN_DIR, OUTBOX_DIR, INBOX_DIR):
    candidates.append(required)

  seen: set[str] = set()
  resolved: list[str] = []
  for path_obj in candidates:
    if path_obj in (
        DEFAULT_SCRATCH_DIR,
        SECOND_BRAIN_DIR,
        OUTBOX_DIR,
        INBOX_DIR,
    ) or (not IS_WINDOWS and path_obj == ANDROID_PROJECTS_DIR):
      path_obj.mkdir(parents=True, exist_ok=True)
    if not path_obj.exists():
      continue
    norm = str(path_obj.resolve())
    key = norm.lower()
    if key not in seen:
      seen.add(key)
      resolved.append(norm)
  return resolved or [str(PROJECT_ROOT.resolve())]


def resolve_skills_paths(raw: str | None) -> list[str]:
  """Collects existing skills directories for LocalAgentConfig."""
  candidates: list[pathlib.Path] = []
  if raw and raw.strip():
    for item in raw.split(","):
      cleaned = item.strip().strip('"').strip("'")
      if cleaned:
        candidates.append(pathlib.Path(cleaned).expanduser())
  else:
    candidates.extend(DEFAULT_SKILLS_DIRS)

  resolved: list[str] = []
  for p in candidates:
    if p.exists() and p.is_dir():
      resolved.append(str(p.resolve()))
  return resolved


def build_mcp_servers() -> list[McpStdioServer]:
  """Configures local MCP servers (Playwright browser automation)."""
  servers: list[McpStdioServer] = []
  enable_browser = os.getenv("ENABLE_BROWSER_MCP", "true").lower() == "true"
  if not enable_browser:
    return servers

  playwright_cli = PROJECT_ROOT / "node_modules" / "@playwright" / "mcp" / "cli.js"
  if playwright_cli.exists():
    BROWSER_PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    OUTBOX_DIR.mkdir(parents=True, exist_ok=True)
    cdp_endpoint = (os.getenv("BROWSER_CDP_ENDPOINT") or "").strip()
    if cdp_endpoint:
      mcp_args = [
          str(playwright_cli),
          "--cdp-endpoint",
          cdp_endpoint,
          "--output-dir",
          str(OUTBOX_DIR),
      ]
    else:
      default_browser = "chrome" if IS_WINDOWS else "chromium"
      browser_name = os.getenv("BROWSER_CHANNEL", default_browser).strip() or default_browser
      mcp_args = [
          str(playwright_cli),
          "--browser",
          browser_name,
          "--user-data-dir",
          str(BROWSER_PROFILE_DIR),
          "--output-dir",
          str(OUTBOX_DIR),
      ]
      headless_env = os.getenv("BROWSER_HEADLESS", "").strip().lower()
      use_headless = (
          headless_env == "true"
          if headless_env in ("true", "false")
          else (not IS_WINDOWS and not os.getenv("DISPLAY"))
      )
      if use_headless:
        mcp_args.append("--headless")
    servers.append(
        McpStdioServer(
            name="playwright",
            command="node",
            args=mcp_args,
        )
    )
  else:
    logging.warning("Playwright MCP CLI not found at %s", playwright_cli)

  return servers


def snapshot_outbox() -> dict[str, int]:
  """Captures current files and mtime_ns in OUTBOX_DIR."""
  OUTBOX_DIR.mkdir(parents=True, exist_ok=True)
  snap: dict[str, int] = {}
  for entry in OUTBOX_DIR.rglob("*"):
    if not entry.is_file():
      continue
    if entry.name.startswith(".") or entry.suffix.lower() in (".tmp", ".crdownload"):
      continue
    snap[str(entry.resolve())] = entry.stat().st_mtime_ns
  return snap


def collect_new_outbox_files(before: dict[str, int]) -> list[dict[str, str]]:
  """Returns metadata for files created or updated in OUTBOX_DIR during a turn."""
  after = snapshot_outbox()
  created: list[dict[str, str]] = []
  for file_path, mtime_ns in sorted(after.items()):
    if file_path not in before or before[file_path] != mtime_ns:
      p = pathlib.Path(file_path)
      if p.stat().st_size == 0:
        continue
      if (p.name.startswith("console-") and p.suffix == ".log") or (
          p.name.startswith("page-") and p.suffix == ".yml"
      ):
        continue
      mime_type, _ = mimetypes.guess_type(str(p))
      created.append({
          "path": str(p),
          "fileName": p.name,
          "mimeType": mime_type or "application/octet-stream",
      })
  return created


EXT_MIME_OVERRIDES: dict[str, str] = {
    ".ipynb": "application/json",
    ".json": "application/json",
    ".py": "text/plain",
    ".dart": "text/plain",
    ".js": "text/javascript",
    ".ts": "text/plain",
    ".tsx": "text/plain",
    ".jsx": "text/plain",
    ".sql": "text/plain",
    ".md": "text/plain",
    ".yaml": "text/plain",
    ".yml": "text/plain",
    ".toml": "text/plain",
    ".env": "text/plain",
    ".log": "text/plain",
    ".sh": "text/plain",
    ".ps1": "text/plain",
}


def _resolve_attachment_mime(file_path: pathlib.Path, raw_mime: str | None) -> str:
  cleaned = (raw_mime or "application/octet-stream").split(";")[0].strip().lower()
  if cleaned not in ("", "application/octet-stream", "binary/octet-stream"):
    return cleaned
  ext = file_path.suffix.lower()
  if ext in EXT_MIME_OVERRIDES:
    return EXT_MIME_OVERRIDES[ext]
  guessed, _ = mimetypes.guess_type(str(file_path))
  return (guessed or "application/octet-stream").lower()


def build_chat_content(
    prompt: str, attachments: list[dict[str, Any]] | None
) -> str | list[Any]:
  """Builds SDK prompt content, wrapping supported media and linking local file paths."""
  if not attachments:
    return prompt

  media_parts: list[Any] = []
  saved_notes: list[str] = []
  for att in attachments:
    raw_path = att.get("path")
    if not raw_path:
      continue
    file_path = pathlib.Path(raw_path)
    if not file_path.is_file():
      continue
    data = file_path.read_bytes()
    mime_type = _resolve_attachment_mime(file_path, att.get("mimeType"))
    file_name = att.get("fileName") or file_path.name
    saved_notes.append(f"- `{file_path}` (nama: `{file_name}`, mime: `{mime_type}`)")

    if mime_type in SUPPORTED_IMAGE_MIMES:
      media_parts.append(Image(data=data, mime_type=mime_type, description=file_name))
    elif mime_type in SUPPORTED_AUDIO_MIMES:
      media_parts.append(Audio(data=data, mime_type=mime_type, description=file_name))
    elif mime_type in SUPPORTED_VIDEO_MIMES:
      media_parts.append(Video(data=data, mime_type=mime_type, description=file_name))
    elif mime_type == "application/pdf":
      media_parts.append(Document(data=data, mime_type=mime_type, description=file_name))
    # Text/code/.ipynb files stay on disk in inbox/ and are read on demand via
    # inspect_notebook or view_file so they don't bloat every conversation step.

  if not saved_notes:
    return prompt

  enriched_prompt = (
      f"{prompt}\n\n[Lampiran file dari WhatsApp tersimpan di PC:\n"
      + "\n".join(saved_notes)
      + "\nGunakan tool file/terminal untuk membaca atau memproses file tersebut jika diperlukan.]"
  )
  return [enriched_prompt, *media_parts] if media_parts else enriched_prompt


class AgentSessionManager:
  """Owns the active Antigravity Agent session and handles lifecycle."""

  def __init__(self, job_manager: BackgroundJobManager) -> None:
    self.job_manager = job_manager
    self.workspaces: list[str] = resolve_initial_workspaces(
        os.getenv("AGENT_WORKSPACES")
    )
    self.skills_paths: list[str] = resolve_skills_paths(
        os.getenv("AGENT_SKILLS_PATHS")
    )
    self.mcp_servers: list[McpStdioServer] = build_mcp_servers()
    self.backend: str = (os.getenv("AI_BACKEND") or "gemini").strip().lower()
    self.gemini_model: str | None = os.getenv("GEMINI_MODEL") or None
    self.openai_model: str = os.getenv("OPENAI_MODEL") or "gpt-4o"
    self.openai_base_url: str = os.getenv("OPENAI_BASE_URL") or "http://localhost:11434/v1"
    self.save_dir: str = os.getenv("AGENT_SAVE_DIR") or "./sessions"
    self._agent: Agent | None = None
    self._conversation_id: str | None = None
    self.chat_lock = asyncio.Lock()
    self.is_busy = False

  def _build_background_tools(self) -> list[Any]:
    jm = self.job_manager

    async def start_background_job(
        command: str,
        label: str = "",
        cwd: str = "",
        notify_every_minutes: int = 10,
    ) -> str:
      """Starts a long-running shell command in the background and notifies WhatsApp on progress/completion.

      Args:
        command: PowerShell (Windows) or shell (Linux) command to execute.
        label: Short human-readable label for the job.
        cwd: Working directory path (defaults to bot project root).
        notify_every_minutes: Interval in minutes for periodic progress updates (default 10).
      """
      return await jm.start_job(
          command=command,
          label=label,
          cwd=cwd,
          notify_every_minutes=notify_every_minutes,
      )

    def list_background_jobs() -> str:
      """Lists active and recent background jobs with their status and elapsed time."""
      return jm.list_jobs_text()

    def get_background_job_log(job_id: str, tail_lines: int = 40) -> str:
      """Reads the recent log lines of a background job.

      Args:
        job_id: The numeric job ID (e.g. '1').
        tail_lines: Number of trailing lines to return.
      """
      return jm.get_job_log(job_id=job_id, tail_lines=tail_lines)

    async def stop_background_job(job_id: str) -> str:
      """Terminates a running background job.

      Args:
        job_id: The numeric job ID to stop.
      """
      return await jm.stop_job(job_id=job_id)

    def send_whatsapp_update(message: str) -> str:
      """Sends an immediate progress message to the active WhatsApp chat mid-turn.

      Args:
        message: The status or progress message to send to the user on WhatsApp.
      """
      return jm.send_whatsapp_update(message=message)

    def inspect_notebook(notebook_path: str) -> str:
      """Returns a compact summary of code cells and imports in a .ipynb notebook.

      Args:
        notebook_path: Path to the .ipynb file (e.g. in inbox or workspace).
      """
      nb = pathlib.Path(notebook_path.strip()).expanduser()
      if not nb.is_file():
        return f"Notebook tidak ditemukan: {nb}"
      return summarize_notebook(nb.resolve())

    async def run_notebook_bg(
        notebook_path: str,
        workdir: str = "",
        notify_every_minutes: int = 5,
    ) -> str:
      """Runs a .ipynb notebook locally in the background with per-cell progress notifications.

      Args:
        notebook_path: Path to the .ipynb file to execute.
        workdir: Working directory where input data files live (defaults to notebook folder).
        notify_every_minutes: Interval in minutes for progress updates to WhatsApp.
      """
      nb = pathlib.Path(notebook_path.strip()).expanduser()
      if not nb.is_file():
        return f"Notebook tidak ditemukan: {nb}"
      nb_resolved = nb.resolve()
      wd = workdir.strip() or str(nb_resolved.parent)
      runner = PROJECT_ROOT / "python" / "run_notebook.py"
      if IS_WINDOWS:
        cmd = f'& "{sys.executable}" -u "{runner}" "{nb_resolved}" "{wd}"'
      else:
        cmd = f'"{sys.executable}" -u "{runner}" "{nb_resolved}" "{wd}"'
      return await jm.start_job(
          command=cmd,
          label=f"notebook {nb_resolved.name}",
          cwd=wd,
          notify_every_minutes=notify_every_minutes,
      )

    return [
        start_background_job,
        list_background_jobs,
        get_background_job_log,
        stop_background_job,
        send_whatsapp_update,
        inspect_notebook,
        run_notebook_bg,
    ]

  def _build_config(self) -> LocalAgentConfig | LocalOpenAIAgentConfig:
    max_mcp_bytes = int(os.getenv("MCP_MAX_OUTPUT_BYTES", "12000"))
    max_tool_tokens = int(os.getenv("TOOL_OUTPUT_MAX_TOKENS", "3000"))
    compact_tokens = int(os.getenv("COMPACTION_TOKEN_THRESHOLD", "80000"))
    all_tools = [*get_workspace_tools(), *self._build_background_tools()]
    common: dict[str, Any] = {
        "system_instructions": build_system_instructions(),
        "capabilities": CapabilitiesConfig(
            enable_subagents=False,
            disabled_tools=[
                BuiltinTools.ASK_QUESTION,
                BuiltinTools.INVOKE_SUBAGENT,
                BuiltinTools.RUN_WORKFLOW,
                BuiltinTools.SCHEDULE,
            ],
            mcp_max_output_bytes=max_mcp_bytes,
            tool_output_truncation_config=ToolOutputTruncationConfig(
                max_tokens=max_tool_tokens
            ),
        ),
        "compaction_config": CompactionConfig(token_threshold=compact_tokens),
        "policies": [policy.allow_all()],
        "workspaces": self.workspaces,
        "mcp_servers": self.mcp_servers or None,
        "skills_paths": self.skills_paths if os.getenv("ENABLE_SKILLS", "false").lower() == "true" else None,
        "tools": all_tools,
    }
    if self._conversation_id:
      common["conversation_id"] = self._conversation_id
      common["session_continuation_mode"] = SessionContinuationMode.CREATE_OR_RESUME
    if self.save_dir:
      save_path = pathlib.Path(self.save_dir)
      if not save_path.is_absolute():
        save_path = PROJECT_ROOT / save_path
      save_path.mkdir(parents=True, exist_ok=True)
      common["save_dir"] = str(save_path.resolve())

    if self.backend == "openai":
      env_vars: dict[str, str] = {}
      if os.getenv("OPENAI_API_KEY"):
        env_vars["OPENAI_API_KEY"] = os.environ["OPENAI_API_KEY"]
      return LocalOpenAIAgentConfig(
          model=self.openai_model,
          base_url=self.openai_base_url,
          env=env_vars or None,
          **common,
      )

    if self.gemini_model:
      common["model"] = self.gemini_model
    return LocalAgentConfig(**common)

  async def ensure_started(self) -> Agent:
    if self._agent is None:
      config = self._build_config()
      agent = Agent(config)
      await agent.__aenter__()
      self._agent = agent
      logging.info(
          "Started Agent (%s). Workspaces=%s, MCP=%s, Skills=%s",
          self.backend,
          self.workspaces,
          [m.name for m in self.mcp_servers],
          len(self.skills_paths),
      )
    return self._agent

  async def close(self) -> None:
    if self._agent is not None:
      agent = self._agent
      self._agent = None
      try:
        await agent.__aexit__(None, None, None)
      except Exception:  # pylint: disable=broad-except
        logging.exception("Error while closing Agent session")

  async def reset(self) -> None:
    self._conversation_id = None
    await self.close()

  async def set_workspace(self, new_path: str) -> list[str]:
    target = pathlib.Path(new_path.strip().strip('"').strip("'")).expanduser()
    if not target.exists() or not target.is_dir():
      raise FileNotFoundError(f"Folder tidak ditemukan: {target}")

    primary = str(target.resolve())
    updated = [primary]
    for extra in (
        str(SECOND_BRAIN_DIR.resolve()),
        str(OUTBOX_DIR.resolve()),
        str(INBOX_DIR.resolve()),
    ):
      if extra.lower() != primary.lower():
        updated.append(extra)
    self.workspaces = updated
    self._conversation_id = None
    await self.close()
    return self.workspaces

  async def set_model(self, model_name: str) -> str:
    cleaned = model_name.strip()
    if not cleaned:
      raise ValueError("Format: /model <nama_model>")
    if self.backend == "openai":
      self.openai_model = cleaned
    else:
      self.gemini_model = cleaned
    self._conversation_id = None
    await self.close()
    return cleaned

  async def set_backend(self, backend_name: str) -> str:
    cleaned = backend_name.strip().lower()
    if cleaned not in ("gemini", "openai"):
      raise ValueError("Backend harus `gemini` atau `openai`.")
    self.backend = cleaned
    self._conversation_id = None
    await self.close()
    return cleaned

  def _summarize_turn_steps(self, steps: list[Any]) -> str:
    """Fallback summary when the model ends a turn after tool calls without final text."""
    tool_names: list[str] = []
    errors: list[str] = []
    notes: list[str] = []
    for st in steps:
      for tc in getattr(st, "tool_calls", None) or []:
        if getattr(tc, "name", None):
          tool_names.append(tc.name)
      if getattr(st, "error", None):
        errors.append(str(st.error))
      if getattr(st, "content", None) and not getattr(st, "tool_calls", None):
        txt = str(st.content).strip()
        if txt:
          notes.append(txt)

    if notes:
      return notes[-1]
    if errors:
      err_str = errors[-1]
      if "429" in err_str or "RESOURCE_EXHAUSTED" in err_str:
        return (
            "Kuota sementara Gemini Free Tier sedang penuh (limit 250rb input token/menit). "
            "Tunggu sekitar 35–60 detik lalu kirim ulang perintahmu."
        )
      return f"Proses terhenti karena error: {err_str}"
    if tool_names:
      unique_tools = ", ".join(dict.fromkeys(tool_names))
      return (
          f"Agen sudah menjalankan tool ({unique_tools}), tetapi tidak menghasilkan "
          "ringkasan akhir. Coba kirim `/jobs` atau tanyakan lanjutannya."
      )
    return "Agen selesai tanpa menghasilkan teks jawaban. Coba kirim ulang perintah yang lebih spesifik."

  async def chat(
      self, prompt: str, attachments: list[dict[str, Any]] | None = None
  ) -> tuple[str, list[dict[str, str]]]:
    async with self.chat_lock:
      self.is_busy = True
      agent: Agent | None = None
      try:
        before = snapshot_outbox()
        agent = await self.ensure_started()
        if agent.conversation_id:
          self._conversation_id = agent.conversation_id
        history_start = len(agent.conversation.history)
        content = build_chat_content(prompt, attachments)
        response = await agent.chat(content)
        text = await response.text()
        if agent.conversation_id:
          self._conversation_id = agent.conversation_id
        outbox_files = collect_new_outbox_files(before)
        reply_text = (
            text.strip()
            if text and text.strip()
            else self._summarize_turn_steps(agent.conversation.history[history_start:])
        )
        return reply_text, outbox_files
      except Exception:
        if agent is not None and agent.conversation_id:
          self._conversation_id = agent.conversation_id
        # Reset the underlying localharness connection if a turn fails
        # (e.g. 429 rate limit or closed websocket) while keeping conversation_id to resume.
        await self.close()
        raise
      finally:
        self.is_busy = False


def list_projects_summary() -> str:
  sections: list[str] = ["*Daftar Project Terdeteksi*"]
  for label, base_dir in (
      ("AndroidStudioProjects", ANDROID_PROJECTS_DIR),
      ("Antigravity Scratch", DEFAULT_SCRATCH_DIR),
  ):
    if not base_dir.exists():
      continue
    items = sorted(
        p for p in base_dir.iterdir() if p.is_dir() and not p.name.startswith(".")
    )
    if not items:
      continue
    sections.append(f"\n*{label}:*")
    for p in items[:25]:
      sections.append(f"• `{p.name}` ➔ `/ws {p}`")
  return "\n".join(sections)


def read_memory_summary() -> str:
  log_file = SECOND_BRAIN_DIR / "02-Memory-Log.md"
  if not log_file.exists():
    return "Second Brain belum memiliki `02-Memory-Log.md`."
  content = log_file.read_text(encoding="utf-8").strip()
  if len(content) > 2500:
    content = "...\n" + content[-2500:]
  return f"*Second Brain (`{SECOND_BRAIN_DIR}`)*\n\n{content}"


async def handle_request(
    manager: AgentSessionManager, req: dict[str, Any]
) -> dict[str, Any]:
  req_id = req.get("id")
  req_type = req.get("type")

  try:
    if req_type == "chat":
      chat_id = (req.get("chatId") or "").strip()
      if chat_id:
        manager.job_manager.active_chat_id = chat_id
      prompt = (req.get("text") or "").strip()
      attachments = req.get("attachments") or []
      if not prompt and not attachments:
        return {"id": req_id, "ok": False, "error": "Pesan kosong."}
      if not prompt:
        first_mime = (attachments[0].get("mimeType") or "").lower()
        if first_mime.startswith("audio/"):
          prompt = "Dengarkan audio/voice note ini, lalu transkrip dan jawab atau kerjakan perintah di dalamnya."
        elif first_mime.startswith("video/"):
          prompt = "Tonton dan analisis isi video ini (termasuk suara/teks di dalamnya)."
        else:
          prompt = "Tolong analisis file/gambar yang aku kirim ini."
      reply, out_attachments = await manager.chat(prompt, attachments)
      return {
          "id": req_id,
          "ok": True,
          "reply": reply,
          "attachments": out_attachments,
      }

    if req_type == "reset":
      await manager.reset()
      return {
          "id": req_id,
          "ok": True,
          "reply": "Sesi Antigravity baru dimulai. Konteks percakapan sebelumnya sudah di-reset.",
      }

    if req_type == "set_workspace":
      path_arg = (req.get("workspace") or "").strip()
      if not path_arg:
        return {"id": req_id, "ok": False, "error": "Format: /ws <path_folder>"}
      workspaces = await manager.set_workspace(path_arg)
      return {
          "id": req_id,
          "ok": True,
          "reply": f"Workspace utama diubah ke:\n`{workspaces[0]}`\nSesi agen sudah di-reset ke folder ini.",
      }

    if req_type == "set_model":
      model_name = await manager.set_model(req.get("model") or "")
      return {
          "id": req_id,
          "ok": True,
          "reply": f"Model diubah ke `{model_name}` (backend: `{manager.backend}`). Sesi di-reset.",
      }

    if req_type == "set_backend":
      backend = await manager.set_backend(req.get("backend") or "")
      active_model = manager.openai_model if backend == "openai" else (manager.gemini_model or "default")
      return {
          "id": req_id,
          "ok": True,
          "reply": f"Backend AI diubah ke `{backend}` (model: `{active_model}`). Sesi di-reset.",
      }

    if req_type == "projects":
      return {"id": req_id, "ok": True, "reply": list_projects_summary()}

    if req_type == "memory":
      return {"id": req_id, "ok": True, "reply": read_memory_summary()}

    if req_type == "jobs":
      return {"id": req_id, "ok": True, "reply": manager.job_manager.list_jobs_text()}

    if req_type == "status":
      active = manager._agent is not None
      model_label = (
          manager.openai_model
          if manager.backend == "openai"
          else (manager.gemini_model or "default (gemini-3.5-flash-lite)")
      )
      ws_list = "\n".join(f"- `{ws}`" for ws in manager.workspaces)
      mcp_list = ", ".join(m.name for m in manager.mcp_servers) or "Tidak ada"
      google_status = (
          "Aktif (OAuth token tersimpan)"
          if is_google_authorized()
          else "Belum login (jalankan .\\auth-google.ps1)"
      )
      cdp_endpoint = (os.getenv("BROWSER_CDP_ENDPOINT") or "").strip()
      browser_mode = f"CDP ({cdp_endpoint})" if cdp_endpoint else "Chrome profile persisten"
      state_label = (
          "Sedang memproses perintah..."
          if manager.is_busy
          else ("Aktif & siap" if active else "Standby (belum ada chat)")
      )
      return {
          "id": req_id,
          "ok": True,
          "reply": (
              f"*Status {get_bot_name()}*\n"
              f"• Kondisi: {state_label}\n"
              f"• Backend: `{manager.backend}`\n"
              f"• Model: `{model_label}`\n"
              f"• Browser/MCP: `{mcp_list}` ({browser_mode})\n"
              f"• Google Workspace: {google_status}\n"
              f"• Skills dirs: `{len(manager.skills_paths)}`\n"
              f"• Second Brain: `{SECOND_BRAIN_DIR}`\n"
              f"• Workspace:\n{ws_list}"
          ),
      }

    return {"id": req_id, "ok": False, "error": f"Tipe request tidak dikenal: {req_type}"}

  except asyncio.CancelledError:
    return {"id": req_id, "ok": False, "error": "Perintah dibatalkan."}
  except ValueError as exc:
    return {"id": req_id, "ok": False, "error": str(exc)}
  except Exception as exc:  # pylint: disable=broad-except
    logging.exception("Request %s failed", req_id)
    msg_str = str(exc)
    if "429" in msg_str or "RESOURCE_EXHAUSTED" in msg_str:
      return {
          "id": req_id,
          "ok": False,
          "error": (
              "Kuota sementara Gemini Free Tier sedang penuh (limit 250rb input token/menit). "
              "Tunggu sekitar 35–60 detik lalu kirim ulang perintahmu."
          ),
      }
    return {"id": req_id, "ok": False, "error": f"Gagal memproses: {exc}"}


async def read_stdin_lines() -> asyncio.Queue[str | None]:
  """Reads stdin lines in a background thread (compatible with Windows ProactorEventLoop)."""
  queue: asyncio.Queue[str | None] = asyncio.Queue()
  loop = asyncio.get_running_loop()

  def _reader() -> None:
    try:
      for raw_line in sys.stdin:
        loop.call_soon_threadsafe(queue.put_nowait, raw_line)
    finally:
      loop.call_soon_threadsafe(queue.put_nowait, None)

  thread = threading.Thread(target=_reader, daemon=True)
  thread.start()
  return queue


async def dispatch_request(manager: AgentSessionManager, req: dict[str, Any]) -> None:
  response = await handle_request(manager, req)
  emit(response)


async def main() -> None:
  if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
  if hasattr(sys.stdin, "reconfigure"):
    sys.stdin.reconfigure(encoding="utf-8")

  load_dotenv(PROJECT_ROOT / ".env")

  job_manager = BackgroundJobManager(
      emit_fn=emit,
      project_root=PROJECT_ROOT,
      outbox_dir=OUTBOX_DIR,
      logs_dir=PROJECT_ROOT / "logs",
  )
  manager = AgentSessionManager(job_manager=job_manager)
  emit({"type": "ready", "workspaces": manager.workspaces})

  line_queue = await read_stdin_lines()
  active_tasks: set[asyncio.Task[Any]] = set()
  try:
    while True:
      line = await line_queue.get()
      if line is None:
        break
      stripped = line.strip()
      if not stripped:
        continue
      try:
        req = json.loads(stripped)
      except json.JSONDecodeError as exc:
        emit({"id": None, "ok": False, "error": f"JSON invalid: {exc}"})
        continue

      # Run each request concurrently so /status, /projects, and /memory respond instantly
      # even while a chat turn is running (chat turns still serialize via chat_lock).
      task = asyncio.create_task(dispatch_request(manager, req))
      active_tasks.add(task)
      task.add_done_callback(active_tasks.discard)
  finally:
    for t in list(active_tasks):
      t.cancel()
    await job_manager.stop_all()
    await manager.close()


if __name__ == "__main__":
  asyncio.run(main())
