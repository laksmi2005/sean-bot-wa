"""Lightweight .ipynb cell runner with live per-cell progress output for background jobs."""

from __future__ import annotations

import json
import pathlib
import subprocess
import sys
import time


def _run_shell_magic(cmd: str, cwd: pathlib.Path) -> None:
  cleaned = cmd.strip()
  if not cleaned:
    return
  print(f"  [shell] {cleaned}", flush=True)
  res = subprocess.run(cleaned, shell=True, cwd=str(cwd), check=False)
  if res.returncode != 0:
    raise RuntimeError(f"Shell command exited with code {res.returncode}: {cleaned}")


def run_notebook(nb_path: pathlib.Path, workdir: pathlib.Path) -> int:
  data = json.loads(nb_path.read_text(encoding="utf-8"))
  cells = data.get("cells", [])
  code_cells = [
      (idx + 1, cell)
      for idx, cell in enumerate(cells)
      if cell.get("cell_type") == "code"
  ]
  total = len(code_cells)
  print(f"Menjalankan notebook: {nb_path.name} ({total} code cells)", flush=True)

  env_ns: dict[str, object] = {"__name__": "__main__"}
  for pos, (orig_idx, cell) in enumerate(code_cells, start=1):
    raw_source = cell.get("source", "")
    code = "".join(raw_source) if isinstance(raw_source, list) else str(raw_source)
    if not code.strip():
      print(f"[Cell {pos}/{total} (index {orig_idx})] Kosong, dilewati.", flush=True)
      continue

    print(f"[Cell {pos}/{total} (index {orig_idx})] Mulai dijalankan...", flush=True)
    t0 = time.monotonic()

    py_lines: list[str] = []
    for line in code.splitlines():
      stripped = line.lstrip()
      if stripped.startswith("!"):
        if py_lines:
          exec(compile("\n".join(py_lines), f"{nb_path.name}:cell_{orig_idx}", "exec"), env_ns)
          py_lines.clear()
        _run_shell_magic(stripped[1:], workdir)
      elif stripped.startswith("%"):
        # Skip IPython line magics like %matplotlib inline
        continue
      else:
        py_lines.append(line)

    if py_lines:
      exec(compile("\n".join(py_lines), f"{nb_path.name}:cell_{orig_idx}", "exec"), env_ns)

    elapsed = time.monotonic() - t0
    print(f"[Cell {pos}/{total}] Selesai dalam {elapsed:.1f} detik.", flush=True)

  print(f"Semua {total} code cells selesai tanpa error.", flush=True)
  return 0


def main() -> int:
  if len(sys.argv) < 2:
    print("Usage: python run_notebook.py <path/to/notebook.ipynb> [workdir]")
    return 2
  nb_path = pathlib.Path(sys.argv[1]).expanduser().resolve()
  if not nb_path.is_file():
    print(f"Notebook tidak ditemukan: {nb_path}")
    return 1
  workdir = (
      pathlib.Path(sys.argv[2]).expanduser().resolve()
      if len(sys.argv) >= 3
      else nb_path.parent
  )
  return run_notebook(nb_path, workdir)


if __name__ == "__main__":
  sys.exit(main())
