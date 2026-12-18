import { spawn } from 'node:child_process';
import { EventEmitter } from 'node:events';
import fs from 'node:fs';
import path from 'node:path';
import readline from 'node:readline';

const DEFAULT_TIMEOUT_MS = Number(process.env.CHAT_TIMEOUT_MS || 600_000);

/**
 * Manages the persistent Python Antigravity SDK worker over JSON-lines stdio.
 */
export class AgentClient extends EventEmitter {
  constructor(projectRoot) {
    super();
    this.projectRoot = projectRoot;
    this.pythonExe = this.#resolvePythonPath();
    this.workerScript = path.join(projectRoot, 'python', 'agent_worker.py');
    this.proc = null;
    this.pending = new Map();
    this.nextId = 1;
    this.readyPromise = null;
    this.queue = Promise.resolve();
  }

  #resolvePythonPath() {
    const venvWin = path.join(this.projectRoot, '.venv', 'Scripts', 'python.exe');
    if (fs.existsSync(venvWin)) {
      return venvWin;
    }
    const venvUnix = path.join(this.projectRoot, '.venv', 'bin', 'python');
    if (fs.existsSync(venvUnix)) {
      return venvUnix;
    }
    return 'python';
  }

  async start() {
    if (this.proc && !this.proc.killed) {
      return this.readyPromise;
    }

    this.readyPromise = new Promise((resolve, reject) => {
      const proc = spawn(this.pythonExe, ['-u', this.workerScript], {
        cwd: this.projectRoot,
        stdio: ['pipe', 'pipe', 'pipe'],
        env: { ...process.env, PYTHONUNBUFFERED: '1', PYTHONIOENCODING: 'utf-8' },
      });

      this.proc = proc;
      let settled = false;

      const rl = readline.createInterface({ input: proc.stdout });
      rl.on('line', (line) => {
        const trimmed = line.trim();
        if (!trimmed) return;

        let msg;
        try {
          msg = JSON.parse(trimmed);
        } catch {
          console.error('[bridge] Invalid JSON from agent worker:', trimmed);
          return;
        }

        if (msg.type === 'ready') {
          settled = true;
          console.log('[bridge] Antigravity worker ready. Workspaces:', msg.workspaces);
          resolve(msg);
          return;
        }

        if (msg.type === 'notify') {
          this.emit('notify', msg);
          return;
        }

        if (msg.id != null && this.pending.has(msg.id)) {
          const entry = this.pending.get(msg.id);
          clearTimeout(entry.timer);
          this.pending.delete(msg.id);
          entry.resolve(msg);
        }
      });

      proc.stderr.on('data', (chunk) => {
        process.stderr.write(chunk);
      });

      proc.on('error', (err) => {
        if (!settled) {
          settled = true;
          reject(err);
        }
        this.#rejectAllPending(err);
      });

      proc.on('exit', (code, signal) => {
        console.warn(`[bridge] Agent worker exited (code=${code}, signal=${signal})`);
        if (this.proc === proc) {
          this.proc = null;
          this.readyPromise = null;
        }
        const err = new Error(`Agent worker dihentikan (code=${code ?? signal})`);
        if (!settled) {
          settled = true;
          reject(err);
        }
        this.#rejectAllPending(err);
      });
    });

    return this.readyPromise;
  }

  #rejectAllPending(err) {
    for (const [id, entry] of this.pending.entries()) {
      clearTimeout(entry.timer);
      entry.reject(err);
      this.pending.delete(id);
    }
  }

  /**
   * Sends a queued request (chat / config changes), serialized in order.
   */
  request(payload, timeoutMs = DEFAULT_TIMEOUT_MS) {
    const task = this.queue.then(() => this.#sendNow(payload, timeoutMs));
    this.queue = task.catch(() => {});
    return task;
  }

  /**
   * Sends an immediate read-only request (/status, /projects, /memory) bypassing the chat queue.
   */
  requestImmediate(payload, timeoutMs = 15_000) {
    return this.#sendNow(payload, timeoutMs);
  }

  /**
   * Returns true if any chat/config request is currently waiting for a reply.
   */
  isBusy() {
    return this.pending.size > 0;
  }

  /**
   * Force-restarts the worker immediately to abort a stuck/slow command (/new, /reset, /stop).
   */
  async abortAndRestart() {
    const err = new Error('Perintah dibatalkan oleh pengguna (/new atau /stop).');
    this.#rejectAllPending(err);
    this.queue = Promise.resolve();
    if (this.proc && !this.proc.killed) {
      this.proc.kill();
    }
    this.proc = null;
    this.readyPromise = null;
    await this.start();
  }

  async #sendNow(payload, timeoutMs) {
    await this.start();

    const id = this.nextId++;
    const message = JSON.stringify({ id, ...payload }) + '\n';

    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        this.pending.delete(id);
        this.abortAndRestart().catch(() => {});
        reject(new Error(`Timeout setelah ${Math.round(timeoutMs / 1000)} detik. Sesi di-reset otomatis.`));
      }, timeoutMs);

      this.pending.set(id, { resolve, reject, timer });
      const ok = this.proc.stdin.write(message, 'utf-8');
      if (!ok) {
        this.proc.stdin.once('drain', () => {});
      }
    });
  }

  stop() {
    this.#rejectAllPending(new Error('Bridge dihentikan.'));
    if (this.proc && !this.proc.killed) {
      this.proc.kill();
    }
  }
}
