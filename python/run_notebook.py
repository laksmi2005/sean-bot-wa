"""Lightweight .ipynb cell runner with live per-cell progress output for background jobs."""

from __future__ import annotations

import json
import os
import pathlib
import re
import subprocess
import sys
import time


def summarize_notebook(nb_path: pathlib.Path) -> str:
  """Produces a compact summary of code cells and imports from an .ipynb file."""
  data = json.loads(nb_path.read_text(encoding="utf-8"))
  cells = data.get("cells", [])
  code_cells = [
      (idx + 1, cell)
      for idx, cell in enumerate(cells)
      if cell.get("cell_type") == "code"
  ]

  imports: set[str] = set()
  cell_previews: list[str] = []
  for pos, (orig_idx, cell) in enumerate(code_cells, start=1):
    raw_source = cell.get("source", "")
    code = "".join(raw_source) if isinstance(raw_source, list) else str(raw_source)
    lines = [ln.strip() for ln in code.splitlines() if ln.strip()]
    for ln in lines:
      m = re.match(r"^(?:import|from)\s+([a-zA-Z0-9_]+)", ln)
      if m:
        imports.add(m.group(1))
    preview = " / ".join(lines[:2])[:120] if lines else "(kosong)"
    cell_previews.append(f"• Cell {pos}/{len(code_cells)} (#{orig_idx}): {preview}")

  imp_str = ", ".join(sorted(imports)) if imports else "-"
  return (
      f"Notebook: `{nb_path.name}` ({len(code_cells)} code cells)\n"
      f"Imports: {imp_str}\n"
      + "\n".join(cell_previews[:30])
  )


def _run_shell_magic(cmd: str, cwd: pathlib.Path) -> None:
  cleaned = cmd.strip()
  if not cleaned:
    return
  # Route !pip / !pip3 to the active Python environment instead of global PATH pip.
  cleaned = re.sub(
      r"^(?:pip3|pip)\b",
      lambda _m: f'"{sys.executable}" -m pip',
      cleaned,
  )
  print(f"  [shell] {cleaned}", flush=True)
  res = subprocess.run(cleaned, shell=True, cwd=str(cwd), check=False)
  if res.returncode != 0:
    raise RuntimeError(f"Shell command exited with code {res.returncode}: {cleaned}")


def run_notebook(nb_path: pathlib.Path, workdir: pathlib.Path) -> int:
  os.environ.setdefault("MPLBACKEND", "Agg")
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
